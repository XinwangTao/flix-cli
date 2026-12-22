"""flixcli package: interoperable reimplementation of the Flix LAN protocol."""

import ipaddress
import json
import os
import socket
import struct
import sys
import time

try:  # single source of truth: the installed package metadata
    from importlib.metadata import PackageNotFoundError, version as _dist_version
    try:
        __version__ = _dist_version("flixcli")
    except PackageNotFoundError:  # running from a source tree without install
        __version__ = "0.0.0+source"
except ImportError:  # pragma: no cover - Python < 3.8
    __version__ = "0.0.0+source"

# A checkout that was never `pip install`ed still has to report the version it
# ships as: `flix --version`, `flix self` and MCP serverInfo surface this, and
# tests/test_version.py holds it to pyproject.toml.
if __version__ in ("0.0.0+source", "0.1.0"):
    try:
        import tomllib as _toml
        from pathlib import Path as _Path
        _pyproject = _Path(__file__).resolve().parents[2] / "pyproject.toml"
        __version__ = str(_toml.loads(
            _pyproject.read_text(encoding="utf-8"))["project"]["version"])
    except Exception:  # pragma: no cover - best effort only
        pass

def build_id() -> str:
    """Opaque marker for *this* build, stable across processes.

    A version string is not enough to decide whether a running daemon came
    from the current binary: both a pre-fix and a post-fix build can call
    themselves 2.4.0. The GUI compares this marker before reusing a daemon.
    """
    target = sys.executable if getattr(sys, "frozen", False) else __file__
    try:
        st = os.stat(target)
    except OSError:
        return "unknown"
    return f"{int(st.st_mtime)}:{st.st_size}"


MULTICAST_GROUP = "224.0.0.168"      # [IDA pending: DiscoverManager] / [RT capture]
DEVICE_PORT = 8891                    # TCP+UDP device channel
WEB_PORT_DEFAULT = 8892
DESKTOP_API_PORT = 8898
ANNOUNCE_BURST = 11                   # [RT capture_discovery.txt]

# 设备通道探测/扫描的候选端口，顺序有意义（先打的先付延迟）：
#   8891  我们自己的默认端口（DEVICE_PORT），日常命中率最高；
#   18991 同机第二实例端口（8891 被官方客户端占用时的退路）；
#   8892  官方 Android Flix 2.0.7 的真实监听端口（实测 `GET /` 404
#        `Route not found`，`POST /ping_v2` 200 回它自己的 deviceModal）。
# 官方端口放最后：只有前面都不通时才多付一次探测延迟。
# 注意 WEB_PORT_DEFAULT 也是 8892（我们 web 发送页的约定端口），两者数值相同
# 但语义不同；不要为了「不冲突」改掉 web 端口默认值。
PROBE_PORTS = (DEVICE_PORT, 18991, 8892)

# Address space that can carry a LAN announce.  VPN/tunnel adapters that serve
# this space are not LAN links: Clash TUN hands out 198.18.0.1/30 (benchmark
# range), Tailscale/CGNAT uses 100.64/10, and APIPA/link-local never has peers.
_VIRTUAL_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    "198.18.0.0/15",   # RFC 2544 benchmarking / Clash TUN, Surge, sing-box
    "100.64.0.0/10",   # RFC 6598 CGNAT / Tailscale
    "169.254.0.0/16",  # APIPA
    "0.0.0.0/8",
    "127.0.0.0/8",
    "224.0.0.0/4",
    "240.0.0.0/4",
))

_local_ip_override = ""


def set_local_ip_override(ip: str) -> None:
    """Pin the advertised local IP (daemon ``--multicast-if`` / netcheck)."""
    global _local_ip_override
    _local_ip_override = ip.strip() if isinstance(ip, str) else ""


def is_port_text(text: str) -> bool:
    """True only for a non-empty ASCII run of digits.

    str.isdigit() also accepts superscripts and other Unicode numerics
    (``'²'.isdigit()`` is True) that ``int()`` then rejects, so it must never
    guard a port conversion.
    """
    return isinstance(text, str) and bool(text) and text.isascii() and text.isdigit()


def is_virtual_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return True
    return addr.is_loopback or addr.is_link_local or any(
        addr in net for net in _VIRTUAL_NETWORKS)



def _win_ipv4_rows() -> list[tuple[str, str, int]]:
    """[(address, netmask, ifIndex)] from iphlpapi (empty off-Windows)."""
    if sys.platform != "win32":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        class _Row(ctypes.Structure):
            _fields_ = [("dwAddr", wintypes.DWORD), ("dwIndex", wintypes.DWORD),
                        ("dwMask", wintypes.DWORD), ("dwBCastAddr", wintypes.DWORD),
                        ("dwReasmSize", wintypes.DWORD),
                        ("unused1", wintypes.USHORT), ("wType", wintypes.USHORT)]

        class _Table(ctypes.Structure):
            _fields_ = [("dwNumEntries", wintypes.DWORD), ("table", _Row * 1)]

        fn = ctypes.windll.iphlpapi.GetIpAddrTable
        size = wintypes.ULONG(0)
        if fn(None, ctypes.byref(size), False) not in (0, 122):  # INSUFFICIENT_BUFFER
            return []
        buf = ctypes.create_string_buffer(size.value)
        if fn(buf, ctypes.byref(size), False) != 0:
            return []
        # The row count is a runtime value; cast the payload as a flat _Row
        # pointer instead of a fixed-size array (multi-address hosts would
        # otherwise raise IndexError past the declared _Row * 1 field).
        count = ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD)).contents.value
        rows = ctypes.cast(ctypes.byref(buf, 4), ctypes.POINTER(_Row))
        return [(socket.inet_ntoa(struct.pack("<I", rows[i].dwAddr)),
                 socket.inet_ntoa(struct.pack("<I", rows[i].dwMask)),
                 int(rows[i].dwIndex))
                for i in range(count)]
    except Exception:  # noqa: BLE001 - best effort, fall back to the route trick
        return []


def _win_ipv4_table() -> list[tuple[str, str]]:
    """[(address, netmask)] from iphlpapi GetIpAddrTable (empty off-Windows)."""
    return [(ip, mask) for ip, mask, _idx in _win_ipv4_rows()]


# FriendlyName/Description fragments of adapters that never carry a peer.
# On the reporting host VMware's VMnet1 (192.168.73.1/24, no gateway) took over
# the multicast route every time Wi-Fi blinked: announces sent "through" it
# reach no phone, so this PC silently vanished from the phone's device list and
# pairing started from that list could never work. Hyper-V, Wi-Fi Direct,
# Bluetooth PAN, Wintun/Sangfor VPN VNICs and Clash-style tunnels fail the same
# way - and some, like the Sangfor VNIC on 10.10.200.68/24, even look like a
# normal private LAN.
_VIRTUAL_ADAPTER_MARKERS = (
    "virtual", "vmware", "vbox", "hyper-v", "vethernet", "default switch",
    "wi-fi direct", "loopback", "bluetooth", "wintun", "tunnel", "vpn",
    "tap-windows", "tap adapter", "npcap", "wsl", "docker", "tailscale",
    "zerotier", "wireguard", "spacedesk", "vnic", "sangfor", "anyconnect",
    "openvpn", "clash", "radmin",
)

# Linux/macOS device names: same idea, matched by the kernel interface name.
_UNIX_VIRTUAL_PREFIXES = (
    "docker", "veth", "virbr", "br-", "vmnet", "tun", "tap", "wg", "zt",
    "tailscale", "utun", "bridge", "awdl", "llw", "clash", "meta", "vboxnet",
)

_ADAPTER_CACHE: tuple[float, dict[int, str]] = (0.0, {})


def _adapter_is_virtual(name: str) -> bool:
    text = (name or "").strip().lower()
    if not text:
        return False
    return any(marker in text for marker in _VIRTUAL_ADAPTER_MARKERS)


def _win_adapter_names() -> dict[int, str]:
    """{ifIndex: "FriendlyName Description"} via GetAdaptersAddresses (60s cache).

    refresh_iface() polls the interface list every few seconds and the Win32
    call allocates a buffer each time, so the answer is cached briefly.
    """
    global _ADAPTER_CACHE
    now = time.monotonic()
    cached_at, cached = _ADAPTER_CACHE
    if cached and now - cached_at < 60:
        return cached
    names: dict[int, str] = {}
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class _Adapter(ctypes.Structure):
                pass

            # Layout up to FriendlyName (Windows SDK IP_ADAPTER_ADDRESSES); the
            # tail (physical address, mtu, ...) is never dereferenced.
            _Adapter._fields_ = [
                ("Length", wintypes.ULONG),
                ("IfIndex", wintypes.DWORD),
                ("Next", ctypes.POINTER(_Adapter)),
                ("AdapterName", ctypes.c_char_p),
                ("FirstUnicastAddress", ctypes.c_void_p),
                ("FirstAnycastAddress", ctypes.c_void_p),
                ("FirstMulticastAddress", ctypes.c_void_p),
                ("FirstDnsServerAddress", ctypes.c_void_p),
                ("DnsSuffix", ctypes.c_wchar_p),
                ("Description", ctypes.c_wchar_p),
                ("FriendlyName", ctypes.c_wchar_p),
            ]

            size = wintypes.ULONG(15000)
            for _ in range(3):
                buf = ctypes.create_string_buffer(size.value)
                rc = ctypes.windll.iphlpapi.GetAdaptersAddresses(
                    wintypes.ULONG(socket.AF_INET), 0, None, buf,
                    ctypes.byref(size))
                if rc == 111:  # ERROR_BUFFER_OVERFLOW: retry with size it asks
                    continue
                if rc != 0:
                    break
                node = ctypes.cast(buf, ctypes.POINTER(_Adapter))
                while node:
                    row = node.contents
                    names[int(row.IfIndex)] = " ".join(
                        part for part in (row.FriendlyName, row.Description)
                        if part)
                    node = row.Next
                break
        except Exception:  # noqa: BLE001 - best effort, names are a nicety
            names = {}
    _ADAPTER_CACHE = (now, names)
    return names


def _win_virtual_ifindexes() -> set[int]:
    return {idx for idx, name in _win_adapter_names().items()
            if _adapter_is_virtual(name)}


def _is_unix_virtual_name(name: str) -> bool:
    text = (name or "").strip().lower()
    return bool(text) and text.startswith(_UNIX_VIRTUAL_PREFIXES)


def _iface_name_for_ip(ip: str) -> str:
    """Interface name holding ``ip`` on Linux (best effort)."""
    if not sys.platform.startswith("linux"):
        return ""
    try:
        import fcntl
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    except OSError:
        return ""
    try:
        for _idx, name in socket.if_nameindex():
            req = struct.pack("256s", name.encode()[:15])
            try:
                addr = socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x8915, req)[20:24])
            except OSError:
                continue
            if addr == ip:
                return name
    finally:
        s.close()
    return ""


def virtual_interfaces() -> list[tuple[str, str]]:
    """[(address, adapter name)] for adapters that must not carry an announce.

    Exposed so `flix netcheck` can explain a surprising interface choice on a
    multi-NIC host instead of leaving the user staring at a VPN address.
    """
    rows = _win_ipv4_rows()
    if rows:
        names = _win_adapter_names()
        return [(ip, names.get(idx, "")) for ip, _mask, idx in rows
                if _adapter_is_virtual(names.get(idx, ""))]
    out: list[tuple[str, str]] = []
    for ip, _mask in _linux_ipv4_table():
        name = _iface_name_for_ip(ip)
        if _is_unix_virtual_name(name):
            out.append((ip, name))
    return out


def _default_route_rank() -> list[int]:
    """ifIndex of every real default route, best route first (metric ascending).

    ``_gateway_ifindexes`` can only answer *whether* an interface owns a default
    route, not *which one is better*: a docked laptop with both Ethernet and
    Wi-Fi has two of them, and picking the wrong one puts every multicast
    datagram on a link the peer is not on (issue #4). The route metric is the
    OS's own answer to that question, so it is the tie-break here.

    Point-to-point TUN routes usually carry nextHop 0 and are excluded (they are
    also filtered by _usable).
    """
    if sys.platform != "win32":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        class _Fwd(ctypes.Structure):
            _fields_ = [
                ("dwForwardDest", wintypes.DWORD),
                ("dwForwardMask", wintypes.DWORD),
                ("dwForwardPolicy", wintypes.DWORD),
                ("dwForwardNextHop", wintypes.DWORD),
                ("dwForwardIfIndex", wintypes.DWORD),
                ("dwForwardType", wintypes.DWORD),
                ("dwForwardProto", wintypes.DWORD),
                ("dwForwardAge", wintypes.DWORD),
                ("dwForwardNextHopAS", wintypes.DWORD),
                ("dwForwardMetric1", wintypes.DWORD),
                ("dwForwardMetric2", wintypes.DWORD),
                ("dwForwardMetric3", wintypes.DWORD),
                ("dwForwardMetric4", wintypes.DWORD),
                ("dwForwardMetric5", wintypes.DWORD),
            ]

        fn = ctypes.windll.iphlpapi.GetIpForwardTable
        size = wintypes.ULONG(0)
        if fn(None, ctypes.byref(size), False) not in (0, 122):
            return []
        buf = ctypes.create_string_buffer(size.value)
        if fn(buf, ctypes.byref(size), False) != 0:
            return []
        count = ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD)).contents.value
        rows = ctypes.cast(ctypes.byref(buf, 4), ctypes.POINTER(_Fwd))
        routes = sorted((int(rows[i].dwForwardMetric1),
                         int(rows[i].dwForwardIfIndex))
                        for i in range(count)
                        if rows[i].dwForwardDest == 0
                        and rows[i].dwForwardNextHop != 0)
    except Exception:  # noqa: BLE001
        return []
    return [idx for _metric, idx in routes]


def _gateway_ifindexes() -> set[int]:
    """Interfaces that own a real default route (nextHop != 0.0.0.0)."""
    return set(_default_route_rank())


def _routed_ip() -> str:
    """Source IP the OS would pick for outbound traffic (no packets are sent)."""
    for target in (("8.8.8.8", 53), (MULTICAST_GROUP, DEVICE_PORT)):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(target)
            return s.getsockname()[0]
        except OSError:
            continue
        finally:
            s.close()
    return ""


def local_ipv4s() -> list[str]:
    """Every non-loopback IPv4 address of this host (best effort).

    Used to keep our own machine out of device lists: an older install can
    announce itself under a different fingerprint, so matching on fingerprint
    alone is not enough.
    """
    raw: list[str] = [ip for ip, _mask in _win_ipv4_table()]
    if not raw:
        try:
            raw = [info[4][0] for info in
                   socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
        except OSError:
            raw = []
    routed = _routed_ip()
    if routed:
        raw.append(routed)
    seen: set[str] = set()
    out: list[str] = []
    for ip in raw:
        if ip and ip != "0.0.0.0" and not ip.startswith("127.") and ip not in seen:
            seen.add(ip)
            out.append(ip)
    return out


def _usable(ip: str, mask: str | None) -> bool:
    if not ip:
        return False
    # Reject VPN/TUN/CGNAT space outright: Clash TUN's 198.18.0.1/30 wins the
    # default route on this host yet has no LAN peers, so every multicast
    # datagram sent "through" it is dropped.
    if is_virtual_ip(ip):
        return False
    # /32 (and /31) host routes are VPN/virtual gateway adapters (e.g. vgate0);
    # they win the multicast route even though no peer shares that link.
    if mask in ("255.255.255.255", "255.255.255.254"):
        return False
    return True


def _linux_ipv4_table() -> list[tuple[str, str]]:
    """[(address, netmask)] from SIOCGIFADDR/SIOCGIFNETMASK (empty off-Linux)."""
    if not sys.platform.startswith("linux"):
        return []
    try:
        import fcntl
    except ImportError:
        return []
    out: list[tuple[str, str]] = []
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for _idx, name in socket.if_nameindex():
            req = struct.pack("256s", name.encode()[:15])
            try:
                addr = socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x8915, req)[20:24])
                mask = socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x891b, req)[20:24])
            except OSError:
                continue
            out.append((addr, mask))
    except OSError:
        return out
    finally:
        s.close()
    return out


def local_ipv4_table() -> list[tuple[str, str]]:
    """[(address, netmask)] for LAN-capable interfaces, best effort.

    Announce/join has to cover every interface a peer might share with us:
    a host on Wi-Fi plus a wired board on ICS only ever sees the board if the
    Ethernet link is included, and the default route alone would skip it.

    Virtual adapters (VMware/Hyper-V/VPN/Wi-Fi Direct) are dropped: nobody
    answers an announce on them, and joining there only costs a membership
    plus a datagram that never reaches a phone.
    """
    rows: list[tuple[str, str | None]] = list(_win_ipv4_table())
    if not rows:
        rows = list(_linux_ipv4_table())
    if not rows:
        routed = _routed_ip()
        if routed:
            rows = [(routed, None)]
    virtual_ips = {ip for ip, _name in virtual_interfaces()}
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for ip, mask in rows:
        if ip in virtual_ips:
            continue
        if _usable(ip, mask) and ip not in seen:
            seen.add(ip)
            out.append((ip, mask or ""))
    return out


def _pinned_iface_pref() -> str:
    """Operator pin from shared_preferences.json ("multicast_if").

    The desktop GUI starts its daemon without command-line flags, so a pref is
    the only way to keep a hand-picked interface across restarts.
    """
    try:
        from .config import PREFS_PATH
        data = json.loads(PREFS_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - missing/unreadable prefs are normal
        return ""
    value = data.get("multicast_if") if isinstance(data, dict) else None
    return value.strip() if isinstance(value, str) else ""


_last_iface = ""

# RFC1918 私有网段的「常见度」，只用作路由 metric 相同时的最后一道 tie-break。
# 顺序即偏好：192.168/16 > 10/8 > 172.16/12；不在 RFC1918 之内的地址排最后。
# 必须按网段判定：字符串前缀 "172." 会把 172.5.1.1、172.32.0.1 这类非私网地址
# 误当私网，tie-break 时反而把真正的 172.16/12 挤下去。
_RFC1918_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    "192.168.0.0/16",
    "10.0.0.0/8",
    "172.16.0.0/12",
))


def _rfc1918_rank(ip: str) -> int:
    try:
        addr = ipaddress.IPv4Address(ip)
    except ValueError:  # 非 IPv4 文本：既不是私网，也不能让排序崩掉
        return len(_RFC1918_NETWORKS)
    for pos, net in enumerate(_RFC1918_NETWORKS):
        if addr in net:
            return pos
    return len(_RFC1918_NETWORKS)


def _iface_rows() -> list[tuple[str, str | None, int | None]]:
    """[(address, netmask, ifIndex|None)] for every interface, enumeration order.

    Addresses come from one table (``_win_ipv4_table`` / ``_linux_ipv4_table``)
    while the ifIndex is aligned by address from ``_win_ipv4_rows``: two Win32
    probes can disagree when an adapter appears or disappears between them, and
    resolving by address keeps that disagreement down to "no ifIndex" instead of
    "selected a different address".
    """
    index_by_ip: dict[str, int] = {}
    for ip, _mask, idx in _win_ipv4_rows():
        index_by_ip.setdefault(ip, idx)
    rows: list[tuple[str, str | None, int | None]] = [
        (ip, mask, index_by_ip.get(ip)) for ip, mask in _win_ipv4_table()]
    if not rows:
        # Linux/macOS: without this branch non-Windows hosts never had a
        # candidate list at all, so hysteresis and default-route preference
        # were dead code there and every call fell back to a bare routed IP.
        rows = [(ip, mask, None) for ip, mask in _linux_ipv4_table()]
    return rows


def _score_iface_candidates(
    rows: list[tuple[str, str | None, int | None]],
    gateways: set[int],
    virtual_ips: set[str],
    routed: str,
    last: str,
    route_rank: list[int] | tuple[int, ...] = (),
) -> list[str]:
    """Rank candidate addresses by "who can actually reach the peer", best first.

    Pure function: it touches no system call and never writes ``_last_iface``,
    so the selection rules can be pinned offline. Priority, strongest first:

    1. ``last`` - the interface we already announce on, for as long as it is
       still routable. Re-picking on every poll is what let a Wi-Fi blink hand
       announce duty to VMware's VMnet1;
    2. ``routed`` - the source address the OS itself picks for outbound traffic.
       It comes *from* the default route table, so it outranks "this interface
       owns some default route";
    3. interfaces owning a default route, ordered by route metric (``route_rank``);
    4. everything else usable, in enumeration order.
    """
    usable: list[str] = []
    index_of: dict[str, int | None] = {}
    for ip, mask, idx in rows:
        if ip in index_of:  # 同一地址只认第一次出现，避免重复候选
            continue
        if not ip or ip in virtual_ips or not _usable(ip, mask):
            continue
        index_of[ip] = idx
        usable.append(ip)
    if not usable:
        return []
    ranked: list[str] = [last] if last in index_of else []
    if routed in index_of and routed not in ranked:
        ranked.append(routed)
    rank: dict[int, int] = {}
    for pos, idx in enumerate(route_rank):
        # 同一 ifIndex 可能持有多条默认路由（不同 nextHop/协议），
        # _default_route_rank 会把它重复列出；只认最好的（最靠前的）位置。
        rank.setdefault(idx, pos)
    gateway_ips = [ip for ip in usable
                   if ip not in ranked and index_of[ip] in gateways]
    gateway_ips.sort(key=lambda ip: (rank.get(index_of[ip], len(rank)),
                                     _rfc1918_rank(ip)))
    ranked.extend(gateway_ips)
    ranked.extend(ip for ip in usable if ip not in ranked)
    return ranked


def default_iface_ip() -> str:
    """LAN IPv4 to use for multicast join + send, best effort.

    ``set_local_ip_override`` / FLIX_MULTICAST_IF / the "multicast_if" pref
    win; otherwise the interface is whatever ``_score_iface_candidates`` ranks
    first. Keeping the choice sticky is deliberate: a momentary default-route
    change must not move our announces onto a link no peer shares.
    """
    global _last_iface
    if _local_ip_override:
        return _local_ip_override
    env = os.environ.get("FLIX_MULTICAST_IF", "").strip()
    if env:
        return env
    pinned = _pinned_iface_pref()
    if pinned:
        return pinned
    routed = _routed_ip()
    rows = _iface_rows()
    # routed is the only "preferred egress" signal the OS gives us; keep it in
    # the pool even when it is missing from the interface table (unreadable
    # table, address from another probe), or this would collapse to "".
    if routed and all(ip != routed for ip, _mask, _idx in rows):
        rows = [*rows, (routed, None, None)]
    virtual_ips = {ip for ip, _name in virtual_interfaces()}
    ranked = _score_iface_candidates(
        rows, _gateway_ifindexes(), virtual_ips, routed, _last_iface,
        route_rank=_default_route_rank())
    pick = ranked[0] if ranked else ""
    _last_iface = pick
    return pick


def local_ip() -> str:
    """Best-effort LAN IP (see default_iface_ip)."""
    return default_iface_ip()
