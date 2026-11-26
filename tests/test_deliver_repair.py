"""deliver_with_repair：热路径不多付一次往返，失败时才修。

设计依据（实测）：每次发送都先 ping_v2 核实身份，在局域网里要多付约 60 ms
（裸发送中位 16.3 ms，加探测后 76.6 ms）。缓存平时是对的，所以探测只该在
「缓存被证伪」时发生。

同时钉住两条容易被写错的行为：
  * `timeout` 不重试 —— 请求可能已经送达，只是回执丢了，重试会造成重复消息；
  * `files.send_file` 的失败是返回字典而不是抛异常，也必须能被修复逻辑识别。
"""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from flixcli.channel import PeerError
from flixcli.config import Store
from flixcli.routing import deliver_with_repair

IDENT = {"fingerprint": "me-fp", "alias": "me", "deviceModel": "PC",
         "deviceType": "desktop", "os": "windows"}
PEER = "peer-fp"
STALE_PORT = 8891
LIVE_PORT = 18991


class DeliverWithRepairTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "db.sqlite")
        # 缓存里写的是过期端口
        self.store.upsert_device(PEER, alias="peer", ip="10.0.0.9",
                                 port=STALE_PORT)
        self.store.add_pair(PEER, "0000")
        self.calls: list[tuple[str, int, str]] = []

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _ping_answers_on_live_port(self):
        async def ping(ip, ident, port=8891, device_port=8891, timeout=6.0,
                       from_="manual"):
            if int(port) != LIVE_PORT:
                raise RuntimeError("connection refused")
            return {"fingerprint": PEER, "alias": "peer", "deviceModel": "PC",
                    "os": "windows", "version": 1}
        return ping

    def test_happy_path_does_not_probe(self):
        """缓存正确时不发探测：一条消息只应有一次投递。"""
        async def deliver(ip, port, fp):
            self.calls.append((ip, port, fp))
            return {"ok": True}

        async def ping_should_not_run(*a, **k):
            raise AssertionError("热路径不该 probe")

        with mock.patch("flixcli.channel.ping_v2", ping_should_not_run):
            result, repaired = asyncio.run(deliver_with_repair(
                self.store, IDENT, PEER[:8], deliver))
        self.assertEqual(result, {"ok": True})
        self.assertFalse(repaired)
        self.assertEqual(self.calls, [("10.0.0.9", STALE_PORT, PEER)])

    def test_dict_failure_is_repaired_and_retried(self):
        """send_file 用字典报告 unreachable：应探测到新端口并重试一次。"""
        async def deliver(ip, port, fp):
            self.calls.append((ip, port, fp))
            if port == STALE_PORT:
                return {"ok": False, "error": "unreachable"}
            return {"ok": True, "to": fp}

        with mock.patch("flixcli.channel.ping_v2",
                        self._ping_answers_on_live_port()):
            result, repaired = asyncio.run(deliver_with_repair(
                self.store, IDENT, PEER[:8], deliver))
        self.assertTrue(repaired)
        self.assertEqual(result, {"ok": True, "to": PEER})
        self.assertEqual([c[1] for c in self.calls], [STALE_PORT, LIVE_PORT])

    def test_raised_unreachable_is_repaired(self):
        async def deliver(ip, port, fp):
            self.calls.append((ip, port, fp))
            if port == STALE_PORT:
                raise PeerError("unreachable", "refused")
            return {"ok": True}

        with mock.patch("flixcli.channel.ping_v2",
                        self._ping_answers_on_live_port()):
            result, repaired = asyncio.run(deliver_with_repair(
                self.store, IDENT, PEER[:8], deliver))
        self.assertTrue(repaired)
        self.assertEqual(len(self.calls), 2)

    def test_timeout_is_never_retried(self):
        """超时不能重试：对方可能已经收到，重试会发两遍。"""
        async def deliver(ip, port, fp):
            self.calls.append((ip, port, fp))
            raise PeerError("timeout", "no reply")

        async def ping_should_not_run(*a, **k):
            raise AssertionError("超时不该触发修复探测")

        with mock.patch("flixcli.channel.ping_v2", ping_should_not_run):
            with self.assertRaises(PeerError):
                asyncio.run(deliver_with_repair(
                    self.store, IDENT, PEER[:8], deliver))
        self.assertEqual(len(self.calls), 1, "超时后不应重发")

    def test_repair_that_finds_nothing_keeps_the_original_failure(self):
        """探测也没找到别的端点时，保留原始失败（不要假装成功）。"""
        async def deliver(ip, port, fp):
            self.calls.append((ip, port, fp))
            return {"ok": False, "error": "unreachable"}

        async def ping_none(ip, ident, port=8891, device_port=8891, timeout=6.0,
                            from_="manual"):
            raise RuntimeError("no answer anywhere")

        with mock.patch("flixcli.channel.ping_v2", ping_none):
            result, repaired = asyncio.run(deliver_with_repair(
                self.store, IDENT, PEER[:8], deliver))
        self.assertFalse(repaired)
        self.assertEqual(result, {"ok": False, "error": "unreachable"})

    def test_not_found_is_not_repaired(self):
        """本地文件不存在不是网络问题，不该去探测对端。"""
        async def deliver(ip, port, fp):
            self.calls.append((ip, port, fp))
            return {"ok": False, "error": "not-found"}

        with mock.patch("flixcli.channel.ping_v2",
                        self._ping_answers_on_live_port()):
            result, repaired = asyncio.run(deliver_with_repair(
                self.store, IDENT, PEER[:8], deliver))
        self.assertFalse(repaired)
        self.assertEqual(len(self.calls), 1)

    def test_two_services_on_one_host_keeps_the_requested_identity(self):
        """同机两个端口各答一个指纹时，必须发给我们解析出的那一个。

        这是最初那版修复的 bug：谁应答就用谁，结果把消息送给了同机的另一个产品。
        """
        async def ping(ip, ident, port=8891, device_port=8891, timeout=6.0,
                       from_="manual"):
            if int(port) == 8891:
                return {"fingerprint": "other-product", "alias": "other",
                        "deviceModel": "PC", "os": "windows", "version": 1}
            return {"fingerprint": PEER, "alias": "peer", "deviceModel": "PC",
                    "os": "windows", "version": 1}

        with mock.patch("flixcli.channel.ping_v2", ping):
            from flixcli.routing import resolve_live

            ip, port, fp = asyncio.run(
                resolve_live(self.store, IDENT, PEER[:8]))
        self.assertEqual(fp, PEER, "不能被同机另一个产品顶替")
        self.assertEqual(port, LIVE_PORT)


if __name__ == "__main__":
    unittest.main()
