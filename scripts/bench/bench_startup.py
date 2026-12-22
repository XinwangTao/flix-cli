#!/usr/bin/env python3
"""启动延迟基准：冷解释器起一次 `flix --version` / `--help` 要多久。

为什么单独做：这两条路径是**唯一不碰业务**的入口。`--version` 在 argparse
里 `action="version"` 直接 SystemExit，`--help` 同理，都不落 APP_DIR、不读
SQLite、不开 socket（config 的 mkdir 只在 ensure_dirs/Store 里做）。所以它们
能当「解释器 + 包导入 + argparse 装配」的固定成本来量，而不会把局域网扫描、
配对、daemon 拉进结果。

隔离（必须）：`APPDATA` 指向临时目录，`TEMP`/`TMP`/`LOCALAPPDATA`/`HOME`/
`USERPROFILE` 同样重定向，`PYTHONPATH` 摘掉。否则一次 `--help` 也会在真实
`%APPDATA%/flixcli` 里留下目录，基准之间互相污染。

入口：`python -m flixcli` **不可用**——包里没有 `__main__.py`（`-m flixcli`
会 `No module named flixcli.__main__`，exit 1）。与 console_scripts 的
`flix = flixcli.cli:main` 等价、且不需要 Scripts 目录在 PATH 上的写法是
`python -m flixcli.cli <arg>`，本脚本用的就是它。

产物：`reports/bench/startup-<UTC>.json`，含**每个原始样本**（秒）、p50/p95、
平台/解释器/包版本。`reports/` 在 .gitignore 里，属本机证据不是仓库内容。

退出码：0 全部样本拿到了期望退出码；1 有子进程失败/超时/退出码不符。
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
import tempfile
import time
import tomllib
import uuid
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_SAMPLES = 15
DEFAULT_TIMEOUT_S = 60.0
# 与 console_scripts 的 `flix = flixcli.cli:main` 等价，见模块 docstring。
MODULE_ENTRY = "flixcli.cli"
STARTUP_ARGS = ("--version", "--help")


def repo_root() -> Path:
    """scripts/bench/x.py -> 仓库根。"""
    return Path(__file__).resolve().parents[2]


def iso_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def package_version(root: Path) -> str:
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    return str(data["project"]["version"])


def percentile(values: list[float], q: float) -> float:
    """线性插值分位数；样本少时也不至于像 nearest-rank 那样跳档。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * q
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def stats(samples: list[float]) -> dict:
    ordered = sorted(samples)
    return {
        "n": len(ordered),
        "min_s": round(ordered[0], 6),
        "max_s": round(ordered[-1], 6),
        "mean_s": round(sum(ordered) / len(ordered), 6),
        "p50_s": round(percentile(ordered, 0.50), 6),
        "p95_s": round(percentile(ordered, 0.95), 6),
    }


def isolated_env(iso_root: Path) -> dict[str, str]:
    """把每个「用户态」路径都重定向到本次运行独占的临时目录。"""
    env = os.environ.copy()
    for name in ("PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME"):
        env.pop(name, None)
    dirs = {
        "APPDATA": iso_root / "appdata",
        "LOCALAPPDATA": iso_root / "localappdata",
        "TEMP": iso_root / "temp",
        "TMP": iso_root / "temp",
        "HOME": iso_root / "home",
        "USERPROFILE": iso_root / "home",
    }
    for key, path in dirs.items():
        path.mkdir(parents=True, exist_ok=True)
        env[key] = str(path)
    env["FLIX_BENCH_ISOLATED"] = "1"
    return env


def run_once(python: str, root: Path, arg: str, env: dict[str, str],
             timeout_s: float) -> tuple[float, int, str, str]:
    """跑一个子进程；返回 (秒, 退出码, stdout 首行, stderr 首行)。"""
    started = time.perf_counter()
    proc = subprocess.run(
        [python, "-m", MODULE_ENTRY, arg],
        cwd=str(root),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout_s,
        check=False,
    )
    elapsed = time.perf_counter() - started
    out = proc.stdout.decode("utf-8", "replace").strip().splitlines()
    err = proc.stderr.decode("utf-8", "replace").strip().splitlines()
    return elapsed, proc.returncode, (out[0] if out else ""), (err[0] if err else "")


def summarize_import(python: str, root: Path, env: dict[str, str],
                     timeout_s: float) -> dict:
    """记录 import flixcli 解析到的文件，避免「量的不是这份 src」。"""
    code = ("import json, flixcli, importlib.metadata as m;"
            "print(json.dumps({'file': flixcli.__file__,"
            " 'version': flixcli.__version__,"
            " 'dist': m.version('flixcli')}))")
    proc = subprocess.run([python, "-c", code], cwd=str(root), env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=timeout_s, check=False)
    if proc.returncode != 0:
        return {"error": proc.stderr.decode("utf-8", "replace").strip()[:500]}
    return json.loads(proc.stdout.decode("utf-8", "replace"))


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass

    root = repo_root()
    version = package_version(root)
    parser = argparse.ArgumentParser(
        description=f"bench_startup: 每次冷启动一个 flixcli 子进程（flixcli {version}）")
    parser.add_argument("--samples", type=int, default=DEFAULT_SAMPLES,
                        help=f"每条命令的原始样本数（默认 {DEFAULT_SAMPLES}）")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S,
                        help=f"单个子进程超时秒数（默认 {DEFAULT_TIMEOUT_S:g}）")
    parser.add_argument("--python", default=sys.executable,
                        help="被测解释器（默认当前解释器）")
    parser.add_argument("--output", default=None,
                        help="JSON 输出路径（默认 reports/bench/startup-<UTC>.json）")
    args = parser.parse_args(argv)
    if args.samples < 1:
        parser.error("--samples 必须 >= 1")
    if not args.python or not Path(args.python).is_file():
        parser.error(f"--python 不存在: {args.python}")

    # 临时隔离目录放在 reports/ 下（已被 .gitignore 忽略），只清理自己建的这一个。
    iso_root = root / "reports" / "bench" / ".tmp" / f"startup-{uuid.uuid4().hex[:8]}"
    iso_root.mkdir(parents=True, exist_ok=True)
    started_utc = iso_stamp()
    results: list[dict] = []
    failures = 0
    try:
        env = isolated_env(iso_root)
        import_info = summarize_import(args.python, root, env, args.timeout)
        for arg in STARTUP_ARGS:
            samples: list[float] = []
            codes: list[int] = []
            stdout_first = ""
            stderr_first = ""
            for _ in range(args.samples):
                try:
                    elapsed, code, out1, err1 = run_once(
                        args.python, root, arg, env, args.timeout)
                except subprocess.TimeoutExpired:
                    code, out1, err1 = -1, "", f"timeout>{args.timeout:g}s"
                    elapsed = args.timeout
                samples.append(round(elapsed, 6))
                codes.append(code)
                stdout_first = out1 or stdout_first
                stderr_first = err1 or stderr_first
            bad = [c for c in codes if c != 0]
            failures += len(bad)
            results.append({
                "argv": [Path(args.python).name, "-m", MODULE_ENTRY, arg],
                "exit_codes": sorted(set(codes)),
                "stdout_first_line": stdout_first,
                "stderr_first_line": stderr_first,
                "samples_s": samples,
                "stats": stats(samples),
            })
    finally:
        shutil.rmtree(iso_root, ignore_errors=True)
        # 只清自己建的 .tmp 容器，且必须已空（里面没有别人的东西才删）。
        with contextlib.suppress(OSError):
            if iso_root.parent.is_dir() and not any(iso_root.parent.iterdir()):
                iso_root.parent.rmdir()

    payload = {
        "schema": "flixcli.bench.startup/1",
        "tool": "scripts/bench/bench_startup.py",
        "generated_utc": started_utc,
        "command_note": (
            "每次调用是一个独立解释器进程，只跑 argparse 的 --version/--help，"
            "不启动 daemon、不联网、不读写业务库"),
        "python": {
            "executable": args.python,
            "version": platform.python_version(),
            "implementation": platform.python_implementation(),
        },
        "package": {
            "name": "flixcli",
            "version": version,
            "module_entry": MODULE_ENTRY,
            "import": import_info,
        },
        "host": {
            "platform": platform.platform(),
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "processor": platform.processor(),
            "cpu_count": os.cpu_count(),
        },
        "samples_per_command": args.samples,
        "timeout_s": args.timeout,
        "isolation": {
            "root": str(iso_root),
            "cleaned_up": True,
            "overrides": ["APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "HOME", "USERPROFILE"],
            "dropped": ["PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME"],
        },
        "peak_memory_bytes": None,  # 本切片没有量内存，null 而不是编一个数
        "results": results,
        "ok": failures == 0,
    }

    output = Path(args.output) if args.output else (
        root / "reports" / "bench" / f"startup-{started_utc}.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                      encoding="utf-8")

    for item in results:
        st = item["stats"]
        print(f"{' '.join(item['argv']):>28}  n={st['n']:<3} "
              f"p50={st['p50_s'] * 1000:7.1f}ms  p95={st['p95_s'] * 1000:7.1f}ms  "
              f"exit={item['exit_codes']}")
    print(f"samples -> {output}")
    if failures:
        print(f"FAIL: {failures} 个样本退出码非 0", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
