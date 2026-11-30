"""让「没有控制台」的进程也能安全地 print / flush。

背景（2026-11-30 现场崩溃）::

    File "flixcli\\gui.py", line 4711, in main
    AttributeError: 'NoneType' object has no attribute 'flush'

原因：`pythonw.exe` 启动、以及 PyInstaller 的 `--noconsole` 打包，都会把
``sys.stdout`` / ``sys.stderr`` 设成 **None**。于是任何 ``print(...)``、
``stream.write(...)``、``stream.flush()`` 都会变成
``AttributeError: 'NoneType' object has no attribute 'write'``。
这次的触发点只是退出时的一行 ``sys.stdout.flush()``，但同类隐患遍布日志/诊断
代码（``print(..., file=sys.stderr)`` 等）—— 逐处加 if 既漏又丑。

第一性原理的修法：**进程没有控制台，就给它一个黑洞 sink**，让所有调用点保持
原样。这里不伪装成真文件对象（``isatty()`` 返回 False、``fileno()`` 抛
``OSError``），避免下游把它当终端去发 ANSI 转义或取 fd。
"""
from __future__ import annotations

import sys
from typing import IO


class NullStream:
    """``sys.stdout`` 缺失时的替身：吞掉一切写入，flush 无副作用。"""

    encoding = "utf-8"
    errors = "strict"
    newlines = None

    def write(self, text: str) -> int:  # noqa: D401 - file-like protocol
        return len(text) if isinstance(text, str) else 0

    def writelines(self, lines) -> None:  # noqa: D401
        for _ in lines:
            pass

    def flush(self) -> None:
        return None

    def isatty(self) -> bool:
        return False

    def readable(self) -> bool:
        return False

    def writable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def fileno(self) -> int:
        # 没有真实文件描述符：调用方（logging / subprocess）应当走自己的兜底。
        raise OSError("NullStream has no file descriptor")

    def close(self) -> None:
        return None

    @property
    def closed(self) -> bool:
        return False


def ensure_std_streams() -> tuple[bool, bool]:
    """把 ``sys.stdout`` / ``sys.stderr`` 为 None 的情况补成 NullStream。

    返回 ``(stdout_was_missing, stderr_was_missing)``，便于调用方记录诊断
    （例如写日志文件时注明"本次是无控制台启动"）。**幂等**，可安全多次调用。

    只补 None，**不动**已经有值的流：测试里替换过的 StringIO、CLI 重定向都要
    保持原样。
    """
    fixed_out = sys.stdout is None
    fixed_err = sys.stderr is None
    if fixed_out:
        sys.stdout = NullStream()  # type: ignore[assignment]
    if fixed_err:
        sys.stderr = NullStream()  # type: ignore[assignment]
    return fixed_out, fixed_err


def safe_stream(stream: IO | None) -> IO:
    """拿到一个**一定可写**的流（None -> NullStream），不修改全局状态。"""
    return stream if stream is not None else NullStream()  # type: ignore[return-value]


def flush_quietly(*streams: IO | None) -> None:
    """尽力 flush，任何异常都吞掉 —— 退出路径绝不能再抛。"""
    for stream in streams:
        if stream is None:
            continue
        try:
            stream.flush()
        except Exception:  # noqa: BLE001 - teardown must never raise
            pass
