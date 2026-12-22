"""网卡候选排序的两处边缘回归（T12）。

钉住两个此前没有被用例覆盖的边缘缺陷：

1. ``route_rank`` 里同一 ifIndex 多次出现时（一块网卡持有多条默认路由，
   不同 nextHop/协议各算一条），``{idx: pos}`` 字典推导会被靠后的劣质位置
   覆盖，最好的默认路由反而被降权；
2. RFC1918 判定用 ``("192.168.", "10.", "172.")`` 字符串前缀，``172.5.1.1``、
   ``172.32.0.1`` 这类非 RFC1918 地址被当成私网，与真正的 ``172.16.0.0/12``
   同权，tie-break 时能把真私网挤下去。

只测纯函数 ``_score_iface_candidates`` / ``_rfc1918_rank``：用例不枚举真实
网卡、不跑 ipconfig/GetIpAddrTable、不碰网络。
"""

import pytest

import flixcli
from flixcli import _score_iface_candidates

# 测试注释里的网段顺序：_rfc1918_rank 返回 0/1/2 表示 192.168 > 10/8 > 172.16/12，
# 返回 3 表示「不是 RFC1918」。
NOT_RFC1918 = 3


def test_route_rank_keeps_the_best_position_when_an_ifindex_repeats():
    # ifIndex 4 在 rank 里出现两次（先好后差）：必须认第一次的位置，
    # 否则它会被 9 号网卡盖掉，选到没有对端的 192.168 链路。
    rows = [("10.20.0.5", "255.255.0.0", 4),
            ("192.168.50.10", "255.255.255.0", 9)]
    assert _score_iface_candidates(
        rows, {4, 9}, set(), "", "", route_rank=[4, 9, 4]) == [
            "10.20.0.5", "192.168.50.10"]


def test_route_rank_duplicate_never_outranks_its_own_first_position():
    # 同一个 ifIndex 重复到第三位时，位置仍是 0，不能退化成 2。
    rows = [("10.20.0.5", "255.255.0.0", 4),
            ("192.168.50.10", "255.255.255.0", 9)]
    assert _score_iface_candidates(
        rows, {4, 9}, set(), "", "", route_rank=[4, 4, 9]) == [
            "10.20.0.5", "192.168.50.10"]


@pytest.mark.parametrize("ip,expected", [
    ("192.168.1.10", 0),
    ("192.168.255.254", 0),
    ("10.37.73.198", 1),
    ("10.0.0.1", 1),
    ("172.16.0.1", 2),
    ("172.16.255.254", 2),
    ("172.31.255.254", 2),
    # 172.16.0.0/12 之外：不是 RFC1918，必须排在所有私网之后。
    ("172.5.1.1", NOT_RFC1918),
    ("172.15.255.1", NOT_RFC1918),
    ("172.32.0.1", NOT_RFC1918),
    ("172.0.0.1", NOT_RFC1918),
    ("8.8.8.8", NOT_RFC1918),
])
def test_rfc1918_rank_only_counts_real_private_blocks(ip, expected):
    assert flixcli._rfc1918_rank(ip) == expected


@pytest.mark.parametrize("ip", ["", "not-an-ip", "10.1", "010.1.1.1",
                                "172.16.0.1/24", "::1"])
def test_rfc1918_rank_treats_unparsable_addresses_as_non_private(ip):
    assert flixcli._rfc1918_rank(ip) == NOT_RFC1918


def test_tie_break_prefers_real_private_172_16_over_172_5():
    # metric 打平（route_rank 为空）时只能靠 RFC1918 序：172.16.9.9 是真私网，
    # 172.5.1.1 不是，枚举顺序不能决定结果。
    rows = [("172.5.1.1", "255.255.0.0", 5),
            ("172.16.9.9", "255.255.0.0", 6)]
    assert _score_iface_candidates(
        rows, {5, 6}, set(), "", "", route_rank=[]) == [
            "172.16.9.9", "172.5.1.1"]


def test_tie_break_keeps_192_168_before_10_and_both_before_172_5():
    rows = [("172.5.1.1", "255.255.0.0", 7),
            ("10.1.1.1", "255.255.0.0", 5),
            ("192.168.1.1", "255.255.255.0", 6)]
    assert _score_iface_candidates(
        rows, {5, 6, 7}, set(), "", "", route_rank=[]) == [
            "192.168.1.1", "10.1.1.1", "172.5.1.1"]
