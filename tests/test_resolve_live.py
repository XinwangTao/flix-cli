"""resolve_live：发送前先问对端「你是谁」，把过期的缓存纠正过来。

两类真实故障，都是「显示发送成功、对方却收不到」：

  1. **端口漂移**：官方 Flix 占了 8891，RelayDesk 退到 18991。缓存里那行还写着
     8891，于是每次发送都打在一个没人监听的端口上。
  2. **身份漂移**：机器重新生成了指纹（state 目录被清、prefs 丢失）。缓存里还是
     旧指纹，接收方按「未配对」丢弃，发送方却以为已送达。

resolve_live 在解析之后再 ping_v2 一次：拿对端真实自称的指纹与端口，写回缓存，
必要时（局域网邻居）顺手配对。
"""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from flixcli.config import Store
from flixcli.routing import resolve_live, resolve_target

IDENT = {"fingerprint": "me-fp", "alias": "me", "deviceModel": "PC",
         "deviceType": "desktop", "os": "windows"}
OLD_FP = "old-fingerprint"
NEW_FP = "new-fingerprint"


class ResolveLiveTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "db.sqlite")

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def _fake_ping(self, answers: dict[int, dict | None]):
        async def ping(ip, ident, port=8891, device_port=8891, timeout=6.0,
                       from_="manual"):
            reply = answers.get(int(port))
            if reply is None:
                raise RuntimeError("connection refused")
            return reply
        return ping

    def test_stale_port_is_corrected(self):
        """缓存说 8891，实际服务在 18991 —— 应改用 18991 并修正缓存。"""
        self.store.upsert_device(OLD_FP, alias="peer", port=8891,
                                 ip="10.0.0.9")
        self.store.add_pair(OLD_FP, "0000")
        answers = {18991: {"fingerprint": OLD_FP, "alias": "peer",
                           "deviceModel": "PC", "os": "windows",
                           "version": 1}}
        with mock.patch("flixcli.channel.ping_v2", self._fake_ping(answers)):
            ip, port, fp = asyncio.run(
                resolve_live(self.store, IDENT, "10.0.0.9:8891"))
        self.assertEqual((ip, port, fp), ("10.0.0.9", 18991, OLD_FP))
        healed = {r["fingerprint"]: r for r in self.store.devices()}
        self.assertEqual(healed[OLD_FP]["port"], 18991,
                         "缓存里的端口应被修正，否则下一条命令又要重试")

    def test_stale_fingerprint_is_corrected_and_paired(self):
        """缓存说是旧指纹，对端其实换了新身份 —— 应改用新指纹并自动配对。"""
        self.store.upsert_device(OLD_FP, alias="peer", port=18991,
                                 ip="10.0.0.9")
        self.store.add_pair(OLD_FP, "0000")
        answers = {18991: {"fingerprint": NEW_FP, "alias": "peer",
                           "deviceModel": "PC", "os": "windows",
                           "version": 1}}
        paired_calls = []

        async def fake_pair(ip, my_fp, peer_fp, code, port=8891, timeout=30.0,
                            action="", auto=False):
            paired_calls.append((ip, peer_fp, auto))
            return 0, "{0: success}"

        with mock.patch("flixcli.channel.ping_v2", self._fake_ping(answers)), \
                mock.patch("flixcli.channel.pair_device", fake_pair):
            ip, port, fp = asyncio.run(
                resolve_live(self.store, IDENT, "10.0.0.9:18991"))
        self.assertEqual(fp, NEW_FP, "应使用对端真实指纹")
        self.assertTrue(paired_calls, "新身份未被配对时应自动发起配对")
        self.assertTrue(paired_calls[0][2], "自动配对要带 auto 标记")

    def test_unreachable_falls_back_to_cache(self):
        """对端完全不应答时，退回缓存结果，让调用方给出有意义的报错。"""
        self.store.upsert_device(OLD_FP, alias="peer", port=18991,
                                 ip="10.0.0.9")
        with mock.patch("flixcli.channel.ping_v2",
                        self._fake_ping({})):
            ip, port, fp = asyncio.run(
                resolve_live(self.store, IDENT, "10.0.0.9:18991"))
        self.assertEqual((ip, port, fp), ("10.0.0.9", 18991, OLD_FP))

    def test_unknown_target_is_not_invented(self):
        ip, port, fp = asyncio.run(
            resolve_live(self.store, IDENT, "no-such-alias"))
        self.assertIsNone(ip)

    def test_sibling_port_helper(self):
        from flixcli.routing import _sibling_port_for_resolution

        self.assertEqual(_sibling_port_for_resolution(8891), 18991)
        self.assertEqual(_sibling_port_for_resolution(18991), 8891)
        self.assertIsNone(_sibling_port_for_resolution(None))
        self.assertIsNone(_sibling_port_for_resolution(1234))


class CacheShapeTests(unittest.TestCase):
    """resolve_target 的既有语义不能被 resolve_live 改坏。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "db.sqlite")

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def test_ip_and_port_still_resolve(self):
        self.store.upsert_device("fp-1", alias="peer", port=18991,
                                 ip="10.0.0.9")
        self.store.add_pair("fp-1", "0000")
        ip, port, fp = resolve_target(self.store, "10.0.0.9:18991")
        self.assertEqual((ip, port, fp), ("10.0.0.9", 18991, "fp-1"))


if __name__ == "__main__":
    unittest.main()
