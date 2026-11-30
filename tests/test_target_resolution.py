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
from unittest import mock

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


class FallbackDiscoveryTests(unittest.TestCase):
    """缓存地址彻底失效时的候选回退链（默认网关 / 本机 /24）。

    发现层与鉴权层解耦：回退只负责「找到地址」，**找到地址不等于信任** —— 该
    peer 有共享密钥时，命中后仍必须过 HMAC challenge 才写回路由缓存。
    """

    UNKNOWN_IP = "192.168.50.77"
    DEAD_IP = "192.168.137.1"
    GATEWAY_IP = "192.168.137.254"
    SUBNET_IP = "10.0.0.9"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "db.sqlite")
        self.store.upsert_device(PAIRED_FP, alias="DESKTOP-K087HI9",
                                 ip=self.DEAD_IP, port=18991)
        self.store.add_pair(PAIRED_FP, "1234")
        self.ident = {"fingerprint": "self", "alias": "test",
                      "deviceModel": "Windows"}

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def _record(self, fingerprint: str = PAIRED_FP) -> dict:
        return next(row for row in self.store.devices()
                    if row["fingerprint"] == fingerprint)

    def _resolve(self, to: str, ping, *, gateway: str = "",
                 subnet: list[str] | None = None,
                 challenge=None):
        from flixcli import routing

        async def run():
            with mock.patch.object(routing, "_default_gateway",
                                   return_value=gateway), \
                    mock.patch.object(routing, "_subnet_candidates",
                                      return_value=list(subnet or [])), \
                    mock.patch("flixcli.channel.verify_peer_signature",
                               challenge or _no_challenge):
                return await resolve_target_async(self.store, self.ident, to,
                                                  ping=ping, device_port=18991)

        return asyncio.run(run())

    def _dead_then(self, live_ip: str):
        async def ping(ip, ident, **kwargs):
            if ip == live_ip:
                return {"fingerprint": PAIRED_FP, "port": kwargs.get("port")}
            raise OSError("connection refused")
        return ping

    def test_gateway_candidate_is_probed_when_the_cached_address_dies(self):
        """热点模式下手机常常就是默认网关：它必须进候选链。"""
        calls: list = []

        async def ping(ip, ident, **kwargs):
            calls.append((ip, kwargs.get("port")))
            if ip == self.GATEWAY_IP:
                return {"fingerprint": PAIRED_FP, "port": kwargs.get("port")}
            raise OSError("connection refused")

        ip, port, fp, status = self._resolve(f"{self.UNKNOWN_IP}:18991", ping,
                                             gateway=self.GATEWAY_IP)
        self.assertEqual(status, "address-drift")
        self.assertEqual((ip, fp), (self.GATEWAY_IP, PAIRED_FP))
        self.assertEqual(self._record()["ip"], self.GATEWAY_IP)
        self.assertIn((self.GATEWAY_IP, 18991), calls)

    def test_subnet_candidates_are_probed_after_the_gateway(self):
        ip, _port, fp, status = self._resolve(
            f"{self.UNKNOWN_IP}:18991", self._dead_then(self.SUBNET_IP),
            subnet=[self.SUBNET_IP])
        self.assertEqual(status, "address-drift")
        self.assertEqual((ip, fp), (self.SUBNET_IP, PAIRED_FP))

    def test_subnet_candidate_list_is_bounded(self):
        """/24 扫描上限 16 个候选：这是每条命令一次的兜底，不是全网扫描。"""
        from flixcli import routing
        from flixcli import discovery

        hosts = [f"10.0.0.{index}" for index in range(1, 41)]
        with mock.patch.object(discovery, "local_hosts", return_value=hosts):
            candidates = routing._subnet_candidates()
        self.assertEqual(len(candidates), routing.SUBNET_PROBE_LIMIT)
        self.assertLessEqual(routing.SUBNET_PROBE_LIMIT, 16)

    def test_spoofed_candidate_is_rejected_by_the_hmac_challenge(self):
        """知道 fingerprint 就能让 /ping_v2 自报它 —— 但那证明不了持有密钥。"""
        rejected: list = []

        async def challenge(ip, peer_fp, **kwargs):
            rejected.append((ip, peer_fp))
            return False

        ip, _port, _fp, status = self._resolve(
            f"{self.UNKNOWN_IP}:18991", self._dead_then(self.GATEWAY_IP),
            gateway=self.GATEWAY_IP, challenge=challenge)
        self.assertEqual(status, "unreachable")
        self.assertEqual(ip, self.GATEWAY_IP)
        self.assertEqual(self._record()["ip"], self.DEAD_IP,
                         "挑战失败不得写回路由缓存")
        self.assertTrue(rejected)

    def test_verified_candidate_is_written_back(self):
        calls: list = []

        async def challenge(ip, peer_fp, **kwargs):
            calls.append((ip, peer_fp))
            return True

        ip, _port, _fp, status = self._resolve(
            f"{self.UNKNOWN_IP}:18991", self._dead_then(self.GATEWAY_IP),
            gateway=self.GATEWAY_IP, challenge=challenge)
        self.assertEqual(status, "address-drift")
        self.assertEqual(ip, self.GATEWAY_IP)
        self.assertEqual(self._record()["ip"], self.GATEWAY_IP)
        self.assertTrue(calls, "命中后必须做 HMAC challenge")

    def test_legacy_peer_without_a_secret_skips_the_challenge(self):
        """没有密钥可挑战（老配对）时按旧设备降级，不能因此判死地址。"""

        async def challenge(ip, peer_fp, **kwargs):
            raise AssertionError("没有共享密钥的 peer 不该被挑战")

        ip, _port, _fp, status = self._resolve(
            f"{self.UNKNOWN_IP}:18991", self._dead_then(self.GATEWAY_IP),
            gateway=self.GATEWAY_IP, challenge=challenge)
        self.assertEqual(status, "address-drift")
        self.assertEqual(ip, self.GATEWAY_IP)


async def _no_challenge(ip, peer_fp, **kwargs):
    raise AssertionError("no challenge expected in this case")


if __name__ == "__main__":
    unittest.main()
