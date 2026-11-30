"""Device list dedupe: one product per address, but not one row per IP.

Duplicate installs of the same product (same alias) collapse to the freshest
row. Two products on the same phone — the official app on 8891 and RelayDesk on
18991 — have different aliases and must both remain selectable; hiding one made
the other unreachable from the desktop picker.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from flixcli.config import Store


class VisibleDeviceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "db.sqlite")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _seed(self, fingerprint, alias, ip, port, seen_at):
        self.store.upsert_device(fingerprint, alias=alias, ip=ip, port=port)
        self.store.con.execute(
            "UPDATE persistence_devices SET insert_or_update_time=? WHERE fingerprint=?",
            (seen_at, fingerprint))
        self.store.con.commit()

    def test_same_alias_on_different_ports_stays_separate(self):
        """同一台机器、同一个别名、不同端口 = 两个产品，必须都能选。

        这里原本断言「合成一条只留最新的」。实测（2026-11-26）证明那条规则会
        把 RelayDesk 藏起来：`.200` 上官方 Flix 占 8891、RelayDesk 退 18991，
        两者默认别名都是机器名，于是列表里只剩一条 —— 用户点它发消息，实际
        发给了 Flix，RelayDesk 永远收不到，表现就是「RelayDesk 之间无法通信」。

        现在端口计入去重 key；界面上靠别名后缀（`DESKTOP · 18991`）区分。
        """
        self._seed("old-fp", "DESKTOP", "192.168.1.20", 8891, 1_000)
        self._seed("new-fp", "DESKTOP", "192.168.1.20", 18991, 2_000)
        rows = self.store.visible_devices(own="me", local_ips=["192.168.1.99"])
        self.assertEqual(sorted(r["fingerprint"] for r in rows),
                         ["new-fp", "old-fp"])
        self.assertEqual(sorted(r["alias"] for r in rows),
                         ["DESKTOP · 18991", "DESKTOP · 8891"])

    def test_same_alias_and_port_keeps_the_freshest(self):
        """同一地址同一端口的重复发现记录仍然只留最新那条。"""
        self._seed("old-fp", "DESKTOP", "192.168.1.20", 8891, 1_000)
        self._seed("new-fp", "DESKTOP", "192.168.1.20", 8891, 2_000)
        rows = self.store.visible_devices(own="me", local_ips=["192.168.1.99"])
        self.assertEqual([r["fingerprint"] for r in rows], ["new-fp"])

    def test_paired_row_wins_over_unpaired_at_same_address(self):
        """同一地址同一端口有两条身份时，已配对的那条优先（另一条是旧身份）。"""
        self._seed("stale-fp", "PKJ110", "192.168.1.7", 8891, 2_000)
        self._seed("live-fp", "PKJ110", "192.168.1.7", 8891, 1_000)
        self.store.add_pair("live-fp", "0000")
        rows = self.store.visible_devices(own="me", local_ips=["192.168.1.99"])
        self.assertEqual([r["fingerprint"] for r in rows], ["live-fp"],
                         "旧身份更新更近，但没配对，不该盖掉真设备")

    def test_placeholder_address_rows_are_hidden(self):
        """fingerprint 形如 `ip:...` 的占位行不是设备，不能出现在列表里。"""
        self._seed("ip:192.168.1.20:8891", "DESKTOP", "192.168.1.20", 8891,
                   3_000)
        self._seed("real-fp", "DESKTOP", "192.168.1.20", 18991, 1_000)
        rows = self.store.visible_devices(own="me", local_ips=["192.168.1.99"])
        self.assertEqual([r["fingerprint"] for r in rows], ["real-fp"])

    def test_two_apps_on_one_phone_stay_separate(self):
        self._seed("official-fp", "OPPO PKJ110", "192.168.1.7", 8891, 1_000)
        self._seed("relaydesk-fp", "PKJ110", "192.168.1.7", 18991, 2_000)
        rows = self.store.visible_devices(own="me", local_ips=["192.168.1.99"])
        self.assertEqual(sorted(r["fingerprint"] for r in rows),
                         ["official-fp", "relaydesk-fp"])

    def test_own_fingerprint_and_own_addresses_are_hidden(self):
        self._seed("me", "SELF", "192.168.1.99", 8891, 3_000)
        self._seed("me-old", "SELF", "192.168.1.99", 8891, 1_000)
        self._seed("peer", "PEER", "192.168.1.5", 8891, 2_000)
        rows = self.store.visible_devices(own="me", local_ips=["192.168.1.99"])
        self.assertEqual([r["fingerprint"] for r in rows], ["peer"])

    def test_distinct_addresses_stay_separate(self):
        self._seed("a", "TABLET", "192.168.1.5", 8891, 1_000)
        self._seed("b", "PHONE", "192.168.1.6", 8891, 1_000)
        rows = self.store.visible_devices(own="me", local_ips=[])
        self.assertEqual(sorted(r["fingerprint"] for r in rows), ["a", "b"])

    def test_rows_without_ip_are_still_listed(self):
        self.store.upsert_device("a", alias="A")
        self.store.upsert_device("b", alias="B")
        rows = self.store.visible_devices(own="me", local_ips=[])
        self.assertEqual(sorted(r["fingerprint"] for r in rows), ["a", "b"])

    def test_loopback_native_client_is_ours(self):
        # The official app installed on this same machine probes as 127.0.0.1.
        self._seed("native", "TheWang", "127.0.0.1", 8891, 5_000)
        self._seed("peer", "PEER", "192.168.1.5", 8891, 1_000)
        rows = self.store.visible_devices(own="me", local_ips=["192.168.1.99"])
        self.assertEqual([r["fingerprint"] for r in rows], ["peer"])

    def test_raw_devices_keeps_every_fingerprint_for_routing(self):
        self._seed("old-fp", "DESKTOP", "192.168.1.20", 8891, 1_000)
        self._seed("new-fp", "DESKTOP", "192.168.1.20", 18991, 2_000)
        self.assertEqual(len(self.store.devices()), 2)


if __name__ == "__main__":
    unittest.main()
