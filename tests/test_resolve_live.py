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
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from flixcli import routing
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


class AdvertisedPortTests(unittest.TestCase):
    """v2.9.0 G4：自报身份必须用**真实设备端口**，不能写死 8891。

    现场证据（docs/interop-v2.9-baseline.md §4.4，12:36:33）：`flix ping` 用
    8891 自报，官方桌面端就把我们那条设备记录改成 `port=8891`，随后把消息发到
    `127.0.0.1:8891`（它自己）—— 我们永远收不到，官方 UI 却显示已发送。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "db.sqlite")
        self._cached = routing._local_port_cache
        routing._local_port_cache = (0.0, 0)

    def tearDown(self):
        routing._local_port_cache = self._cached
        self.store.close()
        self._tmp.cleanup()

    def test_env_var_wins(self):
        with mock.patch.dict(os.environ, {"FLIX_DEVICE_PORT": "28991"}):
            self.assertEqual(routing.local_advertised_port(), 28991)

    def test_running_daemon_port_is_used(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FLIX_DEVICE_PORT", None)
            with mock.patch.object(routing, "_local_api_device_port",
                                   side_effect=lambda port, timeout=0.25:
                                   28991 if port == 18998 else 0):
                self.assertEqual(routing.local_advertised_port(), 28991)

    def test_falls_back_to_the_default_port(self):
        os.environ.pop("FLIX_DEVICE_PORT", None)
        with mock.patch.object(routing, "_local_api_device_port",
                               return_value=0):
            self.assertEqual(routing.local_advertised_port(),
                             routing.DEVICE_PORT)

    def test_official_desktop_api_is_not_mistaken_for_ours(self):
        """官方 8898 也答 `/api/self`（且报的是它自己的 API 端口），不能信。

        所以探测只认 `/api/overview`（flix-cli 扩展，官方 404）。这里把 urlopen
        换成假的，钉住请求的 URL。
        """
        urls: list[str] = []

        class _Reply:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return b'{"self": {"port": 28991}}'

        def fake_urlopen(url, timeout=None):
            urls.append(url)
            return _Reply()

        with mock.patch.object(routing.urllib.request, "urlopen", fake_urlopen):
            self.assertEqual(routing._local_api_device_port(18998), 28991)
        self.assertTrue(urls and urls[0].endswith("/api/overview"),
                        f"探测必须打 /api/overview，不能打 /api/self: {urls}")

    def test_runtime_info_carries_our_daemon_pid_in_cli_process(self):
        """``flix self`` 是另一进程；本机 daemon 的 pid 要随真实设备端口返回。"""
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FLIX_DEVICE_PORT", None)
            with mock.patch.object(
                    routing, "_local_api_identity",
                    side_effect=lambda port, timeout=0.25:
                    (28991, 4321) if port == 18998 else (0, 0)):
                self.assertEqual(routing.local_runtime_info(), (28991, 4321))

    def test_runtime_info_falls_back_when_no_daemon_answers(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FLIX_DEVICE_PORT", None)
            with mock.patch.object(routing, "_local_api_identity",
                                   return_value=(0, 0)):
                self.assertEqual(routing.local_runtime_info(),
                                 (routing.DEVICE_PORT, 0))

    def test_resolve_live_reports_the_real_port_to_the_peer(self):
        self.store.upsert_device(OLD_FP, alias="peer", port=8891,
                                 ip="10.0.0.9")
        self.store.add_pair(OLD_FP, "0000")
        seen: list[int] = []

        async def ping(ip, ident, port=8891, device_port=8891, timeout=6.0,
                       from_="manual"):
            seen.append(int(device_port))
            return {"fingerprint": OLD_FP, "alias": "peer", "version": 1}

        with mock.patch.dict(os.environ, {"FLIX_DEVICE_PORT": "28991"}), \
                mock.patch("flixcli.channel.ping_v2", ping):
            asyncio.run(resolve_live(self.store, IDENT, "10.0.0.9:8891"))
        self.assertTrue(seen)
        self.assertEqual(set(seen), {28991},
                         f"ping_v2 自报的必须是真实设备端口: {seen}")

    def test_resolve_live_accepts_an_explicit_device_port(self):
        self.store.upsert_device(OLD_FP, alias="peer", port=8891,
                                 ip="10.0.0.9")
        self.store.add_pair(OLD_FP, "0000")
        seen: list[int] = []

        async def ping(ip, ident, port=8891, device_port=8891, timeout=6.0,
                       from_="manual"):
            seen.append(int(device_port))
            return {"fingerprint": OLD_FP, "alias": "peer", "version": 1}

        with mock.patch("flixcli.channel.ping_v2", ping):
            asyncio.run(resolve_live(self.store, IDENT, "10.0.0.9:8891",
                                     device_port=28992))
        self.assertEqual(set(seen), {28992})

    def test_cli_ping_defaults_to_the_real_port(self):
        from flixcli import cli as cli_mod

        captured: dict = {}

        async def fake_ping(ip, ident, port=8891, device_port=8891,
                            timeout=6.0, from_="manual"):
            captured["device_port"] = device_port
            return {"fingerprint": NEW_FP}

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"APPDATA": tmp,
                                             "FLIX_DEVICE_PORT": "28991"}), \
                mock.patch("flixcli.channel.ping_v2", fake_ping):
            args = mock.Mock(to="127.0.0.1:8891", device_port=None,
                             timeout=6.0, json=False)
            code = asyncio.run(cli_mod.cmd_ping(args))
        self.assertEqual(code, 0)
        self.assertEqual(captured["device_port"], 28991,
                         "flix ping 的自报端口必须是本机真实设备端口")

    def test_cli_ping_still_honours_an_explicit_flag(self):
        from flixcli import cli as cli_mod

        captured: dict = {}

        async def fake_ping(ip, ident, port=8891, device_port=8891,
                            timeout=6.0, from_="manual"):
            captured["device_port"] = device_port
            return {"fingerprint": NEW_FP}

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"APPDATA": tmp,
                                             "FLIX_DEVICE_PORT": "28991"}), \
                mock.patch("flixcli.channel.ping_v2", fake_ping):
            args = mock.Mock(to="127.0.0.1:8891", device_port=28993,
                             timeout=6.0, json=False)
            asyncio.run(cli_mod.cmd_ping(args))
        self.assertEqual(captured["device_port"], 28993,
                         "显式 --device-port 仍然优先")


if __name__ == "__main__":
    unittest.main()
