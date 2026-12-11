"""Device presence policy (and the read-side trust level of a message source).

A peer is "online" only while its last contact (announce or probe) is inside
PRESENCE_TTL_MS. Stored devices keep their IP forever, so IP presence alone
would paint stale entries green after a restart.

v2.9.0 adds :func:`trust_level`: the **read-side** answer to "may I keep this
message?". Official Flix 2.4.0+127 has no "accept pairing" UI at all, so a 403
on a first message makes it vanish for the user while the official app still
shows it as sent (docs/interop-v2.9-baseline.md §G2). Paired senders are
``paired``; a sender that is merely *discovered at the source address* is
``unverified`` — its text is kept and flagged, never trusted for anything
privileged (files, clipboard, rdShell, rdAgent all still require pairing).
"""
from __future__ import annotations

import time

PRESENCE_TTL_MS = 90_000

# Read-side trust levels (stored/derived, never granted by an inbound message).
TRUST_PAIRED = "paired"        # in pair_devices: fact established by pairing
TRUST_UNVERIFIED = "unverified"  # known address only: kept, flagged, no capability
TRUST_UNKNOWN = "unknown"      # not in the device table at all: dropped


def trust_level(store, fingerprint: str) -> str:
    """``paired`` / ``unverified`` / ``unknown`` for a message source.

    Derived, never persisted: ``pair_devices`` is the only thing that upgrades
    a sender, so a bubble can carry a flag that the UI renders as a badge
    without giving that source any capability (``capability_grants`` stays the
    gate — pairing only auto-grants ``message``).

    Never raises. This runs inside ``Store.bubbles()``, i.e. on the GUI's
    render path — a sqlite lock (two instances on one state dir, a WAL
    checkpoint, an antivirus handle) must not blank out the chat list. When
    the read fails we answer ``unverified``: the badge is the conservative
    direction (warn the user) and the *actual* trust decision is still taken
    by ``pair_devices`` on the write side, so a wrong read-side hint cannot
    grant anything.
    """
    if not isinstance(fingerprint, str) or not fingerprint:
        return TRUST_UNKNOWN
    try:
        if store.is_paired(fingerprint):
            return TRUST_PAIRED
        row = store.con.execute(
            "SELECT 1 FROM persistence_devices WHERE fingerprint=?",
            (fingerprint,)).fetchone()
    except Exception:  # noqa: BLE001 - a read-side helper must never throw
        return TRUST_UNVERIFIED
    return TRUST_UNVERIFIED if row else TRUST_UNKNOWN


def is_online(device: dict, now_ms: int | None = None) -> bool:
    """True when the device has an IP and a seenAt inside the TTL window."""
    if not device or not device.get("ip"):
        return False
    try:
        seen = int(device.get("seenAt") or 0)
    except (TypeError, ValueError):
        return False
    if seen <= 0:
        return False
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    return now - seen <= PRESENCE_TTL_MS
