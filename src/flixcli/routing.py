"""Shared target resolution for CLI/MCP group + direct sends."""
from __future__ import annotations

import contextlib
import time

from . import DEVICE_PORT, is_port_text

# RelayDesk 的两个常规设备端口：8891（首选）与 18991（8891 被占用时）。
_SIBLING_PORTS = {8891: 18991, 18991: 8891}

# 设备通道的常规候选端口：8891 首选，8891 被官方客户端占用时退回 18991。
# 放在这里而不是从 cli 导入：cli 已经反依赖 routing，反向导入会成环。
ALT_DEVICE_PORTS = (18991,)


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
                       *, pair_if_needed: bool = True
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
    for candidate in (port, port_arg, _sibling_port_for_resolution(port or port_arg)):
        if candidate and int(candidate) not in candidates:
            candidates.append(int(candidate))

    # Two passes on purpose. The same machine very often runs two different
    # services on 8891 and 18991 (official Flix + RelayDesk), so answering
    # "on the port we guessed" is NOT proof we reached the peer the user
    # meant. First hunt for the fingerprint we resolved; only if it is gone
    # from every candidate port do we accept that the peer changed identity.
    answers: list[tuple[int, dict]] = []
    for candidate in candidates:
        try:
            modal = await ping_v2(ip, ident, port=candidate,
                                  device_port=DEVICE_PORT, timeout=3.0)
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

    Returns (ip, port, fingerprint, status), status one of:
      "paired"         resolved row is already paired (no network probe)
      "address-drift"  peer proved a paired fingerprint at a new address
      "not-paired"     peer answered, but its fingerprint is not paired
      "unreachable"    nobody answered /ping_v2 — pairing state is unknown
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
        return ip, port, fp, "unreachable"
    if not store.is_paired(peer_fp):
        return ip, answered_port, peer_fp, "not-paired"
    old = _remember_peer_address(store, peer_fp, ip, answered_port)
    return ip, answered_port, peer_fp, (
        "address-drift" if old and old != ip else "paired")

