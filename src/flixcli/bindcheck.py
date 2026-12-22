"""8891 占用探测：把「端口被别的进程占着」从沉默变成可见状态。

## 现场：8891 被别的进程独占后的真实降级路径

本机装了官方 Flix 桌面端（``C:\\Program Files\\Flix\\flix.exe``），它同时占用
TCP 8891（设备通道）与 UDP 8891（发现组播）。我们的 daemon 起发现监听时：

1. ``Discovery._open()``（``discovery.py:87-101``）对 ``0.0.0.0:8891`` 做 UDP
   ``bind``；端口被占时抛 ``OSError``（Windows 上是 ``WinError 10048``）。
2. ``Discovery.start()``（``discovery.py:103-115``）捕获后返回 ``False``，
   只往 stderr 打一行 ``[discovery] cannot bind UDP 8891 ...``。
3. ``daemon_runtime`` 把 ``bound=False`` 带下去：announce 照发（发送有独立
   socket），并打印 ``discovery listen unavailable; announcing send-only and
   falling back to active LAN scan``（``daemon_runtime.py:613-638``）。
4. 于是**收不到任何 announce（被动发现失效），只能靠主动扫描**——表现就是
   设备列表「时有时无」。

这条结论此前只存在于 stderr：GUI、CLI、doctor 都读不到「8891 被谁占」，
用户看不到状态也看不到原因，只能猜。本模块把判定做成可被上层调用的函数，
让状态、占用者 pid、占用者进程名都能显示出来。

## 为什么不用 psutil

``pyproject.toml`` 的运行依赖只有 aiohttp / cryptography / segno，项目是零
psutil 的：为了一个诊断再引入一个要编译、要按平台分发的依赖不划算。
``netstat -ano`` + ``tasklist`` 是 Windows 自带，够回答「谁在监听这个端口」。

## 为什么必须走 procutil（不许在这里写 subprocess.run）

``subprocess.run(..., capture_output=True, timeout=N)`` 在 Windows 上有陷阱：
超时后 CPython 先 kill 子进程，然后**不带超时**地把管道读干净
（``proc.communicate()``）；只要管道还被孙进程或安全软件注入的进程占着，
那次读取就永久阻塞，``timeout`` 参数等于没写。这是本项目 v2.9.0 修过的真
bug：``ipconfig`` 卡在这个状态，把 GUI 启动链
``_refresh_model_status() -> lan_urls_named()`` 挂死，pytest 卡了 25 分钟
（见 ``procutil.py`` 模块头）。``flixcli.procutil.capture_text()`` 把 stdout
落到临时文件、超时就 kill 并返回空串，所以本模块的两次采集一律走它。

## 探测口径

**``netstat -ano`` 的 ``LISTENING`` 结果是唯一权威；bind 只是快速信息，不能单独
推出「没人监听」。**

Windows 上这两种监听是**不同**的冲突语义（本机 2026-12-15 实测）：

* 别人 ``0.0.0.0:port`` 在听 —— 我们的 ``0.0.0.0:port`` bind 直接
  ``WSAEADDRINUSE``；
* 别人只在**具体地址**（``127.0.0.1:port`` 或 ``[::1]:port``）上听 ——
  我们的 ``0.0.0.0:port`` bind **照样成功**。旧实现因此报 ``ok`` /
  ``degraded=False``，而该端口的回环入站已经归了别人，这正是要被消灭的假绿。

所以判据是：能采集到 netstat 时，以其中的 ``LISTENING`` 行为准（有监听者即
被占，占用者 pid 从该行来；我们自己与外人同时监听时算**外人**，因为受损的是
我们）；netstat 采不到（超时/起不来/空输出）时不许宣称 ``ok`` —— bind 成功但
无法证实，报 ``check_failed``（``degraded=True``，宁可报警也不给假绿）。

POSIX 上不用这条：具体地址监听与 ``0.0.0.0`` 绑定是硬冲突，bind 失败本身就
足够，且没有 ``netstat -ano`` 这条路，所以 bind 成功即 ``ok``、冲突即
``in_use_foreign``（pid 未知），不额外起子进程。

用 TCP 而不是 UDP，**不是**「UDP 探测做不到」，而是「UDP 被占根本不构成降级」：

* TCP 8891 是设备通道，绑定是**独占**的 —— 被别的进程拿走，入站 ``/bubble``、
  ``/file``、``/intent`` 全部不可达，这是真正的损坏；
* UDP 8891 是发现组播，``Discovery._open()`` 刻意设了 ``SO_REUSEADDR``（以及
  macOS 上必需的 ``SO_REUSEPORT``，见 ``discovery.py:87-101``）—— 目的就是和
  别人**共存**监听同一个组播组，所以端口被占时我们通常照样绑得上。也就是说
  「UDP 8891 被占」在多数情况下并不会让发现监听受损，拿它当降级信号会误报。
  （反面教训：正因为共存，v2.9.0 那次隔离实验实例才会收到真实局域网 announce，
  见 ``docs/interop-v2.9.md`` §2.1。）

真正会让 UDP 侧失败的只有 ``SO_REUSEADDR`` 也救不了的情况（例如对端独占了端口
且不允许复用），那时 ``Discovery.start()`` 会返回 ``False``、daemon 打一行
``discovery listen unavailable``，属于**运行时**事实，不适合在这里静态猜测。
本模块只报能证实的：TCP 是否被人拿走。

``degraded`` 的语义是「**我们的**设备通道是否受损」：``ok`` 与 ``in_use_self``
（占用者是我们自己：当前进程，或 ``self_pids`` 里的 pid）为 ``False``；``in_use_foreign``
与 ``check_failed`` 为 ``True``。
"""
from __future__ import annotations

import errno
import os
import socket
import sys

from . import DEVICE_PORT, procutil

DEFAULT_PORT = DEVICE_PORT

_NETSTAT_TIMEOUT = 10.0
_TASKLIST_TIMEOUT = 10.0


def _addr_in_use_codes() -> frozenset[int]:
    """``EADDRINUSE`` 在本机可能出现的 errno 取值。

    POSIX 上是 98；Windows 的 CRT errno 是 100、Winsock 的 ``WSAEADDRINUSE``
    是 10048，而 CPython 还可能直接把 10048 填进 ``OSError.errno``。
    """
    codes = {errno.EADDRINUSE}
    if sys.platform.startswith("win"):
        codes |= {100, 10048}
    return frozenset(codes)


_ADDR_IN_USE = _addr_in_use_codes()


def _windows() -> bool:
    """平台判断单独一个口子，测试可以把它打成非 Windows 走另一条分支。"""
    return sys.platform.startswith("win")


def _is_addr_in_use(exc: OSError) -> bool:
    """这个 bind 失败是不是「端口被占」，而不是权限/协议不支持之类。"""
    if getattr(exc, "winerror", None) in _ADDR_IN_USE:
        return True
    return exc.errno in _ADDR_IN_USE


def _bind_probe(port: int) -> None:
    """试着独占 ``0.0.0.0:port``，端口被占时抛 ``OSError(EADDRINUSE)``。

    不设 ``SO_REUSEADDR``：这里要的就是「我能不能独占」，而 ``SO_REUSEADDR``
    会把「别的进程正听着」伪装成可以绑定。

    .. warning::
       **bind 成功不等于没人监听**（Windows）：别人只在 ``127.0.0.1:port`` /
       ``[::1]:port`` 上 listen 时，``0.0.0.0:port`` 仍能绑上。本函数的结论只
       能当快速信息，权威判定见 ``_tcp_listener_pids``。
    """
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("0.0.0.0", int(port)))
    finally:
        probe.close()


def _local_port(token: str) -> int | None:
    """``netstat`` 本地地址列里的端口号；不是可解析的 ``addr:port`` 给 ``None``。

    覆盖 ``0.0.0.0:8891``、``127.0.0.1:8891``、``[::]:8891``、``[::1]:8891``：
    统一从最右一个冒号切（IPv6 里冒号很多，只有最后一段是端口）。
    """
    if ":" not in token:
        return None
    head, _, tail = token.rpartition(":")
    if not head or not tail.isdigit():
        return None
    port = int(tail)
    if not 0 < port < 65536:
        return None
    return port


def _tcp_listener_pids(port: int) -> list[int] | None:
    """``netstat -ano`` 里 ``:port`` 上处于 ``LISTENING`` 的 pids（按出现顺序去重）。

    比 ``_bind_probe`` 权威：**具体地址上的监听也能看见**，而 wildcard bind 对
    它毫无察觉（见 ``_bind_probe`` 的 warning）。

    返回 ``None`` 表示**这次没采集到**（超时、起不来、输出为空）——调用方必须
    与「采集到了、没有监听者」（``[]``）区分开，否则又会造出假绿。

    ``TIME_WAIT`` 行的 pid 恒为 0、UDP 端点没有 ``STATE`` 列，这两类都不算
    「谁在监听」；pid 为 0 的占位行同样跳过（没有可报的占用者）。
    """
    out = procutil.capture_text(["netstat", "-ano"], timeout=_NETSTAT_TIMEOUT)
    if not out:
        return None
    pids: list[int] = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 5:
            continue
        if parts[0].upper() != "TCP" or parts[3].upper() != "LISTENING":
            continue
        if _local_port(parts[1]) != port:
            continue
        if parts[4].isdigit():
            pid = int(parts[4])
            if pid > 0 and pid not in pids:
                pids.append(pid)
    return pids


def _pid_name(pid: int) -> str:
    """``tasklist`` 里的进程名（如 ``flix.exe``）；查不到给空串，绝不抛。"""
    out = procutil.capture_text(
        ["tasklist", "/FI", f"PID eq {int(pid)}", "/FO", "CSV", "/NH"],
        timeout=_TASKLIST_TIMEOUT)
    for line in out.splitlines():
        if "," not in line:
            # 没有匹配进程时 tasklist 打的是
            # "INFO: No tasks are running which match the specified criteria."
            # 只有一行中文/英文提示，没有 CSV 列。
            continue
        name = line.split(",", 1)[0].strip().strip('"').strip()
        if name and not name.upper().startswith("INFO:"):
            return name
    return ""


def check_port(port: int = DEFAULT_PORT, *,
               self_pids: set[int] | None = None) -> dict:
    """探测 ``port`` 被谁占着，返回固定五个字段。

    ``self_pids`` 是「我们自己的进程」集合（daemon 的 pid、子进程 pid…）：
    占用者落在里面报 ``in_use_self``，否则 ``in_use_foreign``。

    **当前进程的 pid 永远算自己**，不需要调用方传进来：生产里两个调用点
    （``desktop_api._device_port_state()``、``cli.cmd_self()``）都是
    ``check_port(port)`` 裸调用。少了这条，daemon 自己监听设备通道端口时会被报成
    ``in_use_foreign``，GUI 就常驻一条假的「被别的进程占用 · 仅发送模式」。

    返回 ``{"state", "port", "owner_pid", "owner_name", "degraded"}``：

    * ``state``：``ok`` / ``in_use_foreign`` / ``in_use_self`` / ``check_failed``
    * ``port``：探测的端口（原样 int）
    * ``owner_pid``：占用者 pid，未知 ``None``
    * ``owner_name``：占用者进程名，未知 ``""``
    * ``degraded``：我们的发现监听是否受损（见模块 docstring 的口径）

    诊断函数**不抛异常**：任何意外都落成 ``check_failed`` + ``degraded=True``，
    宁可报警也不给假绿。

    判定顺序（Windows）：先 bind 占位探一次（快、能立刻发现 wildcard 冲突），
    再用 ``netstat -ano`` 的 ``LISTENING`` 行做**权威**判定 —— 因为 bind 成功
    完全可能只是别人在具体地址上监听（见模块 docstring 的探测口径）。采集不到
    netstat 时 bind 成功不构成证据，落 ``check_failed``。
    """
    result: dict = {"state": "ok", "port": port, "owner_pid": None,
                    "owner_name": "", "degraded": False}
    try:
        target = int(port)
    except (TypeError, ValueError):
        return {**result, "state": "check_failed", "degraded": True}
    result["port"] = target

    bind_in_use = False
    try:
        _bind_probe(target)
    except OSError as exc:
        if not _is_addr_in_use(exc):
            # 权限不足、协议栈不支持之类：同样不能对外宣称「可用」。
            return {**result, "state": "check_failed", "degraded": True}
        bind_in_use = True
    except Exception:  # noqa: BLE001 - 诊断接口不许把异常带给 GUI 线程
        return {**result, "state": "check_failed", "degraded": True}

    # bind 冲突但不知道是谁：先按「被占，占用者未知」兜底，netstat 能补上就补。
    occupied = {**result, "state": "in_use_foreign", "degraded": True}

    if not _windows():
        # 非 Windows 没有 netstat -ano 这条路，也没有「具体地址能与 wildcard
        # 共存」这回事：bind 的结论就是结论。
        return occupied if bind_in_use else result

    try:
        listeners = _tcp_listener_pids(target)
        if listeners is None:
            # 采集失败：bind 成功不能被当成「没人监听」（具体地址监听会漏判），
            # bind 冲突则维持「被占，不知道是谁」。
            return occupied if bind_in_use else {**result,
                                                 "state": "check_failed",
                                                 "degraded": True}
        if not listeners:
            return occupied if bind_in_use else result
        # 当前进程永远算「自己」：调用方（desktop_api / flix self）都不传
        # self_pids，只靠入参就会把自己的监听报成 foreign（见函数 docstring）。
        own = {os.getpid()} | set(self_pids or ())
        foreign = [pid for pid in listeners if pid not in own]
        # 我们和外人同时听着同一个端口时算外人：受损的是我们的入站通道。
        owner = foreign[0] if foreign else listeners[0]
        is_own = not foreign
        return {"state": "in_use_self" if is_own else "in_use_foreign",
                "port": target, "owner_pid": owner,
                "owner_name": _pid_name(owner), "degraded": not is_own}
    except Exception:  # noqa: BLE001
        return {**result, "state": "check_failed", "degraded": True}
