"""Target resolution: an `ip:port` must pick the device on THAT port.

Field case: `flix shell 192.168.237.200:18991` answered "not-paired" although
the device is paired on :18991 — discovery had left a placeholder row for the
official client's :8891 next to it, and matching on the bare address returned
the placeholder first.

Field case 2 (address drift): the device is paired but its stored address is
stale (`192.168.137.1` while it now answers on `127.0.0.1`), so commands were
refused with "not-paired" and asked the user to pair again. An address is a
*location*; the fingerprint is the identity. Resolution now asks the peer at
that address for its fingerprint over /ping_v2 before declaring it unpaired.
"""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from flixcli.config import Store
from flixcli.routing import resolve_target, resolve_target_async

IP = "192.168.237.200"
PAIRED_FP = "d8c6383e-65a9-48d8-82b2-82afc57b0fde"
OFFICIAL_FP = "bfd8a976-42cb-4a9e-92ee-15cbe07331a9"


class ResolveTargetTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "db.sqlite")
        # Order matters: placeholders sort first (alias = the address itself).
        self.store.upsert_device(f"ip:{IP}:8891", alias=IP, ip=IP, port=8891)
        self.store.upsert_device(f"ip:{IP}:18991", alias="DESKTOP-K087HI9",
                                 ip=IP, port=18991)
        self.store.upsert_device(OFFICIAL_FP, alias="DESKTOP-K087HI9", ip=IP,
                                 port=8891)
        self.store.upsert_device(PAIRED_FP, alias="DESKTOP-K087HI9", ip=IP,
                                 port=18991)
        self.store.add_pair(PAIRED_FP, "1234")
        self.store.add_pair(OFFICIAL_FP, "1234")

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def test_explicit_port_picks_the_record_on_that_port(self):
        ip, port, fp = resolve_target(self.store, f"{IP}:18991")
        self.assertEqual((ip, port, fp), (IP, 18991, PAIRED_FP))
        self.assertTrue(self.store.is_paired(fp))

    def test_explicit_port_of_the_official_client_still_resolves(self):
        ip, port, fp = resolve_target(self.store, f"{IP}:8891")
        self.assertEqual((ip, port), (IP, 8891))
        self.assertEqual(fp, OFFICIAL_FP)

    def test_bare_ip_prefers_a_paired_device_over_a_placeholder(self):
        ip, port, fp = resolve_target(self.store, IP)
        self.assertEqual(ip, IP)
        self.assertTrue(self.store.is_paired(fp), fp)
        self.assertIn(port, (8891, 18991))

    def test_unknown_address_is_passed_through_unchanged(self):
        ip, port, fp = resolve_target(self.store, "10.0.0.5:19999")
        self.assertEqual((ip, port, fp), ("10.0.0.5", 19999, "10.0.0.5:19999"))

    def test_fingerprint_and_prefix_win_over_the_address_table(self):
        ip, port, fp = resolve_target(self.store, "d8c6383e")
        self.assertEqual((ip, fp), (IP, PAIRED_FP))
        self.assertEqual(port, 18991)


class PlaceholderOnTheRequestedPortTests(unittest.TestCase):
    """真实现场：同一 IP 上，配对的设备在 :8891，而 :18991 只有发现留下的占位行。

    这时敲 `flix shell <ip>:18991` 会匹配到占位行并报「not-paired」——
    明明这台机器就在同一个 IP 上配对过。resolve_target 必须退回按 IP 找
    已配对的记录（端口保留请求值，连接层会再试另一个候选端口）。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "db.sqlite")
        self.store.upsert_device(
            f"ip:{IP}:18991", alias="DESKTOP-K087HI9", ip=IP, port=18991)
        self.store.upsert_device(PAIRED_FP, alias="DESKTOP-K087HI9", ip=IP,
                                 port=8891)
        self.store.add_pair(PAIRED_FP, "1234")

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def test_requested_port_with_only_a_placeholder_falls_back_to_paired(self):
        ip, port, fp = resolve_target(self.store, f"{IP}:18991")
        self.assertEqual(ip, IP)
        self.assertEqual(fp, PAIRED_FP)
        self.assertTrue(self.store.is_paired(fp))
        # 端口保留请求值，交给 cmd_shell 的候选端口回退去试
        self.assertEqual(port, 18991)

    def test_bare_ip_still_finds_the_paired_device(self):
        ip, port, fp = resolve_target(self.store, IP)
        self.assertEqual((ip, fp), (IP, PAIRED_FP))
        self.assertEqual(port, 8891)


class SiblingDevicePortTests(unittest.TestCase):
    """GUI 启动 serve 时优先 8891，被占用才退回 18991，所以端口随机器而变。"""

    def test_sibling_is_the_other_known_port(self):
        from flixcli import DEVICE_PORT
        from flixcli.cli import _sibling_device_port
        self.assertEqual(_sibling_device_port(DEVICE_PORT), 18991)
        self.assertEqual(_sibling_device_port(18991), DEVICE_PORT)

    def test_unknown_port_has_no_sibling(self):
        from flixcli.cli import _sibling_device_port
        self.assertIsNone(_sibling_device_port(19999))


class DriftedAddressResolutionTests(unittest.TestCase):
    """地址漂移：存的是 192.168.137.1，设备其实已经在 127.0.0.1:18991 应答。"""

    OLD_IP = "192.168.137.1"
    NEW_IP = "127.0.0.1"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "db.sqlite")
        self.store.upsert_device(PAIRED_FP, alias="DESKTOP-K087HI9",
                                 ip=self.OLD_IP, port=18991)
        self.store.add_pair(PAIRED_FP, "1234")
        self.ident = {"fingerprint": "self", "alias": "test",
                      "deviceModel": "Windows"}

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def _resolve(self, to: str, ping):
        return asyncio.run(resolve_target_async(
            self.store, self.ident, to, ping=ping, device_port=18991))

    def _record(self, fingerprint: str) -> dict:
        return next(row for row in self.store.devices()
                    if row["fingerprint"] == fingerprint)

    def test_drifted_address_resolves_when_ping_reports_a_paired_fingerprint(self):
        calls = []

        async def fake_ping(ip, ident, **kwargs):
            calls.append((ip, kwargs.get("port")))
            return {"fingerprint": PAIRED_FP, "port": kwargs.get("port")}

        ip, port, fp, status = self._resolve(f"{self.NEW_IP}:18991", fake_ping)
        self.assertEqual(status, "address-drift")
        self.assertEqual((ip, port, fp), (self.NEW_IP, 18991, PAIRED_FP))
        self.assertEqual(self._record(PAIRED_FP)["ip"], self.NEW_IP)
        self.assertTrue(calls, "resolution must prove the fingerprint first")

    def test_peer_that_moved_port_is_found_through_the_other_device_port(self):
        async def fake_ping(ip, ident, **kwargs):
            port = kwargs.get("port")
            if port == 18991:
                raise OSError("nothing on 18991")
            return {"fingerprint": PAIRED_FP, "port": port}

        ip, port, fp, status = self._resolve(f"{self.NEW_IP}:18991", fake_ping)
        self.assertEqual(status, "address-drift")
        self.assertEqual((ip, port, fp), (self.NEW_IP, 8891, PAIRED_FP))
        self.assertEqual(self._record(PAIRED_FP)["port"], 8891)

    def test_unpaired_peer_keeps_the_not_paired_answer(self):
        async def fake_ping(ip, ident, **kwargs):
            return {"fingerprint": OFFICIAL_FP, "port": kwargs.get("port")}

        ip, port, fp, status = self._resolve(f"{self.NEW_IP}:18991", fake_ping)
        self.assertEqual(status, "not-paired")
        self.assertEqual((ip, port, fp), (self.NEW_IP, 18991, OFFICIAL_FP))
        self.assertEqual(self._record(PAIRED_FP)["ip"], self.OLD_IP)

    def test_unreachable_peer_is_not_reported_as_unpaired(self):
        async def fake_ping(ip, ident, **kwargs):
            raise OSError("connection refused")

        ip, _port, _fp, status = self._resolve(f"{self.NEW_IP}:18991", fake_ping)
        self.assertEqual(status, "unreachable")
        self.assertEqual(ip, self.NEW_IP)
        self.assertEqual(self._record(PAIRED_FP)["ip"], self.OLD_IP)

    def test_already_paired_row_never_probes_the_network(self):
        async def fake_ping(ip, ident, **kwargs):
            raise AssertionError("a paired row must not be re-probed")

        ip, port, fp, status = self._resolve(f"{self.OLD_IP}:18991", fake_ping)
        self.assertEqual(status, "paired")
        self.assertEqual((ip, port, fp), (self.OLD_IP, 18991, PAIRED_FP))


if __name__ == "__main__":
    unittest.main()
