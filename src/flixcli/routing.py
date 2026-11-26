"""Shared target resolution for CLI/MCP group + direct sends."""
from __future__ import annotations

import contextlib

from . import DEVICE_PORT, is_port_text

# RelayDesk 的两个常规设备端口：8891（首选）与 18991（8891 被占用时）。
_SIBLING_PORTS = {8891: 18991, 18991: 8891}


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
