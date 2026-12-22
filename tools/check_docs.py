#!/usr/bin/env python3
"""README 里的数字断言 vs 代码默认值：文档漂移检查器。

为什么要有它：README 里写的数字是**承诺**，承诺必须在代码里有唯一出处，
否则迟早变成谎言。两边的历史都踩过：

* README 声称「地址自愈每小时最多 3 次」，而代码里根本没有这个限制；
* 反过来，默认值被悄悄改小（比如把 30 s 超时改成 10 s）时，没有任何东西会提醒。

`scripts/check_doc_paths.py` 管「引用的文件在不在」，`check_doc_commands.py` 管
「命令跑不跑得起来」，`check_doc_env_vars.py` 管「环境变量名」；**数字**没人管。
这个脚本补的就是这一格。

## 标记法

在陈述该数字的那一行末尾加一个 HTML 注释（渲染后不可见）：

    flixd  # 常驻：设备通道 8891<!--doc: flixcli.DEVICE_PORT=8891-->

    - 超时预算：`upstream_timeout_s`（默认 180s，范围 10–900）<!--doc: flixcli.model_gateway.DEFAULT_UPSTREAM_TIMEOUT_S=180; flixcli.model_gateway.UPSTREAM_TIMEOUT_MIN=10; flixcli.model_gateway.UPSTREAM_TIMEOUT_MAX=900-->

* 一个注释里用 `;` 分隔多条断言；一行也可以有多个注释。
* 符号必须能在 `src/flixcli/` 里**静态**找到（用 `ast` 解析，绝不 import，
  避免把带副作用的模块跑起来）：
  * `flixcli.DEVICE_PORT` → `src/flixcli/__init__.py` 的模块级常量；
  * `flixcli.model_gateway.DEFAULT_PORT` → 该模块的模块级常量；
  * `flixcli.model_gateway.CONFIG_TEMPLATE["hide_dead_relays"]` → dict 字面量的键；
  * `flixcli.ratelimit.HealLimiter.max_per_hour` → 函数（或类的 `__init__`）
    的**参数默认值**。默认值常常只以 def 默认参数的形式存在，没有同名常量，
    这类数字同样会漂移，所以也支持直接钉在参数上。
* 值的写法：
  * 数字 `= 180`；数值常量是算式（`256 * 1024`）或引用了别的常量也能算出来；
  * 带单位**只在常量以更小单位存放时才写**：`= 256 KB` 对 `MAX_OUTPUT_BYTES =
    256 * 1024` 成立，`= 10 分钟` 对 `ROUTE_HEALTH_TTL = 600.0` 成立。
    反例：`max_body_mb = 32` 的单位 MiB 是这个常量自己的语义，写 `= 32 MiB`
    会被判不一致（32 MiB ≠ 32），这种就写 `= 32`；
  * 字符串 `= "224.0.0.168"`；布尔 `= 开` / `= 关` / `= true` / `= false`。

## 双向校验（为什么不可能「注释自己骗自己」）

每条断言要同时满足两条才算过：

1. **正文**里出现这个值（把标记从行里抹掉后再找）。正文被改了、注释没跟着改
   → 红；
2. 注释里的值 **等于代码里的真实值**。代码默认值被改了、文档没跟着改 → 红。

只校验注释和代码会让注释和正文各自漂移（"注释是对的，正文写的另一个数"），
只校验正文和代码又找不到代码出处，所以两边都要。

## 退出码

* `0`：所有断言一致（且断言数 ≥ 3，见 `MIN_ASSERTIONS`）；
* `1`：有不一致 / 引用了代码里不存在的符号 / 符号静态求不出来 / 标记太少；
* `2`：脚本自己崩了（区分「检查失败」和「脚本坏了」）。
"""
from __future__ import annotations

import ast
import math
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "flixcli"
PKG = "flixcli"

# 标记太少就等于没有防线（v2.9.0 修过的三个「假绿」都是同一个病）：README 里
# 至少要留这么几条带标记的数字断言，少于这个数直接红，逼着后来的人别把标记删光。
MIN_ASSERTIONS = 3

# 一个标记：<!--doc: A=B; C=D-->。不跨行（跨行说明写法有问题，宁可报错）。
MARKER = re.compile(r"<!--\s*doc:(?P<body>[^\n]*?)-->")
# 符号：模块路径 + 可选的 dict 键。
SYMBOL = re.compile(
    r"^(?P<path>[A-Za-z_][\w.]*)"
    r"(?:\[\s*(?P<key>'[^']*'|\"[^\"]*\"|[A-Za-z_][\w]*)\s*\])?$")
# 数字 + 可选单位。
NUMBER = re.compile(r"^(?P<num>-?\d+(?:\.\d+)?)(?:\s*(?P<unit>[A-Za-z]+|[秒分小毫字时天日钟]+))?$")
QUOTED = re.compile(r"^(?P<q>['\"])(?P<text>.*)(?P=q)$")

TRUE_WORDS = {"true", "yes", "on", "开", "是", "1"}
FALSE_WORDS = {"false", "no", "off", "关", "否", "0"}

# 单位换算：只在「常量用更小单位存放」时才需要（见 docstring）。
UNITS: dict[str, float] = {
    "": 1.0,
    "s": 1.0, "sec": 1.0, "secs": 1.0, "秒": 1.0,
    "ms": 0.001, "毫秒": 0.001,
    "min": 60.0, "mins": 60.0, "分": 60.0, "分钟": 60.0,
    "h": 3600.0, "hr": 3600.0, "小时": 3600.0, "时": 3600.0,
    "b": 1.0, "byte": 1.0, "bytes": 1.0, "字节": 1.0,
    "kb": 1024.0, "kib": 1024.0,
    "mb": 1024.0 ** 2, "mib": 1024.0 ** 2,
}


class Drift(Exception):
    """一条断言不一致（文档与代码对不上）。"""


class Unresolvable(Exception):
    """代码里的符号静态求不出来（不存在 / 不是字面量）。"""


# --------------------------------------------------------------------------
# 代码侧：只用 ast 读，绝不 import（模块顶层可能有副作用：开端口、读配置…）
# --------------------------------------------------------------------------
_MODULES: dict[str, tuple[ast.Module, dict[str, ast.expr]]] = {}


def _load_module(name: str) -> tuple[ast.Module, dict[str, ast.expr]]:
    """模块 AST + 模块级赋值表（名字 -> 右值表达式）。"""
    if name in _MODULES:
        return _MODULES[name]
    path = SRC / f"{name}.py"
    if not path.exists():
        raise Unresolvable(f"找不到模块 src/flixcli/{name}.py")
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError) as exc:
        raise Unresolvable(f"src/flixcli/{name}.py 解析失败：{exc}") from exc
    index: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    index.setdefault(target.id, node.value)
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.value is not None:
                index.setdefault(node.target.id, node.value)
    _MODULES[name] = (tree, index)
    return tree, index


def _module_index(name: str) -> dict[str, ast.expr]:
    return _load_module(name)[1]


def _container_default(module: str, container: str, param: str) -> ast.expr:
    """函数 / 类（取 ``__init__``）的默认参数表达式。

    很多默认值只以 def 默认参数的形式存在（``HealLimiter._max_per_hour`` 的
    ``max_per_hour: int = 3``），没有同名模块级常量。这类数字同样会漂移，所以
    也支持直接钉在参数上：``flixcli.ratelimit.HealLimiter.max_per_hour``。
    """
    tree, _ = _load_module(module)
    node = next((n for n in tree.body if isinstance(n, (ast.ClassDef,
                                                       ast.FunctionDef,
                                                       ast.AsyncFunctionDef))
                 and n.name == container), None)
    if node is None:
        raise Unresolvable(f"src/flixcli/{module}.py 里没有函数/类 {container}")
    if isinstance(node, ast.ClassDef):
        func = next((n for n in node.body
                     if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and n.name == "__init__"), None)
        if func is None:
            raise Unresolvable(f"类 {container} 没有 __init__，取不到参数默认值")
    else:
        func = node
    args = func.args
    positional = [a.arg for a in args.posonlyargs + args.args]
    # defaults 只覆盖 arguments 的尾部，所以它和 positional 是右对齐的
    offset = len(positional) - len(args.defaults)
    if param in positional:
        index = positional.index(param)
        if index < offset:
            raise Unresolvable(f"{container}.{param} 没有默认值（必填参数）")
        return args.defaults[index - offset]
    for name, default in zip([a.arg for a in args.kwonlyargs], args.kw_defaults):
        if name == param:
            if default is None:
                raise Unresolvable(f"{container}.{param} 是必填关键字参数")
            return default
    raise Unresolvable(f"{container} 没有参数 {param}")


def _eval(node: ast.expr, module: str, depth: int = 0):
    """把一个模块级表达式折叠成标量/字典（常量、算式、别的常量、dict 字面量）。"""
    if depth > 20:
        raise Unresolvable("常量之间引用成环了")
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        raws = _module_index(module)
        if node.id not in raws:
            raise Unresolvable(f"src/flixcli/{module}.py 里没有 {node.id}")
        return _eval(raws[node.id], module, depth + 1)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        value = _eval(node.operand, module, depth + 1)
        if not isinstance(value, (int, float)):
            raise Unresolvable(f"一元运算的对象不是数字：{type(value).__name__}")
        return -value if isinstance(node.op, ast.USub) else +value
    if isinstance(node, ast.BinOp):
        left = _eval(node.left, module, depth + 1)
        right = _eval(node.right, module, depth + 1)
        if not isinstance(left, (int, float)) or not isinstance(right, (int, float)):
            raise Unresolvable("算式里有非数字操作数")
        ops = {ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b,
               ast.Mult: lambda a, b: a * b,
               ast.Div: lambda a, b: a / b, ast.FloorDiv: lambda a, b: a // b,
               ast.Mod: lambda a, b: a % b, ast.Pow: lambda a, b: a ** b}
        for kind, func in ops.items():
            if isinstance(node.op, kind):
                return func(left, right)
        raise Unresolvable(f"不支持的运算符 {type(node.op).__name__}")
    if isinstance(node, ast.Dict):
        out: dict[object, object] = {}
        for key, value in zip(node.keys, node.values):
            if key is None:
                raise Unresolvable("dict 里有 **解包，静态求不出来")
            out[_eval(key, module, depth + 1)] = _eval(value, module, depth + 1)
        return out
    if isinstance(node, (ast.Tuple, ast.List)):
        return tuple(_eval(item, module, depth + 1) for item in node.elts)
    raise Unresolvable(f"无法静态求值：{type(node).__name__}")


def resolve(symbol: str):
    """`flixcli.model_gateway.CONFIG_TEMPLATE["k"]` -> 真实值。"""
    match = SYMBOL.match(symbol.strip())
    if not match:
        raise Unresolvable(f"符号写法看不懂：{symbol!r}")
    parts = match.group("path").split(".")
    if not parts or parts[0] != PKG:
        raise Unresolvable(f"符号必须以 {PKG}. 开头：{symbol!r}")
    rest = parts[1:]
    if not rest:
        raise Unresolvable(f"符号只有包名：{symbol!r}")
    # 先按「第二段是模块名」解释（flixcli.model_gateway.X），否则当成 __init__ 的常量
    # （flixcli.DEVICE_PORT）。模块名和常量名撞车的情况目前不存在，也不该存在。
    is_module = len(rest) >= 2 and (SRC / f"{rest[0]}.py").exists()
    if is_module and len(rest) == 3:
        # 函数/类默认参数：flixcli.ratelimit.HealLimiter.max_per_hour
        raw = _container_default(rest[0], rest[1], rest[2])
        if match.group("key") is not None:
            raise Unresolvable("参数默认值后面不能再取 dict 键")
        return _eval(raw, rest[0])
    if is_module:
        module, name = rest[0], rest[1]
        if len(rest) > 2:
            raise Unresolvable(f"符号层级太深：{symbol!r}")
    else:
        module, name = "__init__", rest[0]
        if len(rest) > 1:
            raise Unresolvable(f"{rest[0]} 不是 src/flixcli 下的模块：{symbol!r}")
    raws = _module_index(module)
    if name not in raws:
        raise Unresolvable(f"src/flixcli/{module}.py 里没有模块级常量 {name}"
                           f"（默认参数要写成 `<模块>.<函数或类>.<参数名>`）")
    value = _eval(raws[name], module)
    key = match.group("key")
    if key is None:
        return value
    if isinstance(key, str) and key[:1] in "'\"":
        key = key[1:-1]
    if not isinstance(value, dict):
        raise Unresolvable(f"{name} 不是 dict 字面量，取不了键")
    if key not in value:
        raise Unresolvable(f"{name} 里没有键 {key!r}")
    return value[key]


# --------------------------------------------------------------------------
# 文档侧
# --------------------------------------------------------------------------
def collect_docs() -> list[Path]:
    docs = [ROOT / "README.md", ROOT / "SECURITY.md"]
    docs.extend(sorted((ROOT / "docs").glob("RELEASE-*.md")))
    return [doc for doc in docs if doc.exists()]


def parse_doc_value(raw: str) -> tuple[str, object, float]:
    """`= 256 KB` -> ("number", 256, 1024.0)；`= "x"` -> ("str", "x", 1.0)。"""
    text = raw.strip()
    if not text:
        raise Drift("标记里的值是空的")
    quoted = QUOTED.match(text)
    if quoted:
        return "str", quoted.group("text"), 1.0
    lowered = text.lower()
    if lowered in TRUE_WORDS:
        return "bool", True, 1.0
    if lowered in FALSE_WORDS:
        return "bool", False, 1.0
    number = NUMBER.match(text)
    if not number:
        raise Drift(f"标记里的值看不懂：{raw!r}（字符串要加引号）")
    unit = (number.group("unit") or "")
    factor = UNITS.get(unit.lower())
    if factor is None:
        raise Drift(f"不认识的单位 {unit!r}（可用：{', '.join(sorted(k for k in UNITS if k))}）")
    return "number", float(number.group("num")), factor


def prose_token(kind: str, value: object, raw: str) -> str:
    """正文里应该出现的那段文字。"""
    if kind == "str":
        return str(value)
    if kind == "bool":
        return raw.strip()
    return NUMBER.match(raw.strip()).group("num")  # type: ignore[union-attr]


def prose_has(prose: str, kind: str, value: object, raw: str) -> bool:
    """正文里是否**独立地**出现了这个值。

    不能用裸 substring：标记 `= 8` 会被「8891」「18s」这种数字满足，那正是
    最想抓的漂移的伪装。数字要求两侧不是数字/小数点，字符串要求后面不接词字符。
    """
    token = prose_token(kind, value, raw)
    if not token:
        return True
    if kind == "number":
        pattern = r"(?<![\d.])" + re.escape(token) + r"(?![\d])"
        return re.search(pattern, prose) is not None
    if kind == "str":
        return re.search(re.escape(token) + r"(?![\w.])", prose) is not None
    return token in prose


def fmt(value: object) -> str:
    if isinstance(value, bool):
        return "开" if value else "关"
    if isinstance(value, str):
        return f'"{value}"'
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def check_one(doc: Path, lineno: int, prose: str, raw: str) -> str:
    """校验一条断言，返回给人看的成功摘要；不一致就抛 Drift。"""
    symbol, sep, literal = raw.partition("=")
    if not sep:
        raise Drift(f"断言缺 `=`：{raw!r}")
    symbol = symbol.strip()
    rel = doc.relative_to(ROOT).as_posix()

    code = resolve(symbol)              # 找不到/算不上 -> Unresolvable，调用方转 1
    kind, doc_value, factor = parse_doc_value(literal)

    token = prose_token(kind, doc_value, literal)
    if not prose_has(prose, kind, doc_value, literal):
        raise Drift(f"{rel}:L{lineno} 注释写 {token}，但同一行正文里没有独立的 "
                    f"{token}（正文改了、注释没跟着改）")

    if isinstance(code, bool):
        if kind != "bool" or bool(doc_value) != code:
            raise Drift(f"{rel}:L{lineno} 文档写 {fmt(doc_value)}，代码是 {fmt(code)}"
                        f"（{symbol}）")
    elif isinstance(code, str):
        if kind != "str" or doc_value != code:
            raise Drift(f"{rel}:L{lineno} 文档写 {fmt(doc_value)}，代码是 {fmt(code)}"
                        f"（{symbol}）")
    elif isinstance(code, (int, float)):
        if kind != "number":
            raise Drift(f"{rel}:L{lineno} 文档写 {fmt(doc_value)}，代码是 {fmt(code)}"
                        f"（数字，{symbol}）")
        expected = float(doc_value) * factor
        if not math.isclose(float(code), expected, rel_tol=1e-9, abs_tol=1e-9):
            raise Drift(f"{rel}:L{lineno} 文档写 {literal.strip()}，代码是 "
                        f"{fmt(code)}（{symbol}）")
    else:
        raise Drift(f"{rel}:L{lineno} {symbol} 不是标量（{type(code).__name__}），"
                    f"没法和文档比")

    listed = " ".join(raw.split())
    return f"  [OK] {rel}:L{lineno} {listed}"


def run() -> int:
    checked = 0
    problems: list[str] = []
    for doc in collect_docs():
        try:
            text = doc.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            print(f"读不出 {doc.name}：{exc}", file=sys.stderr)
            return 2
        for lineno, line in enumerate(text.splitlines(), 1):
            markers = list(MARKER.finditer(line))
            if not markers:
                continue
            prose = MARKER.sub("", line)      # 正文 = 抹掉本行所有标记
            for marker in markers:
                for raw in marker.group("body").split(";"):
                    if not raw.strip():
                        continue
                    checked += 1
                    try:
                        print(check_one(doc, lineno, prose, raw))
                    except Drift as exc:
                        problems.append(str(exc))
                    except Unresolvable as exc:
                        # 文档引用了代码里不存在（或求不出）的东西，同样是漂移
                        problems.append(f"{doc.relative_to(ROOT).as_posix()}:L{lineno} "
                                        f"{raw.strip()}：{exc}")

    print()
    print(f"共校验 {checked} 条数字断言（{len(collect_docs())} 份文档）")
    if problems:
        print(f"\n{len(problems)} 处文档与代码不一致：")
        for item in problems:
            print(f"  {item}")
        return 1
    if checked < MIN_ASSERTIONS:
        print(f"只有 {checked} 条断言，少于下限 {MIN_ASSERTIONS} 条："
              f"检查器等于没在工作（把标记加回来）")
        return 1
    print("全部与代码默认值一致")
    return 0


def main() -> int:
    try:
        return run()
    except Exception as exc:  # noqa: BLE001 - 检查器自己坏了要和「检查失败」分开
        print(f"check_docs.py 自己崩了：{type(exc).__name__}: {exc}", file=sys.stderr)
        import traceback
        traceback.print_exc()
        return 2


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        # Windows 控制台是 GBK：正文里出现过中文/码位失败字符时，
        # 打印不一致信息会 UnicodeEncodeError，把「检查失败」变成「脚本坏了」。
        try:
            _stream.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError):
            pass
    raise SystemExit(main())
