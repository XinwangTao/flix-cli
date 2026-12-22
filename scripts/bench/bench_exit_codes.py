#!/usr/bin/env python3
"""退出码契约：`--help`/`--version` 必须 0，未知子命令必须非 0。

为什么单独一个脚本：`cli.py` 顶部的 docstring 承诺了 0 ok / 2 usage / 3 network
/ 4 refused / 5 local / 130 interrupted 这套码。启动基准只量耗时，不替用户
判断「跑挂了没有」；这里把**不依赖任何服务**的那三条钉死，回归时一眼能看出
argparse 装配被改坏（比如把未知子命令吞成 0）。

它**不**断言业务：不连 8891、不起 daemon、不读 SQLite、不要求退出码恰好是 2
（只要求非 0，具体值记进 JSON 供人看）。

入口同 bench_startup：`python -m flixcli` 不可用（无 `__main__.py`），用
`python -m flixcli.cli`，与 `flix = flixcli.cli:main` 等价。

产物：`reports/bench/exit-codes-<UTC>.json`（reports/ 已 gitignore）。

退出码：0 全部符合；1 有不符合。
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tomllib
import uuid
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_REPEAT = 3
DEFAULT_TIMEOUT_S = 60.0
MODULE_ENTRY = "flixcli.cli"
# 期望：0 = 成功，None = 非 0 皆可（未知子命令的 2 是实现细节，不钉死）
CASES = (
    ("--help", 0),
    ("--version", 0),
    ("definitely-not-a-command", None),
)


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def iso_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def package_version(root: Path) -> str:
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    return str(data["project"]["version"])


def isolated_env(iso_root: Path) -> dict[str, str]:
    env = os.environ.copy()
    for name in ("PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME"):
        env.pop(name, None)
    for key, sub in (("APPDATA", "appdata"), ("LOCALAPPDATA", "localappdata"),
                     ("TEMP", "temp"), ("TMP", "temp"),
                     ("HOME", "home"), ("USERPROFILE", "home")):
        path = iso_root / sub
        path.mkdir(parents=True, exist_ok=True)
        env[key] = str(path)
    env["FLIX_BENCH_ISOLATED"] = "1"
    return env


def run_once(python: str, root: Path, arg: str, env: dict[str, str],
             timeout_s: float) -> dict:
    try:
        proc = subprocess.run(
            [python, "-m", MODULE_ENTRY, arg],
            cwd=str(root), env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout_s, check=False,
        )
    except subprocess.TimeoutExpired:
        return {"exit": None, "timeout": True, "stdout": "", "stderr": "timeout"}
    return {
        "exit": proc.returncode,
        "timeout": False,
        "stdout": proc.stdout.decode("utf-8", "replace").strip(),
        "stderr": proc.stderr.decode("utf-8", "replace").strip(),
    }


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass

    root = repo_root()
    version = package_version(root)
    parser = argparse.ArgumentParser(
        description=f"bench_exit_codes: flixcli {version} 的三条无服务退出码契约")
    parser.add_argument("--repeat", type=int, default=DEFAULT_REPEAT,
                        help=f"每条命令重复次数（默认 {DEFAULT_REPEAT}）")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S,
                        help=f"单个子进程超时秒数（默认 {DEFAULT_TIMEOUT_S:g}）")
    parser.add_argument("--python", default=sys.executable,
                        help="被测解释器（默认当前解释器）")
    parser.add_argument("--output", default=None,
                        help="JSON 输出路径（默认 reports/bench/exit-codes-<UTC>.json）")
    args = parser.parse_args(argv)
    if args.repeat < 1:
        parser.error("--repeat 必须 >= 1")
    if not args.python or not Path(args.python).is_file():
        parser.error(f"--python 不存在: {args.python}")

    iso_root = root / "reports" / "bench" / ".tmp" / f"exit-codes-{uuid.uuid4().hex[:8]}"
    iso_root.mkdir(parents=True, exist_ok=True)
    started_utc = iso_stamp()
    cases: list[dict] = []
    failures: list[str] = []
    try:
        env = isolated_env(iso_root)
        for arg, want in CASES:
            runs = [run_once(args.python, root, arg, env, args.timeout)
                    for _ in range(args.repeat)]
            exits = [r["exit"] for r in runs]
            timeouts = sum(1 for r in runs if r["timeout"])
            if timeouts:
                ok = False
                detail = f"{timeouts}/{len(runs)} 次超时 >{args.timeout:g}s"
            elif want == 0:
                ok = all(code == 0 for code in exits)
                detail = f"期望 exit 0，实际 {sorted(set(exits))}"
            else:
                ok = all(code is not None and code != 0 for code in exits)
                detail = f"期望 exit != 0，实际 {sorted(set(exits))}"
            first = next((r for r in runs if r["stdout"]), runs[0])
            cases.append({
                "argv": [Path(args.python).name, "-m", MODULE_ENTRY, arg],
                "expect": "0" if want == 0 else "non-zero",
                "exits": exits,
                "timeouts": timeouts,
                "ok": ok,
                "detail": detail,
                "stdout_first_line": first["stdout"].splitlines()[0]
                if first["stdout"] else "",
                "stderr_first_line": first["stderr"].splitlines()[0]
                if first["stderr"] else "",
            })
            if not ok:
                failures.append(f"{arg}: {detail}")

        # 版本串一致性：这条不碰业务，但能发现 pyproject 与 __version__ 漂移。
        version_run = next((c for c in cases if c["argv"][-1] == "--version"), None)
        printed = (version_run or {}).get("stdout_first_line", "")
        version_ok = printed == f"flix {version}"
        if not version_ok:
            failures.append(f"--version 输出 {printed!r} != 'flix {version}'")
    finally:
        shutil.rmtree(iso_root, ignore_errors=True)
        # 只清自己建的 .tmp 容器，且必须已空。
        with contextlib.suppress(OSError):
            if iso_root.parent.is_dir() and not any(iso_root.parent.iterdir()):
                iso_root.parent.rmdir()

    payload = {
        "schema": "flixcli.bench.exit_codes/1",
        "tool": "scripts/bench/bench_exit_codes.py",
        "generated_utc": started_utc,
        "python": {
            "executable": args.python,
            "version": platform.python_version(),
        },
        "package": {"name": "flixcli", "version": version, "module_entry": MODULE_ENTRY},
        "host": {
            "platform": platform.platform(),
            "machine": platform.machine(),
            "cpu_count": os.cpu_count(),
        },
        "repeat": args.repeat,
        "timeout_s": args.timeout,
        "isolation": {
            "overrides": ["APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "HOME", "USERPROFILE"],
            "dropped": ["PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME"],
            "cleaned_up": True,
        },
        "version_string": {"printed": printed, "expected": f"flix {version}",
                           "ok": version_ok},
        "cases": cases,
        "ok": not failures,
        "failures": failures,
    }

    output = Path(args.output) if args.output else (
        root / "reports" / "bench" / f"exit-codes-{started_utc}.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                      encoding="utf-8")

    for case in cases:
        print(f"{' '.join(case['argv']):>32}  exits={case['exits']}  "
              f"expect={case['expect']}  {'PASS' if case['ok'] else 'FAIL'}")
    print(f"version string: {printed!r} ({'PASS' if version_ok else 'FAIL'})")
    print(f"samples -> {output}")
    if failures:
        for line in failures:
            print(f"FAIL: {line}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
