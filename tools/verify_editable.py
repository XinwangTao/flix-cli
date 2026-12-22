#!/usr/bin/env python3
r"""editable 安装体检：pyproject 说的版本，`import flixcli` 是否真跑的是这份 src。

为什么要有它：同一个 venv 里同时躺着 `flixcli-2.10.0.dist-info` 和残留的
`flixcli-2.8.1.dist-info` 时，`importlib.metadata.version("flixcli")` 只返回
**排在前面的那一条**——恰好是 2.10.0 的时候，所有断言都绿，但环境其实是脏的。
pip / 打包工具 / 缓存校验都可能读到旧的那条，问题只会在別的时间点炸。
所以本脚本宁可误报：**同名 dist 只要多于一条就 exit 1**，第一条版本对也一样。

它只读：
  * 读 `pyproject.toml`（tomllib）拿真实 distribution 名与版本；
  * 用 `importlib.metadata.distributions()` 列出所有同名 dist（不只看第一条）；
  * `import flixcli` 看模块文件是否落在本仓库 `src/flixcli/` 下。

**范围与已知局限**：本脚本只枚举**已注册的 distribution**（`*.dist-info`）。
它**不扫描**孤立的 `__editable__.*.pth`——`.pth` 不是 distribution，
`importlib.metadata` 完全看不见它。所以「只删了 dist-info、旧 `.pth` 还留在
site-packages」这种半截清理，本脚本会判 PASS 而看不出来。这种情况下旧 `.pth`
仍把旧 `src` 路径塞进 `sys.path`，需要人工核对
`<venv>/Lib/site-packages/__editable__.*.pth` 与
`docs/worknotes/environment-baseline.md` 记录的备份清单。

不写文件、不联网、不启动 daemon（只 import 顶包，不 import `flixcli.daemon`）。
在仓库根目录直接 `python tools/verify_editable.py` 即可，`--root` 可覆盖。

注意：`PYTHONPATH` 若还挂着离线装包时临时借的全局 miniforge
（`C:\ProgramData\miniforge3\Lib\site-packages`，那里也有一份 editable 的
`flixcli`），`sys.path` 会同时看到两份同名 dist，本脚本必然 exit 1。
先 `Remove-Item Env:PYTHONPATH` 再跑；输出里的 `PYTHONPATH` 行就是给这个用的。

退出码：0 全部通过；1 有检查失败；2 参数/根目录问题。
"""
from __future__ import annotations

import argparse
import importlib
import importlib.metadata
import json
import os
import re
import sys
import tomllib
from pathlib import Path

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2


def normalize(name: str) -> str:
    """PEP 503 名字归一：`-`、`_`、`.` 互为分隔符，折叠成 `-`，其余字符保留。

    举**相同**的例子：`Flix.CLI` / `flix_cli` / `flix-cli` → `flix-cli`；
    `FlixCLI` / `flixcli` → `flixcli`。
    举**不同**的例子：`flixcli` 与 `flix_cli` **不相等**（差一个分隔符，
    后者归一成 `flix-cli`）。即只折叠分隔符，不删分隔符。
    """
    return re.sub(r"[-_.]+", "-", (name or "").strip()).lower()


def find_root(explicit: str | None) -> Path | None:
    """定位仓库根：优先 --root，其次脚本上一级，最后从 cwd 往上找 pyproject。"""
    if explicit:
        candidate = Path(explicit).expanduser().resolve()
        return candidate if (candidate / "pyproject.toml").is_file() else None

    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").is_file():
            return parent

    for parent in (Path.cwd().resolve(), *Path.cwd().resolve().parents):
        if (parent / "pyproject.toml").is_file():
            return parent
    return None


def read_expected(root: Path) -> tuple[str, str]:
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    project = data.get("project") or {}
    name, version = project.get("name"), project.get("version")
    if not name or not version:
        raise SystemExit(f"pyproject.toml 缺少 [project] name/version: {root}")
    return str(name), str(version)


def collect_dists(expected_name: str) -> list[dict]:
    """列出所有同名 dist（同一 dist-info 路径只算一次）。"""
    want = normalize(expected_name)
    found: list[dict] = []
    seen: set[str] = set()
    for dist in importlib.metadata.distributions():
        raw = dist.metadata["Name"] if dist.metadata else None
        if not raw or normalize(raw) != want:
            continue
        path = Path(getattr(dist, "_path", Path("."))).resolve()
        key = str(path).lower()
        if key in seen:
            continue
        seen.add(key)
        found.append({
            "name": raw,
            "version": dist.version,
            "path": str(path),
            "editable": _editable_url(path),
        })
    return sorted(found, key=lambda item: item["path"].lower())


def _editable_url(dist_info: Path) -> str:
    direct = dist_info / "direct_url.json"
    try:
        payload = json.loads(direct.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    url = str(payload.get("url") or "")
    if (payload.get("dir_info") or {}).get("editable"):
        return f"editable:{url}"
    return url or ""


def check_import(root: Path) -> tuple[bool, dict]:
    """import flixcli 并确认模块文件来自本仓库 src/flixcli。"""
    src_pkg = (root / "src" / "flixcli").resolve()
    try:
        module = importlib.import_module("flixcli")
    except Exception as exc:  # noqa: BLE001 —— 任何 import 失败都算体检失败
        return False, {"error": f"{type(exc).__name__}: {exc}", "expected_dir": str(src_pkg)}

    file = Path(getattr(module, "__file__", "") or "").resolve()
    version = getattr(module, "__version__", None)
    ok = file.parent == src_pkg and file.is_file()
    return ok, {
        "module_file": str(file),
        "module_dir": str(file.parent),
        "expected_dir": str(src_pkg),
        "module_version": version,
    }


def main(argv: list[str] | None = None) -> int:
    # 中文控制台（cp936）会把输出变成乱码，和 flixcli.cli.main 一样钉成 UTF-8。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass
    parser = argparse.ArgumentParser(
        description="只读校验 editable 安装：pyproject 版本 / 同名 dist 唯一性 / import 来源")
    parser.add_argument("--root", help="仓库根（默认自动向上查找 pyproject.toml）")
    args = parser.parse_args(argv)

    root = find_root(args.root)
    if root is None:
        print(f"ERROR: 找不到含 pyproject.toml 的仓库根"
              f"（cwd={Path.cwd()}，script={Path(__file__).resolve()}）", file=sys.stderr)
        return EXIT_USAGE

    name, expected_version = read_expected(root)
    dists = collect_dists(name)
    import_ok, import_info = check_import(root)

    checks: list[tuple[str, bool, str]] = []

    checks.append(("pyproject 版本已读出", True, f"{name} {expected_version}"))

    checks.append((
        "同名 dist 只有一条",
        len(dists) == 1,
        f"找到 {len(dists)} 条: " + (", ".join(f"{d['version']}@{d['path']}" for d in dists)
                                      or "（无）"),
    ))

    versions = sorted({d["version"] for d in dists})
    checks.append((
        "所有同名 dist 都是期望版本",
        bool(dists) and versions == [expected_version],
        f"期望 {expected_version}，实际 {versions or '（无）'}",
    ))

    checks.append((
        "import flixcli 解析到本仓库 src",
        import_ok,
        import_info.get("error") or
        f"{import_info.get('module_file')} (dir={import_info.get('module_dir')})",
    ))

    checks.append((
        "包的 __version__ 与 pyproject 一致",
        import_info.get("module_version") == expected_version,
        f"pyproject={expected_version} __version__={import_info.get('module_version')}",
    ))

    pythonpath = os.environ.get("PYTHONPATH", "").strip()
    print(f"interpreter : {sys.executable}")
    print(f"python      : {sys.version.split()[0]} ({sys.implementation.name})")
    print(f"prefix      : {sys.prefix}")
    print(f"root        : {root}")
    print(f"expected    : {name} {expected_version}")
    print(f"PYTHONPATH  : {pythonpath or '（未设置）'}")
    print(f"dist count  : {len(dists)}")
    for dist in dists:
        print(f"  dist      : {dist['version']}  {dist['path']}")
        if dist["editable"]:
            print(f"    editable: {dist['editable']}")
    print("scope       : 只枚举已注册的 distribution（dist-info）；"
          "不扫描孤立的 __editable__.*.pth")
    if import_info.get("module_file"):
        print(f"import      : {import_info['module_file']}")

    failed = 0
    for label, ok, detail in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {label} :: {detail}")
        if not ok:
            failed += 1

    if failed:
        print(f"\n结果: FAIL（{failed} 项不通过）")
        parents = {str(Path(d["path"]).parent.resolve()).lower() for d in dists}
        if len(dists) > 1 and len(parents) == 1:
            print("提示: 同一 site-packages 里有残留 dist-info；先备份再移除，"
                  "见 docs/worknotes/environment-baseline.md")
        elif len(dists) > 1:
            print("提示: 同名 dist 分散在不同 site-packages，说明 sys.path 串味了；"
                  + ("拿掉 PYTHONPATH（Remove-Item Env:PYTHONPATH）再复跑。"
                     if pythonpath else
                     "检查 PYTHONHOME / 是否误用了别的解释器。"))
        return EXIT_FAIL
    print("\n结果: PASS")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
