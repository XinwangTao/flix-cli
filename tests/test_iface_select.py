"""R4 选卡回归：多宿主上 ``default_iface_ip`` 必须选到对端所在的那条链路。

现状能力：排除 virtual 网卡（名称标记 + 虚拟网段 + /31//32 掩码）、优先有默认
路由的网卡、routed 兜底、粘滞（保持上一轮选择）。
真实缺口（本次修掉）：gateway 池是无序 set 且 ``_routed_ip()`` 排在其后，两条
默认路由并存时 OS 自己选的那条会被硬编码前缀序 192.168>10>172 盖过；默认路由
之间没有 metric 排序；非 Windows 上候选恒为空，粘滞与路由偏好全废。

所有系统探测（GetIpAddrTable / GetIpForwardTable / 出站源地址探测）都在下面
被 monkeypatch 掉：用例不跑 ipconfig、不碰网络，纯离线。
"""

import pytest

import flixcli
from flixcli import _score_iface_candidates, default_iface_ip, set_local_ip_override

ETHERNET = "以太网 Realtek PCIe GbE Family Controller"
WIFI = "WLAN Intel(R) Wi-Fi 6E AX211"


def _install_nics(monkeypatch, nics, *, routed="", gateways=(), rank=(), names=None):
    """装一张假网卡表：nics = [(ip, mask, ifIndex, adapterName)]。

    ``names`` 可以只覆盖前几块网卡的显示名；``gateways`` 是「有默认路由」的
    ifIndex 集合，``rank`` 是它们按 metric 升序的顺序。
    """
    monkeypatch.setattr(flixcli, "_win_ipv4_rows",
                        lambda: [(ip, mask, idx) for ip, mask, idx, _n in nics])
    monkeypatch.setattr(flixcli, "_win_ipv4_table",
                        lambda: [(ip, mask) for ip, mask, _idx, _n in nics])
    monkeypatch.setattr(flixcli, "_linux_ipv4_table", lambda: [])
    monkeypatch.setattr(
        flixcli, "_win_adapter_names",
        lambda: {idx: (names or {}).get(ip, name)
                 for ip, _mask, idx, name in nics})
    monkeypatch.setattr(flixcli, "_ADAPTER_CACHE", (0.0, {}))
    monkeypatch.setattr(flixcli, "_routed_ip", lambda: routed)
    monkeypatch.setattr(flixcli, "_gateway_ifindexes", lambda: set(gateways))
    monkeypatch.setattr(flixcli, "_default_route_rank", lambda: list(rank))


@pytest.fixture(autouse=True)
def _isolated_globals(monkeypatch):
    """每个用例都从「没有粘滞、没有覆盖、读不到真实 prefs」开始。"""
    monkeypatch.setattr(flixcli, "_last_iface", "")
    monkeypatch.setattr(flixcli, "_local_ip_override", "")
    monkeypatch.setattr(flixcli, "_pinned_iface_pref", lambda: "")
    monkeypatch.delenv("FLIX_MULTICAST_IF", raising=False)
    monkeypatch.setattr(flixcli, "_routed_ip", lambda: "")
    monkeypatch.setattr(flixcli, "_gateway_ifindexes", lambda: set())
    monkeypatch.setattr(flixcli, "_default_route_rank", lambda: [])
    monkeypatch.setattr(flixcli, "_win_ipv4_rows", lambda: [])
    monkeypatch.setattr(flixcli, "_win_ipv4_table", lambda: [])
    monkeypatch.setattr(flixcli, "_linux_ipv4_table", lambda: [])
    monkeypatch.setattr(flixcli, "_win_adapter_names", lambda: {})
    monkeypatch.setattr(flixcli, "_ADAPTER_CACHE", (0.0, {}))
    yield
    set_local_ip_override("")


# --- 默认路由优先级 -------------------------------------------------------

def test_picks_the_interface_that_owns_the_default_route(monkeypatch):
    _install_nics(monkeypatch, [
        ("192.168.73.1", "255.255.255.0", 15, "VMware Network Adapter VMnet1"),
        ("10.37.73.198", "255.255.255.0", 4, ETHERNET),
    ], gateways={4}, rank=[4], routed="10.37.73.198")
    assert default_iface_ip() == "10.37.73.198"


def test_default_route_beats_enumeration_order(monkeypatch):
    # 枚举在前的那块网卡没有网关：不能因为它先出现就选它。
    _install_nics(monkeypatch, [
        ("192.168.50.10", "255.255.255.0", 3, "以太网 3"),
        ("10.20.0.5", "255.255.0.0", 7, "以太网 7"),
    ], gateways={7}, rank=[7], routed="10.20.0.5")
    assert default_iface_ip() == "10.20.0.5"


def test_routed_source_outranks_other_gateway_interfaces(monkeypatch):
    # 两条默认路由都在，192.168 还会被硬编码前缀序偏爱；OS 自己的出站源地址
    # 才是答案（issue #4 的核心：选到对端不在的网段）。
    _install_nics(monkeypatch, [
        ("192.168.56.1", "255.255.255.0", 9, "以太网 9"),
        ("10.37.73.198", "255.255.255.0", 4, ETHERNET),
    ], gateways={4, 9}, rank=[4, 9], routed="10.37.73.198")
    assert default_iface_ip() == "10.37.73.198"


def test_route_metric_orders_default_route_interfaces(monkeypatch):
    # 拿不到 routed 时，靠 metric：10.37 的 metric 更小，优先于 192.168。
    _install_nics(monkeypatch, [
        ("192.168.56.1", "255.255.255.0", 9, "以太网 9"),
        ("10.37.73.198", "255.255.255.0", 4, ETHERNET),
    ], gateways={4, 9}, rank=[4, 9], routed="")
    assert default_iface_ip() == "10.37.73.198"


# --- 虚拟网卡 / 虚拟网段 -------------------------------------------------

@pytest.mark.parametrize("name", [
    "vEthernet (Default Switch)",
    "WSL",
    "VMware Network Adapter VMnet1",
    "Hyper-V Virtual Ethernet Adapter",
    "Wintun Userspace Tunnel",
    "OpenVPN TAP-Windows6",
    "Tailscale Tunnel",
    "Loopback Pseudo-Interface 1",
])
def test_virtual_adapters_are_never_selected(monkeypatch, name):
    # 虚拟网卡即使抢到默认路由（gateways 里也有它）也必须被排除。
    _install_nics(monkeypatch, [
        ("192.168.73.1", "255.255.255.0", 15, name),
        ("10.37.73.198", "255.255.255.0", 4, ETHERNET),
    ], gateways={15, 4}, rank=[15, 4], routed="192.168.73.1")
    assert default_iface_ip() == "10.37.73.198"


@pytest.mark.parametrize("ip", ["198.18.0.1", "100.64.1.1", "169.254.3.4",
                                "127.0.0.1"])
def test_virtual_address_ranges_are_never_selected(monkeypatch, ip):
    _install_nics(monkeypatch, [
        (ip, "255.255.255.0", 8, "以太网 8"),
        ("10.37.73.198", "255.255.255.0", 4, ETHERNET),
    ], gateways={8, 4}, rank=[8, 4], routed=ip)
    assert default_iface_ip() == "10.37.73.198"


@pytest.mark.parametrize("mask", ["255.255.255.255", "255.255.255.254"])
def test_host_route_masks_are_never_selected(monkeypatch, mask):
    # /32、/31 是 VPN/虚拟网关网卡的典型掩码，没有同链路对端。
    _install_nics(monkeypatch, [
        ("10.10.200.41", mask, 9, "以太网 9"),
        ("10.37.73.198", "255.255.255.0", 4, ETHERNET),
    ], gateways={9, 4}, rank=[9, 4], routed="10.10.200.41")
    assert default_iface_ip() == "10.37.73.198"


def test_virtual_interfaces_reports_names_for_netcheck(monkeypatch):
    _install_nics(monkeypatch, [
        ("192.168.73.1", "255.255.255.0", 15,
         "VMware Network Adapter VMnet1"),
        ("10.37.73.198", "255.255.255.0", 4, ETHERNET),
    ])
    assert flixcli.virtual_interfaces() == [
        ("192.168.73.1", "VMware Network Adapter VMnet1")]


# --- 粘滞 ---------------------------------------------------------------

def test_hysteresis_keeps_previous_choice_across_route_flap(monkeypatch):
    _install_nics(monkeypatch, [
        ("192.168.237.7", "255.255.254.0", 4, WIFI),
        ("10.37.73.198", "255.255.255.0", 12, "以太网 12"),
    ], gateways={4}, rank=[4], routed="192.168.237.7")
    assert default_iface_ip() == "192.168.237.7"
    # 路由抖动到另一条链路：只要原网卡还可路由，就必须保持。
    monkeypatch.setattr(flixcli, "_routed_ip", lambda: "10.37.73.198")
    monkeypatch.setattr(flixcli, "_gateway_ifindexes", lambda: {12})
    monkeypatch.setattr(flixcli, "_default_route_rank", lambda: [12])
    assert default_iface_ip() == "192.168.237.7"


def test_hysteresis_releases_when_the_interface_disappears(monkeypatch):
    _install_nics(monkeypatch, [
        ("10.37.73.198", "255.255.255.0", 4, ETHERNET),
    ], gateways={4}, rank=[4], routed="10.37.73.198")
    monkeypatch.setattr(flixcli, "_last_iface", "10.99.99.99")
    assert default_iface_ip() == "10.37.73.198"


# --- 兜底 ---------------------------------------------------------------

def test_falls_back_to_routed_when_no_interface_owns_a_default_route(monkeypatch):
    _install_nics(monkeypatch, [
        ("10.20.0.5", "255.255.0.0", 7, "以太网 7"),
    ], gateways=set(), routed="10.20.0.5")
    assert default_iface_ip() == "10.20.0.5"


def test_falls_back_to_first_usable_interface(monkeypatch):
    _install_nics(monkeypatch, [
        ("172.20.5.9", "255.255.0.0", 5, "以太网 5"),
    ], gateways=set(), routed="")
    assert default_iface_ip() == "172.20.5.9"


def test_returns_empty_string_when_no_interface_is_usable(monkeypatch):
    _install_nics(monkeypatch, [
        ("198.18.0.1", "255.255.255.252", 8, "Clash TUN"),
    ], routed="198.18.0.1")
    assert default_iface_ip() == ""


def test_linux_table_is_used_when_the_windows_table_is_empty(monkeypatch):
    # 非 Windows 上 _win_ipv4_table 恒为空：不能因此退化成「只剩 routed」。
    monkeypatch.setattr(flixcli, "_linux_ipv4_table", lambda: [
        ("10.37.73.198", "255.255.255.0"),
        ("192.168.1.9", "255.255.255.0"),
    ])
    monkeypatch.setattr(flixcli, "_routed_ip", lambda: "192.168.1.9")
    assert default_iface_ip() == "192.168.1.9"


# --- 显式覆盖（优先级最高） ---------------------------------------------

def test_override_beats_every_other_signal(monkeypatch):
    _install_nics(monkeypatch, [
        ("10.37.73.198", "255.255.255.0", 4, ETHERNET),
    ], gateways={4}, rank=[4], routed="10.37.73.198")
    monkeypatch.setattr(flixcli, "_pinned_iface_pref", lambda: "10.6.6.6")
    monkeypatch.setenv("FLIX_MULTICAST_IF", "10.5.5.5")
    set_local_ip_override("10.99.0.1")
    assert default_iface_ip() == "10.99.0.1"


def test_environment_override_beats_the_route_table(monkeypatch):
    _install_nics(monkeypatch, [
        ("10.37.73.198", "255.255.255.0", 4, ETHERNET),
    ], gateways={4}, rank=[4], routed="10.37.73.198")
    monkeypatch.setenv("FLIX_MULTICAST_IF", "10.5.5.5")
    assert default_iface_ip() == "10.5.5.5"


def test_preference_file_is_used_when_no_override(monkeypatch):
    _install_nics(monkeypatch, [
        ("10.37.73.198", "255.255.255.0", 4, ETHERNET),
    ], gateways={4}, rank=[4], routed="10.37.73.198")
    monkeypatch.setattr(flixcli, "_pinned_iface_pref", lambda: "10.6.6.6")
    assert default_iface_ip() == "10.6.6.6"


# --- 纯函数契约 ---------------------------------------------------------

def test_score_returns_every_usable_address_in_priority_order():
    rows = [
        ("10.0.0.5", "255.0.0.0", 6),
        ("192.168.1.9", "255.255.255.0", 3),
        ("198.18.0.1", "255.255.255.0", 8),
    ]
    assert _score_iface_candidates(
        rows, {3, 6}, {"198.18.0.1"}, "10.0.0.5", "",
        route_rank=[6, 3]) == ["10.0.0.5", "192.168.1.9"]


def test_score_tie_breaks_on_private_range_order_when_metrics_match():
    rows = [("10.1.1.1", "255.0.0.0", 5),
            ("192.168.1.1", "255.255.255.0", 6)]
    assert _score_iface_candidates(
        rows, {5, 6}, set(), "", "", route_rank=[5, 6]) == [
            "10.1.1.1", "192.168.1.1"]


def test_score_is_pure_and_does_not_touch_sticky_state(monkeypatch):
    monkeypatch.setattr(flixcli, "_last_iface", "10.0.0.5")
    _score_iface_candidates([("10.0.0.5", "255.0.0.0", 6)],
                            {6}, set(), "", "10.0.0.5", route_rank=[6])
    assert flixcli._last_iface == "10.0.0.5"


def test_selection_is_stable_across_repeated_polls(monkeypatch):
    _install_nics(monkeypatch, [
        ("10.0.0.5", "255.0.0.0", 6, "以太网 6"),
        ("192.168.1.9", "255.255.255.0", 3, "以太网 3"),
    ], gateways={6}, rank=[6], routed="10.0.0.5")
    picks = {default_iface_ip() for _ in range(5)}
    assert picks == {"10.0.0.5"}
