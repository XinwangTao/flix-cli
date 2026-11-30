"""硬编码的网关令牌检查：仓库是公开的，令牌写进被跟踪文件就等于泄露。

2026-11-30 红队实测：`scripts/rd_upg_266.ps1` 里明文写着真实网关令牌，已随
提交进历史。清理当前文件不够——更要防的是「下次又写进去」，所以留这个守卫。

规则：在被 git 跟踪的文本文件里，出现类似 `rd-<6+字符>_<8+字符>` 的令牌，
      且不在允许清单（测试夹具里的假令牌应带 `fake`/`test`/`xxx` 前缀）→ 失败。
      环境变量名（如 `RD_MODEL_SOURCE_TOKEN`）和 `rd-` 开头的普通单词不算。
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".git", "node_modules", ".venv", "build", "dist", "dist_new",
             ".pytest_cache", ".mypy_cache", ".claude", ".lancer", ".tmp",
             "android", "reverse"}
SKIP_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".zip", ".exe", ".apk",
                 ".bin", ".pdf", ".db", ".sqlite", ".log", ".ico", ".woff",
                 ".woff2", ".jar", ".whl"}

# 真实令牌形状：rd- + 至少 6 个字母数字 + 下划线 + 至少 8 个字母数字/下划线/短横
TOKEN = re.compile(r"\brd-[A-Za-z0-9]{6,}_[A-Za-z0-9_-]{8,}\b")
# 明显的假令牌允许存在（测试夹具常用），但必须自证是假的
FAKE_HINTS = ("fake", "test", "dummy", "example", "xxx", "placeholder",
              "sample", "notreal", "aaaa")


def tracked_files() -> list[Path]:
    out = subprocess.run(["git", "-C", str(ROOT), "ls-files"],
                         capture_output=True, text=True, encoding="utf-8",
                         errors="replace")
    if out.returncode != 0:
        print("不是 git 仓库或 git 不可用，跳过")
        return []
    files = []
    for line in out.stdout.splitlines():
        path = ROOT / line
        if not path.is_file():
            continue
        if path.suffix.lower() in SKIP_SUFFIXES:
            continue
        if any(part in SKIP_DIRS for part in path.relative_to(ROOT).parts):
            continue
        files.append(path)
    return files


def main() -> int:
    problems = []
    files = tracked_files()
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for match in TOKEN.finditer(line):
                value = match.group(0)
                low = value.lower()
                if any(hint in low for hint in FAKE_HINTS):
                    continue
                problems.append((path.relative_to(ROOT), lineno, value[:10] + "…"))
    print(f"扫描 {len(files)} 个被跟踪的文本文件")
    if problems:
        print(f"\n{len(problems)} 处硬编码令牌：")
        for rel, lineno, preview in problems:
            print(f"  {rel}:{lineno}  {preview}")
        print("\n处理：改成从环境变量/配置读取；已泄露的令牌必须轮换（进过 git 历史）")
        return 1
    print("没有被跟踪文件里的硬编码网关令牌")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
