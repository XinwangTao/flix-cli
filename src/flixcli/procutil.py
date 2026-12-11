"""子进程采集：**保证不会卡住调用线程**。

Windows 上 ``subprocess.run(..., capture_output=True, timeout=N)`` 有个陷阱：
超时后 CPython 会 kill 子进程，然后**不带超时**地把管道读干净
（``proc.communicate()``）。只要这个管道还被孙进程或安全软件注入的进程占着，
那次读取就会永久阻塞——``timeout`` 参数等于没写。

2026-12-10 本机实测踩到：``ipconfig`` 停在这个状态，GUI 启动链
``_refresh_model_status() -> lan_urls_named() -> _ipconfig_text()`` 直接挂死，
pytest 的 ``test_gui_adaptive`` 卡了 25 分钟没有任何输出。

这里改成把 stdout 落到**临时文件**而不是管道：没有管道要读，进程退不退出都能
立刻返回；超时就 kill + 短等回收，最坏情况是丢一次采集结果（调用方本来就有兜底）。
"""
from __future__ import annotations

import contextlib
import subprocess
import sys
import tempfile
from collections.abc import Sequence

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def capture_bytes(command: Sequence[str], *, timeout: float = 5.0) -> bytes | None:
    """Run ``command``; return its stdout bytes, or ``None`` if it timed out.

    ``None`` 的意思是「这次没采集到」——超时、进程起不来、或读文件失败。
    调用方一律按「没有这份信息」处理，不许把它当成空成功。
    """
    handle = None
    try:
        handle = tempfile.TemporaryFile()
        proc = subprocess.Popen(
            list(command),
            stdout=handle,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=_NO_WINDOW,
        )
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            # 杀掉就走：这里**绝不**去读管道（本来也没有管道），
            # 也不等它自己退出（孙进程可能一直占着句柄）。
            with contextlib.suppress(Exception):
                proc.kill()
            with contextlib.suppress(Exception):
                proc.wait(timeout=2)
            return None
        handle.seek(0)
        return handle.read()
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    finally:
        if handle is not None:
            with contextlib.suppress(Exception):
                handle.close()


def capture_text(command: Sequence[str], *, timeout: float = 5.0,
                 encoding: str = "utf-8") -> str:
    """``capture_bytes`` 的文本版；失败返回空字符串（不抛异常）。"""
    raw = capture_bytes(command, timeout=timeout)
    if not raw:
        return ""
    try:
        return raw.decode(encoding, "replace")
    except LookupError:  # 编码名在当前平台不存在
        return raw.decode("utf-8", "replace")


def capture_text_with_encodings(command: Sequence[str], encodings: Sequence[str],
                                *, timeout: float = 5.0) -> str:
    """按 ``encodings`` 顺序尝试解码（中文 Windows 的 ``ipconfig`` 是 OEM 码页）。

    只采一次、只解码多次：编码猜错不该重跑子进程，否则每次猜错都要再等一轮超时。
    """
    raw = capture_bytes(command, timeout=timeout)
    if not raw:
        return ""
    for encoding in dict.fromkeys(encodings):
        try:
            return raw.decode(encoding, "replace")
        except LookupError:
            continue
    return raw.decode("utf-8", "replace")


def is_windows() -> bool:
    """Windows 判断（采集类调用点在别的模块里也要用同一个口径）。"""
    return sys.platform.startswith("win")
