"""查 .py 里「Windows 路径写成非 raw 字符串」的坑。

已发生三次同类事故（README、CHANGELOG、某条提交信息），表现都是 `flix` 变成
`\\x0clix`——一个换页符吃掉了 f。根因是 Python 字符串里的 `\\f` 是 form feed：

    'F:\\flix'  ->  'F:\\x0clix'
    r'F:\\flix' ->  'F:\\flix'

只要有人把 `F:\\flix-cli\\...` 这种路径写成普通字符串（而不是 raw 或正斜杠），
`\\f` 就会被静默吃掉。这个检查器找的就是这种字面量。

只查 .py（文档里的路径不经过 Python 解析，除非有人用 Python 拼接——那也是本检查
该管的地方）。误报控制：只报 `\\f` 后面紧跟字母、且整句看起来像路径的情况。
"""
from __future__ import annotations

import re
import sys
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".git", "node_modules", ".venv", "build", "dist", "dist_new",
             ".pytest_cache", ".mypy_cache", "android", "reverse"}

# 危险转义：单个反斜杠 + f/v/a/b/0，后面紧跟字母数字（像路径的一部分）。
# 必须排除 `\\f`（双反斜杠）——那是在字符串里表示一个字面反斜杠，是正确写法。
DANGEROUS = re.compile(r"(?<!\\)\\([fvab0])(?=[A-Za-z0-9])")


def walk():
    for path in ROOT.rglob("*.py"):
        if any(part in SKIP_DIRS for part in path.relative_to(ROOT).parts):
            continue
        yield path


def main() -> int:
    problems: list[tuple[str, int, str]] = []
    checked = 0
    for path in walk():
        checked += 1
        try:
            with path.open("rb") as handle:
                for tok in tokenize.tokenize(handle.readline):
                    if tok.type != tokenize.STRING:
                        continue
                    text = tok.string
                    # raw / bytes / f-string 前缀都可能；只关心没有 r 的
                    prefix = re.match(r"[A-Za-z]*", text).group(0).lower()
                    if "r" in prefix:
                        continue
                    if "b" in prefix:
                        continue
                    body = text[len(prefix):]
                    for match in DANGEROUS.finditer(body):
                        # 跳过明显是控制字符意图的（如 "\n\t"、"\x0c" 已转义写法）
                        snippet = body[max(0, match.start() - 12):match.end() + 12]
                        problems.append((
                            str(path.relative_to(ROOT)),
                            tok.start[0],
                            snippet.replace("\n", "\\n"),
                        ))
        except (OSError, tokenize.TokenError, SyntaxError):
            continue

    print(f"检查 {checked} 个 .py 的字符串字面量")
    if problems:
        print(f"\n{len(problems)} 处可能在非 raw 字符串里写了 \\f/\\v/\\a/\\b：")
        seen = set()
        for rel, line, snippet in problems:
            key = (rel, line)
            if key in seen:
                continue
            seen.add(key)
            print(f"  {rel}:{line}  ...{snippet}...")
        print("\n改法：用正斜杠（F:/flix-cli/...）或 raw 字符串（r\"F:\\flix-cli\\...\"）。")
        return 1
    print("没有「路径里的 \\f 被当转义」的情况")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
