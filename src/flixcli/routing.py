"""Shared target resolution for CLI/MCP group + direct sends."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

from . import DEVICE_PORT, PROBE_PORTS, is_port_text

# RelayDesk 的两个常规设备端口：8891（首选）与 18991（8891 被占用时）。
_SIBLING_PORTS = {8891: 18991, 18991: 8891}

# 本机 Desktop API 的候选端口（与 GUI 的 LocalApi.CANDIDATE_PORTS 同序，
# 但这里不 import gui —— 那是 Qt 世界，CLI 不能依赖它）。
LOCAL_API_PORTS = (18998, 8898, 19098, 19598, 18997, 18996)

_local_port_cache: tuple[float, int] = (0.0, 0)
_LOCAL_PORT_TTL_S = 10.0


def _local_api_identity(port: int, timeout: float = 0.25) -> tuple[int, int]:
    """Ask a loopback Desktop API for ``(device_port, pid)`` of our daemon.

    Uses ``/api/overview`` on purpose: the **official** desktop app answers
    ``/api/self`` too (and reports its *API* port there), so probing
    ``/api/self`` would make us advertise the official client's 8898 as our
    device port. ``/api/overview`` is a flix-cli extension the official
    returns 404 for (baseline §2.2 #28), which makes it a reliable
    "this is one of ours" marker.
    """
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/overview",
                                   timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except (OSError, ValueError, urllib.error.URLError):
        return 0, 0
    me = (data or {}).get("self") if isinstance(data, dict) else None
    if not isinstance(me, dict):
        return 0, 0
    try:
        return int(me.get("port") or 0), int(me.get("pid") or 0)
    except (TypeError, ValueError):
        return 0, 0


def _local_api_device_port(port: int, timeout: float = 0.25) -> int:
    """Ask a loopback Desktop API which device port it serves."""
    return _local_api_identity(port, timeout)[0]


def local_runtime_info() -> tuple[int, int]:
    """Return ``(device_port, pid)`` of our loopback daemon, if one answers.

    ``flix self`` runs in its own process; treating only ``os.getpid()`` as
    "self" makes the healthy ``flix serve``/``flixd`` listener look foreign.
    The PID comes from our ``/api/overview`` extension, never from the
    official client's ``/api/self``.  With no daemon (or an old build without
    ``pid``) return the advertised fallback port and PID ``0``.
    """
    env = os.environ.get("FLIX_DEVICE_PORT", "").strip()
    env_port = int(env) if env.isdigit() else 0
    for candidate in LOCAL_API_PORTS:
        device_port, pid = _local_api_identity(candidate)
        if 0 < device_port < 65536:
            return (env_port or device_port), pid
    return (env_port or DEVICE_PORT), 0


def local_advertised_port() -> int:
    """The device port **this machine actually serves**, for self-reporting.

    v2.9.0 G4: our ``deviceModal`` used to advertise a hardcoded
    ``DEVICE_PORT`` (8891) no matter which port the instance really listened on.
    The official client believes the announcement — it recorded our
    fingerprint with ``port=8891`` and then sent our messages to *its own*
    8891, so they never arrived (baseline §4.4, the 12:36:33 self-loop).

    Resolution order, cheapest and most explicit first:

    1. ``FLIX_DEVICE_PORT`` (set by tests/launcher scripts);
    2. a loopback Desktop API that answers ``/api/self`` — its ``port`` field
       *is* the device port of the running daemon (cached for 10 s);
    3. :data:`DEVICE_PORT` (8891) — the same answer the old code always gave.
    """
    global _local_port_cache
    env = os.environ.get("FLIX_DEVICE_PORT", "").strip()
    if env.isdigit():
        return int(env)
    cached_at, cached = _local_port_cache
    if cached and time.monotonic() - cached_at < _LOCAL_PORT_TTL_S:
        return cached
    for candidate in LOCAL_API_PORTS:
        found = _local_api_device_port(candidate)
        if found and 0 < found < 65536:
            _local_port_cache = (time.monotonic(), found)
            return found
    return DEVICE_PORT


# 设备通道的备用候选端口：从统一常量 PROBE_PORTS（8891 → 18991 → 8892）里
# 去掉首选 DEVICE_PORT。8892 是官方 Android Flix 2.0.7 的真实端口，放最后。
# 放在这里而不是从 cli 导入：cli 已经反依赖 routing，反向导入会成环。
ALT_DEVICE_PORTS = tuple(p for p in PROBE_PORTS if p != DEVICE_PORT)

# 发现层的候选回退预算：缓存地址彻底失效时（DHCP 换址、Wi-Fi 切 USB 桥、热点
# 模式下手机变成网关），除了同机兄弟端口还要能扫默认网关和本机 /24 邻居。
# 上限 16 个候选、并发 300 ms —— 这是「找地址」，**不是**「信任」：命中之后
# 仍要 HMAC challenge 证明对方持有配对密钥。
SUBNET_PROBE_LIMIT = 16
SUBNET_PROBE_BUDGET_S = 0.3


def _sibling_port_for_resolution(port: int | None) -> int | None:
    """同一台机器上的另一个设备端口，用来在缓存端口过期时补一次尝试。"""
    if not port:
        return None
    return _SIBLING_PORTS.get(int(port))


def _prefer_paired(store, rows: list[dict]) -> dict:
    """Pick the row that is actually usable: paired first, then as given."""
    for row in rows:
        if store.is_paired(row["fingerprint"]):
            return row
    return rows[0]


def resolve_target(store, to: str) -> tuple[str | None, int | None, str]:
    """fingerprint (exact/prefix), or ip[:port] -> (ip, port, fingerprint).

    Falls back to the persisted device table (persistence_devices), mirroring
    how the official client reaches already-running peers (discovery only
    announces at peer startup).

    An `ip:port` target must honour the **port**: discovery leaves placeholder
    rows (`ip:192.168.0.9:8891`) next to the real paired device on :18991, and
    matching on the address alone made `flix shell 192.168.0.9:18991` answer
    "not-paired" for a device that is paired on exactly that port.
    """
    port = None
    target = to
    head, _, tail = to.rpartition(":")
    if is_port_text(tail):
        target, port = head, int(tail)
    rows = store.devices()
    # A fingerprint (or prefix) names one device unambiguously.
    for row in rows:
        if row["fingerprint"].startswith(target) and row.get("ip"):
            return row["ip"], (port or row.get("port")), row["fingerprint"]
    if not is_port_text(target.replace(".", "")):
        return None, port, to
    same_ip = [row for row in rows if row.get("ip") == target]
    if port is not None:
        exact = [row for row in same_ip
                 if int(row.get("port") or 0) == int(port)]
        # 同一 IP 上往往同时躺着一堆「发现」留下的占位行（fingerprint 形如
        # ``ip:192.168.0.9:18991``）和真正配对的设备。占位行也占着端口号，
        # 于是 `flix shell <ip>:<那个端口>` 会匹配到占位行、报 not-paired ——
        # 明明这台机器就在同一个 IP 上配对过。所以只有「端口对上且真的配对」
        # 才用它；否则落到下面按 IP 的兜底（并保留请求的端口，
        # `_sibling_device_port` 会再试另一个候选端口）。
        paired_exact = [row for row in exact
                        if store.is_paired(row["fingerprint"])]
        if paired_exact:
            chosen = _prefer_paired(store, paired_exact)
            return chosen["ip"], int(port), chosen["fingerprint"]
    if same_ip:
        chosen = _prefer_paired(store, same_ip)
        return chosen["ip"], (port or chosen.get("port")), chosen["fingerprint"]
    return target, port, to


async def resolve_live(store, ident: dict, to: str,
                       port_arg: int | None = None,
                       *, pair_if_needed: bool = True,
                       device_port: int | None = None
                       ) -> tuple[str | None, int | None, str]:
    """Resolve a target and then **ask the peer who it actually is**.

    This costs one extra round trip, so it must NOT sit on the hot path of every
    message (measured: +60 ms per send on a LAN, ~4.7x the bare delivery time).
    Use it for explicit operations (pairing, diagnostics) and for the repair step
    in :func:`deliver_with_repair` when a send has already failed.

    The device table is a cache built from unsigned discovery announces, and it
    goes stale in two very common ways:

      * a machine switches which service owns the port (official Flix takes
        8891, so RelayDesk falls back to 18991) - the cached row still says
        8891 and every send dies on a dead port;
      * a machine mints a new fingerprint (fresh state dir, wiped prefs) - the
        cached row names an identity the peer no longer claims, so the receiver
        drops the bubble as unpaired while the sender believes it succeeded.

    Both look like "connected but nothing arrives". So: ping the address, take
    the fingerprint the peer really claims, heal the cache, and auto-pair when
    the peer is a LAN neighbour (the remote side already accepts that).

    Returns ``(ip, port, fingerprint)``; falls back to the cached answer when
    the peer does not answer at all, so callers still produce a useful error.
    """
    from .channel import pair_device, ping_v2

    ip, port, fp = resolve_target(store, to)
    if not ip:
        return ip, port, fp

    candidates: list[int] = []
    for candidate in (port, port_arg,
                      _sibling_port_for_resolution(port or port_arg),
                      *ALT_DEVICE_PORTS):
        if candidate and int(candidate) not in candidates:
            candidates.append(int(candidate))

    # Two passes on purpose. The same machine very often runs two different
    # services on 8891 and 18991 (official Flix + RelayDesk), so answering
    # "on the port we guessed" is NOT proof we reached the peer the user
    # meant. First hunt for the fingerprint we resolved; only if it is gone
    # from every candidate port do we accept that the peer changed identity.
    answers: list[tuple[int, dict]] = []
    # 自报身份用**真实设备端口**（v2.9.0 G4）。写死 8891 会让对端把我们的地址
    # 记成它自己的端口：官方桌面端随后把消息发回 127.0.0.1:8891（它自己），
    # 我们永远收不到（baseline §4.4）。
    advertised = int(device_port or local_advertised_port() or DEVICE_PORT)
    for candidate in candidates:
        try:
            modal = await ping_v2(ip, ident, port=candidate,
                                  device_port=advertised, timeout=3.0)
        except Exception:  # noqa: BLE001 - try the next port
            continue
        if modal.get("fingerprint"):
            answers.append((candidate, modal))

    chosen: tuple[int, dict] | None = None
    if fp:
        chosen = next(((p, m) for p, m in answers
                       if m.get("fingerprint") == fp), None)
    if chosen is None and answers:
        # Same address, different identity: the peer re-minted its fingerprint.
        chosen = answers[0]
    if chosen is None:
        return ip, port, fp

    live_port, modal = chosen
    live_fp = str(modal.get("fingerprint") or "")
    # 同一 (ip, port) 只可能有一个服务在听：探测已经证明这个端口答的是 live_fp，
    # 那么表里其它指向同一端口的指纹一定是旧身份（换状态目录、换端口后又换回来）。
    # 留着它们只会让设备列表长出「同名 · 幽灵端口」，点进去还会发给不存在的服务。
    with contextlib.suppress(Exception):
        store.con.execute(
            "DELETE FROM persistence_devices"
            " WHERE ip=? AND port=? AND fingerprint<>?",
            (ip, live_port, live_fp))
        store.con.commit()
    # Heal the cache so the next command does not have to probe again.
    store.upsert_device(
        live_fp,
        alias=str(modal.get("alias") or ""),
        device_model=str(modal.get("deviceModel") or ""),
        port=live_port, version=modal.get("version"),
        ip=ip, os_name=str(modal.get("os") or ""))
    if not store.is_paired(live_fp) and pair_if_needed:
        # The peer is a LAN neighbour we already know how to trust; ask it
        # to pair (our own peers mark this so the far side needs no prompt).
        with contextlib.suppress(Exception):
            await pair_device(ip, ident["fingerprint"], live_fp, "",
                              port=live_port, auto=True)
    return ip, live_port, live_fp


# Failures that are safe to retry after repairing the cache.
#   unreachable : TCP never connected -> the peer certainly did not get it;
#   rejected    : the peer answered and refused (403 unpaired / stale id).
# `timeout` is deliberately excluded: the request may have been delivered and
# only the reply lost, and retrying would duplicate the message.
_REPAIRABLE = ("unreachable", "rejected")


def _result_kind(result) -> str:
    """失败种类：既支持抛 PeerError，也支持返回 {'ok': False, 'error': ...}。

    `files.send_file` 把失败包在字典里（不是异常），所以只捕异常会让文件的
    过期缓存永远修不了 —— 那正是用户报的「发送文件失败」。
    """
    if isinstance(result, dict) and result.get("ok") is False:
        return str(result.get("error") or "")
    return ""


async def deliver_with_repair(store, ident: dict, to: str, deliver, *,
                              port_arg: int | None = None):
    """Cache first, repair only when delivery proves the cache wrong.

    ``deliver(ip, port, fingerprint)`` performs the actual send; it may raise
    ``PeerError`` or return a dict with ``ok: False``. One extra round trip on
    the happy path was ~60 ms per message for a LAN chat; one round trip *only
    after a failure* costs nothing when the cache is right and still fixes the
    stale-cache cases.

    Returns ``(result, repaired)``.
    """
    from .channel import PeerError

    def repairable(kind: str) -> bool:
        return kind in _REPAIRABLE

    ip, port, fp = resolve_target(store, to)
    if not ip:
        return await deliver(ip, port, fp), False
    try:
        result = await deliver(ip, port, fp)
    except PeerError as error:
        if not repairable(getattr(error, "kind", "")):
            raise
        return await _repair_and_retry(store, ident, to, port_arg, deliver,
                                       (ip, port, fp), None)
    if not repairable(_result_kind(result)):
        return result, False
    return await _repair_and_retry(store, ident, to, port_arg, deliver,
                                   (ip, port, fp), result)


async def _repair_and_retry(store, ident, to, port_arg, deliver, before,
                            original):
    from .channel import PeerError

    repaired_ip, repaired_port, repaired_fp = await resolve_live(
        store, ident, to, port_arg)
    if not repaired_ip or (repaired_ip, repaired_port, repaired_fp) == before:
        if original is not None:
            return original, False
        raise PeerError("unreachable", "repair found no other endpoint")
    return await deliver(repaired_ip, repaired_port, repaired_fp), True


def _device_row(store, fingerprint: str) -> dict | None:
    """The persistence_devices row for `fingerprint`, or None."""
    for row in store.devices():
        if row["fingerprint"] == fingerprint:
            return row
    return None


def _remember_peer_address(store, fingerprint: str, ip: str,
                           port: int | None) -> str:
    """Write a ping_v2-proven address back to the device table; return the old IP.

    The target of a send is a *location* that can drift (DHCP, Wi-Fi -> USB
    bridge, NAT); the pairing is the fingerprint. Once the peer itself has
    confirmed "I am <fingerprint> and I answer here", the stale address is
    worse than useless: it makes every later command look unpaired.
    """
    row = _device_row(store, fingerprint)
    old = (row.get("ip") or "") if row else ""
    new_port = int(port or (row.get("port") if row else 0) or DEVICE_PORT)
    if row:
        store.con.execute(
            "UPDATE persistence_devices SET ip=?, port=?, insert_or_update_time=?"
            " WHERE fingerprint=?",
            (ip, new_port, int(time.time() * 1000), fingerprint))
        store.con.commit()
    else:
        store.upsert_device(fingerprint, ip=ip, port=new_port)
    return old


def _probe_ports(port: int | None) -> list[int]:
    """Ports to try for an address target, in order, without duplicates."""
    out: list[int] = []
    for candidate in (port, DEVICE_PORT, *ALT_DEVICE_PORTS):
        try:
            value = int(candidate or 0)
        except (TypeError, ValueError):
            continue
        if value and 0 < value < 65536 and value not in out:
            out.append(value)
    return out


# 默认路由的两种文本形态：Windows `route print` 与 Linux `ip route`。
_DEFAULT_ROUTE_RE = re.compile(
    r"^\s*0\.0\.0\.0\s+0\.0\.0\.0\s+(\d+\.\d+\.\d+\.\d+)", re.MULTILINE)
_DEFAULT_VIA_RE = re.compile(r"\bdefault\s+via\s+(\d+\.\d+\.\d+\.\d+)")


_GATEWAY_CACHE: tuple[float, str] = (0.0, "")
_GATEWAY_TTL_S = 30.0


def _default_gateway() -> str:
    """本机默认网关的 IPv4 地址；拿不到（或明显非法）返回空串。

    热点模式下手机**常常就是网关**（Windows 移动热点把对端设成 192.168.137.1），
    所以缓存地址彻底失效时，它是第一个值得试的候选。只用标准库 + 1.5 s 超时；
    任何失败都返回空串（发现层不允许因为拿不到网关而失败）。结果缓存 30 秒：
    它在「解析失败」这条路径上，而失败往往连续发生。
    """
    global _GATEWAY_CACHE
    cached_at, cached = _GATEWAY_CACHE
    if cached and time.monotonic() - cached_at < _GATEWAY_TTL_S:
        return cached
    commands: list[list[str]] = []
    if sys.platform == "win32":
        commands.append([
            "powershell", "-NoProfile", "-Command",
            "(Get-NetRoute -DestinationPrefix '0.0.0.0/0' |"
            " Sort-Object RouteMetric | Select-Object -First 1).NextHop"])
        commands.append(["route", "print", "-4", "0.0.0.0"])
    else:
        commands.append(["ip", "route", "show", "default"])
    for command in commands:
        try:
            completed = subprocess.run(command, capture_output=True, text=True,
                                       timeout=1.5, encoding="utf-8",
                                       errors="replace")
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
        text = completed.stdout or ""
        for pattern in (_DEFAULT_ROUTE_RE, _DEFAULT_VIA_RE):
            match = pattern.search(text)
            if match:
                candidate = match.group(1).strip()
                if is_port_text(candidate.replace(".", "")) and not \
                        candidate.startswith("127."):
                    _GATEWAY_CACHE = (time.monotonic(), candidate)
                    return candidate
    _GATEWAY_CACHE = (time.monotonic(), "")
    return ""


def _subnet_candidates(limit: int = SUBNET_PROBE_LIMIT) -> list[str]:
    """本机所在 /24 的邻居（排除自己），最多 ``limit`` 个。

    排在网关后面，用来救「对端换了地址、又不在网关」这种最常见的家用/办公
    网段漂移。截断到 16 个候选是有意的：这是**每条命令一次**的兜底，不是
    全网扫描（主动发现走 ``discovery.scan_lan``）。
    """
    try:
        from .discovery import local_hosts
        hosts = local_hosts()
    except Exception:  # noqa: BLE001 - 兜底路径，拿不到网段就跳过
        return []
    return [str(host) for host in hosts][:max(1, int(limit))]


async def _sweep_candidates(ping, ident: dict, device_port: int,
                            skip: set[str], timeout: float) -> list[tuple[str, int, dict]]:
    """并发探测「默认网关 + 本机 /24 邻居」，返回所有正常应答。

    总预算 :data:`SUBNET_PROBE_BUDGET_S`（并发，超时即取消），任何异常都当作
    「这个候选不存在」。**探测结果只是地址**：调用方仍须用 HMAC challenge 证明
    对端持有配对密钥才可信。
    """
    targets: list[str] = []
    for ip in [_default_gateway(), *_subnet_candidates()]:
        if ip and ip not in targets and ip not in skip:
            targets.append(ip)
    if not targets:
        return []
    ports = _probe_ports(device_port)

    async def probe(ip: str, port: int):
        try:
            modal = await ping(ip, ident, port=port, device_port=device_port,
                               timeout=timeout)
        except Exception:  # noqa: BLE001 - try the next candidate
            return None
        if isinstance(modal, dict) and modal.get("fingerprint"):
            return ip, port, modal
        return None

    tasks = [asyncio.ensure_future(probe(ip, port))
             for ip in targets for port in ports]
    done, pending = await asyncio.wait(tasks, timeout=SUBNET_PROBE_BUDGET_S)
    for task in pending:
        task.cancel()
    with contextlib.suppress(Exception):
        await asyncio.gather(*pending, return_exceptions=True)
    answers: list[tuple[str, int, dict]] = []
    for task in done:
        with contextlib.suppress(Exception):
            result = task.result()
            if result:
                answers.append(result)
    return answers


async def _confirm_peer(ip: str, port: int, fingerprint: str) -> bool:
    """HMAC challenge：证明 ``ip:port`` 上的对端确实持有 ``fingerprint`` 的密钥。

    返回 False 只在「对端有挑战路由但签名不对」时出现（冒充者）；没有密钥可挑
    战（老配对）或挑战端点不可用（老版本 404 / 网络抖动）返回 True —— 那种情况
    只能按旧配对降级，不能据此判死一个能应答的地址。
    """
    from .channel import verify_peer_signature

    try:
        verdict = await verify_peer_signature(ip, fingerprint, port=port)
        if verdict is False:
            print(f"[trust] HMAC challenge rejected at {ip}:{port} for "
                  f"{fingerprint[:8]}: the host answers /ping_v2 with this "
                  f"fingerprint but cannot sign — refusing to trust it",
                  file=sys.stderr, flush=True)
            return False
        return True
    except Exception:  # noqa: BLE001 - 挑战失败不等于地址不可信
        return True


async def resolve_target_async(store, ident: dict, to: str, *,
                               ping=None, device_port: int = DEVICE_PORT,
                               timeout: float = 2.0
                               ) -> tuple[str | None, int | None, str, str]:
    """Resolve like `resolve_target`, but prove pairing by fingerprint, not address.

    Field case: `flix shell 127.0.0.1:18991 -- getprop ...` answered
    "not-paired" although the device at that endpoint *is* paired — its stored
    address was just an older one. An address is where we last saw a peer, not
    who the peer is.

    When the sync table says the target is not paired, ask the peer at that
    address for its fingerprint over /ping_v2: a paired fingerprint means the
    address drifted, so the new location is written back and the command
    continues. Never answers "unreachable" as "not-paired": the two failures
    need different fixes (network vs `flix pair`).

    候选回退链（发现层，与鉴权层解耦）：原 ``ip:port`` -> 同机兄弟端口
    （8891/18991）-> 默认网关（热点模式下手机常常就是网关）-> 本机 /24 子网
    （最多 16 个候选、并发 300 ms 预算）。**「找到地址」不等于「信任」**：有这个
    peer 的共享密钥时，任何候选命中后仍必须用 HMAC challenge 证明对方真的持有
    密钥；挑战被拒说明是冒充者，按不可达处理。无密钥的老设备只允许基础通道。

    Returns (ip, port, fingerprint, status), status one of:
      "paired"         resolved row is already paired (no network probe)
      "address-drift"  peer proved a paired fingerprint at a new address
      "not-paired"     peer answered, but its fingerprint is not paired
      "unreachable"    nobody answered /ping_v2 (or the HMAC challenge was
                       refused) — pairing state is unknown
      "no-device"      the target itself could not be resolved
    """
    ip, port, fp = resolve_target(store, to)
    if not ip:
        return None, port, fp, "no-device"
    if store.is_paired(fp):
        return ip, port, fp, "paired"
    # 不是已知指纹、也没配对：把它当成「位置」，去现场让对端自证。
    if ping is None:
        from .channel import ping_v2
        ping = ping_v2
    peer_fp = ""
    answered_port = port
    for candidate in _probe_ports(port):
        try:
            modal = await ping(ip, ident, port=candidate,
                               device_port=device_port, timeout=timeout)
        except Exception:
            continue
        candidate_fp = str((modal or {}).get("fingerprint") or "")
        if candidate_fp:
            peer_fp = candidate_fp
            answered_port = candidate
            break
    if not peer_fp:
        # 缓存地址连兄弟端口都不应答：退到「默认网关 + 本机 /24」的候选链。
        # 只把**已配对**的指纹当成命中 —— 否则同网段随便一台未知设备就能把
        # 一次解析变成 "not-paired"，用户看到的报错就指错了方向。
        for hit_ip, hit_port, modal in await _sweep_candidates(
                ping, ident, device_port, {ip}, timeout):
            candidate_fp = str(modal.get("fingerprint") or "")
            if candidate_fp and store.is_paired(candidate_fp):
                ip, peer_fp, answered_port = hit_ip, candidate_fp, hit_port
                break
    if not peer_fp:
        return ip, port, fp, "unreachable"
    if not store.is_paired(peer_fp):
        return ip, answered_port, peer_fp, "not-paired"
    # 鉴权层：找到地址不等于信任。有密钥就必须过 HMAC challenge。
    if not await _confirm_peer(ip, answered_port, peer_fp):
        return ip, answered_port, peer_fp, "unreachable"
    old = _remember_peer_address(store, peer_fp, ip, answered_port)
    return ip, answered_port, peer_fp, (
        "address-drift" if old and old != ip else "paired")

