"""Remote command execution over an already-paired device channel (rdShell).

Phase 1 is exec-only: no PTY, no streaming, no interactive programs. The
target runs the command as the flixd user and returns stdout/stderr plus an
exit code. Output is capped so a runaway command cannot fill the peer's
memory, and a timeout kills the whole process tree (a shell that spawns a
child must not leave it running).
"""
from __future__ import annotations

import contextlib
import os
import subprocess
import threading
import time

MAX_OUTPUT_BYTES = 256 * 1024
DEFAULT_TIMEOUT_S = 30.0
MAX_TIMEOUT_S = 300.0
# Commands are arbitrary strings from a paired peer; a console window must not
# flash on the target every time one runs (same reason as the GUI's children).
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _fallback_encodings() -> tuple[str, ...]:
    """Code pages a redirected Windows console actually writes.

    `cmd` children write the OEM code page (cp936 here, not UTF-8), so a strict
    UTF-8 decode fails on Chinese output; POSIX children write the locale codec.
    """
    encs: list[str] = []
    if os.name == "nt":
        try:
            import ctypes
            encs.append(f"cp{ctypes.windll.kernel32.GetOEMCP()}")
        except Exception:  # noqa: BLE001 - best effort
            pass
        encs.append("gbk")
    else:
        import locale
        encs.append(locale.getpreferredencoding(False))
    seen: set[str] = set()
    out: list[str] = []
    for enc in encs:
        if enc and enc.lower() not in seen:
            seen.add(enc.lower())
            out.append(enc)
    return tuple(out)


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    for enc in _fallback_encodings():
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", "replace")


def _clip(data: bytes) -> tuple[str, bool]:
    """Decode the output, cutting it at MAX_OUTPUT_BYTES."""
    if len(data) <= MAX_OUTPUT_BYTES:
        return _decode(data), False
    return _decode(data[:MAX_OUTPUT_BYTES]), True


# A peer can ask for several rdShell calls at once. Each occupies a worker
# thread; without a cap, a flood starves the rest of the process.
#
# The old cap was 4 with a 2 s queue wait, which turned a burst of 5 remote
# commands into immediate exit=124 failures — bad for the "LAN SSH under load"
# use case (CI steps, editor remote tasks, several panes at once). The cap is
# now 16 by default, tunable with FLIX_RD_SHELL_MAX, and a queued command waits
# for a slot (bounded by its own timeout) instead of failing at once.
# Reference: server.py runs these on a *dedicated* pool, so shell load can no
# longer starve PTY reads or media.
DEFAULT_MAX_CONCURRENT = 16
MAX_CONCURRENT_LIMIT = 64


def _max_concurrent_from_env() -> int:
    raw = os.environ.get("FLIX_RD_SHELL_MAX", "").strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_MAX_CONCURRENT
    return max(1, min(MAX_CONCURRENT_LIMIT, value))


_MAX_CONCURRENT = _max_concurrent_from_env()
_SLOTS = threading.BoundedSemaphore(_MAX_CONCURRENT)


def max_concurrent() -> int:
    """Current rdShell exec cap (for status output and tests)."""
    return _MAX_CONCURRENT


def _drain(pipe, cap: int) -> bytes:
    """Read a pipe to EOF but keep at most `cap` bytes in memory.

    Reading after the child exits is too late: `yes` or a chatty build can
    fill gigabytes into the OS/our pipe before communicate() returns. Draining
    concurrently bounds memory *and* keeps the child from blocking on a full
    pipe.
    """
    buf = bytearray()
    try:
        while True:
            chunk = pipe.read(65536)
            if not chunk:
                break
            room = cap - len(buf)
            if room > 0:
                buf.extend(chunk[:room])
    except (OSError, ValueError):
        pass
    finally:
        try:
            pipe.close()
        except OSError:
            pass
    return bytes(buf)


def _taskkill_quietly(pid: int) -> None:
    """Legacy helper: tree kill via `taskkill`, but **never** on a timeout path.

    rdShell 的超时已改走 Job Object（见 `_kill_tree`）。这个函数只在人工运维
    场景里用来清残留进程，正常命令执行不应调用它。
    """
    from . import procutil

    procutil.capture_text(["taskkill", "/F", "/T", "/PID", str(pid)], timeout=10.0)


# --- Windows Job Object：杀进程树**不创建新进程** ---------------------------
#
# Windows 上没有轻量的「杀一棵进程树」API。`taskkill /T` 要另起一个进程，而这个
# 外部进程带来的代价是实测出来的：
#   * taskkill 自己被杀软钩住时要 ~60 秒；
#   * 它跑的这段时间里，**后续 CreateProcess 全被拖慢** —— 同一台机器上
#     `echo hi` 从 0.09 秒变成 44 秒（rdShell 的超时用例因此连续失败）。
# Job Object 是内核对象：把子进程塞进 job，超时直接 TerminateJobObject，
# 整棵子树立刻结束，全程不创建任何进程。
_JOB_API = None  # (kernel32, ) 惰性构建；None = 这套 API 不可用


def _job_api():
    """Build (once) the tiny ctypes surface we need; ``None`` when unavailable."""
    global _JOB_API
    if _JOB_API is not None:
        return _JOB_API or None
    if os.name != "nt":
        _JOB_API = False
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE,
                                                      wintypes.HANDLE]
        kernel32.TerminateJobObject.restype = wintypes.BOOL
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        _JOB_API = (kernel32,)
    except Exception:  # noqa: BLE001 - 没 ctypes/非 Windows：走 taskkill 兜底
        _JOB_API = False
        return None
    return _JOB_API


def _job_create() -> int:
    api = _job_api()
    if not api:
        return 0
    handle = api[0].CreateJobObjectW(None, None)
    return int(handle or 0)


def _job_assign(job: int, proc: subprocess.Popen) -> bool:
    api = _job_api()
    if not job or not api or proc.pid is None:
        return False
    try:
        return bool(api[0].AssignProcessToJobObject(job, int(proc._handle)))  # noqa: SLF001
    except Exception:  # noqa: BLE001
        return False


def _job_terminate(job: int) -> None:
    api = _job_api()
    if not job or not api:
        return
    with contextlib.suppress(Exception):
        api[0].TerminateJobObject(job, 1)


def _job_close(job: int) -> None:
    api = _job_api()
    if not job or not api:
        return
    with contextlib.suppress(Exception):
        api[0].CloseHandle(job)


def _kill_tree(proc: subprocess.Popen, job: int = 0) -> None:
    """End ``proc`` (and, when possible, its whole tree) **promptly**.

    不创建任何外部进程：杀软环境下 `taskkill` 既慢（实测 ~60 s）又会在它运行
    期间拖慢后续所有 CreateProcess（实测 `echo hi` 从 0.09 s 变 44 s）。
    Job Object 不可用时只结束主进程 —— 宁可少杀几个孙进程，也不能让 rdShell 的
    `timeout` 变成空话。
    """
    if os.name == "nt":
        if job:
            _job_terminate(job)       # 内核直接结束整棵子树
        with contextlib.suppress(Exception):
            proc.kill()               # 兜底：job 没分配上也要结束主进程
        return
    try:
        os.killpg(os.getpgid(proc.pid), 9)
    except OSError:
        proc.kill()


def run_command(command: str, timeout: float = DEFAULT_TIMEOUT_S) -> dict:
    """Run `command` through the platform shell; never raises for exit codes."""
    limit = max(0.1, min(float(timeout or DEFAULT_TIMEOUT_S), MAX_TIMEOUT_S))
    started = time.monotonic()
    # Wait for a slot instead of failing after 2 s: a burst of remote commands
    # should queue, not error out. The wait is bounded by the command's own
    # timeout so a caller never blocks longer than it asked to.
    wait_for_slot = min(max(2.0, limit), 60.0)
    if not _SLOTS.acquire(timeout=wait_for_slot):
        return {"exit": 124, "stdout": "", "stderr":
                f"too many concurrent remote commands (>{_MAX_CONCURRENT} "
                f"in flight, waited {int(wait_for_slot)}s)",
                "truncated": False, "timeout": True,
                "durationMs": int((time.monotonic() - started) * 1000)}
    try:
        kwargs: dict = {}
        job = 0
        if os.name == "nt":
            kwargs["creationflags"] = _NO_WINDOW
        else:
            kwargs["start_new_session"] = True
        # shell=True is the feature: rdShell runs the caller's command line
        # verbatim on a PAIRED peer whose source IP matches the stored one.
        # Parsing it ourselves would change quoting the user already chose.
        try:
            proc = subprocess.Popen(command, shell=True,  # nosec B602
                                    stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, **kwargs)
        except OSError as exc:
            # A daemon started with a stripped environment (no COMSPEC/PATH)
            # cannot spawn the platform shell. Report that as a normal result so
            # the caller sees the reason instead of an opaque HTTP 500.
            return {
                "exit": 127,
                "stdout": "",
                "stderr": f"cannot start command on this device: {exc}",
                "truncated": False,
                "timeout": False,
                "durationMs": int((time.monotonic() - started) * 1000),
            }
        # Put the child in a Job Object so a timeout can end the whole tree from
        # the kernel instead of shelling out to `taskkill` (see _kill_tree).
        job = _job_create()
        if job and not _job_assign(job, proc):
            _job_close(job)
            job = 0
        chunks: dict[str, bytes] = {}
        readers = []
        for key, pipe in (("out", proc.stdout), ("err", proc.stderr)):
            t = threading.Thread(target=lambda k=key, p=pipe: chunks.__setitem__(
                k, _drain(p, MAX_OUTPUT_BYTES + 1)), daemon=True)
            t.start()
            readers.append(t)
        timed_out = False
        try:
            proc.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_tree(proc, job)
            # The old code called communicate() with no timeout here: a
            # grandchild that kept the pipe open hung the worker forever.
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc.wait(timeout=5)
        # 子进程已经结束（或被 job 终止），管道里剩的都是已写出的字节：
        # 2 秒足够读完，多等只会把「超时路径」拖成假超时（实测 5+5 秒让一条
        # 2 秒超时的调用变成 11 秒）。
        for t in readers:
            t.join(timeout=2)
        stdout, cut_out = _clip(chunks.get("out", b""))
        stderr, cut_err = _clip(chunks.get("err", b""))
        return {
            "exit": proc.returncode,
            "stdout": stdout,
            "stderr": stderr,
            "truncated": cut_out or cut_err,
            "timeout": timed_out,
            "durationMs": int((time.monotonic() - started) * 1000),
        }
    finally:
        if job:
            _job_close(job)
        _SLOTS.release()
