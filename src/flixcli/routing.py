"""Shared target resolution for CLI/MCP group + direct sends."""
from __future__ import annotations

import time

from . import DEVICE_PORT, is_port_text

# 设备通道的常规候选端口：8891 首选，8891 被官方客户端占用时退回 18991。
# 放在这里而不是从 cli 导入：cli 已经反依赖 routing，反向导入会成环。
ALT_DEVICE_PORTS = (18991,)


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

