"""v2.10.0 ``/api/overview`` 新字段 ``ports`` / ``heal`` 的回归。

两个字段都是「用户报『设备时有时无 / 换了 IP 不更新』时最先要看的东西」，所以
必须钉住三件事：

  a. 形状：``ports.device`` 是本实例 ``channel_port`` 上 ``bindcheck.check_port`` 的
     结论，``heal`` 是 ``ratelimit.summary(store)``；键少一个，GUI 运维视图就静默变空。
  b. ``_device_port_state`` 的非功能契约：**绝不阻塞 overview**。TTL 缓存 +
     线程探测 + 硬超时；超时有旧值就标 ``stale`` 复用，没旧值就 ``check_failed``，
     异常也落成 ``check_failed`` —— 宁可说「不知道」，也不假装 ``ok``，并且
     不能把 2 秒一次的 GUI 心跳打成 500。
  c. 限频状态是从库上现读的，跨用例必须干净（``ratelimit.reset``）。

测试一律 mock ``flixcli.bindcheck.check_port``：真实实现会起 ``netstat`` 子进程，
在这台装了终端防护的机器上要好几秒。超时用例把 ``_PORT_DEADLINE_S`` 压到 0.05s，
探测体只睡 0.3s —— 既能稳定超时，又不会让用例等 2.5 秒。
"""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from flixcli import DEVICE_PORT, desktop_api, ratelimit
from flixcli.config import Store

# bindcheck 的四种结论：四态之外的值说明契约被改了。
PORT_STATES = ("ok", "in_use_foreign", "in_use_self", "check_failed")

# 隔离实例（不进 8891）的设备通道口：overview 的 ``ports.device`` 必须报**本实例**
# 这个口。旧断言写死 ``DEVICE_PORT``，等于把「忽略 make_desktop_app(channel_port=...)」
# 这个 bug 钉成了契约 —— 隔离实例跑在 28991 上却让徽标指着 8891，用户会去关错进程。
ISOLATED_CHANNEL_PORT = 28991


def _reset_port_cache() -> None:
    """原地重置模块级缓存。

    必须 mutate 而不是 ``desktop_api._PORT_STATE = {...}``：``_device_port_state``
    里引用的是模块属性，重新绑定也能生效，但原地更新更接近「清缓存」的语义，
    也不会让已经拿到的引用失效。
    """
    desktop_api._PORT_STATE.clear()
    desktop_api._PORT_STATE.update({"at": 0.0, "value": None})


def _ok_state(port: int = DEVICE_PORT) -> dict:
    return {"state": "ok", "port": port, "owner_pid": None,
            "owner_name": "", "degraded": False}


class DevicePortStateTests(unittest.IsolatedAsyncioTestCase):
    """``_device_port_state()`` 的缓存 / 超时 / 异常路径（不起线程外的真进程）。"""

    def setUp(self):
        _reset_port_cache()

    def tearDown(self):
        _reset_port_cache()

    async def test_probe_result_passes_through_and_is_called_once(self):
        calls: list[int] = []
        probe = {"state": "in_use_foreign", "port": DEVICE_PORT,
                 "owner_pid": 4242, "owner_name": "evil.exe", "degraded": True}

        def fake_check_port(port):
            calls.append(port)
            return dict(probe)

        with mock.patch("flixcli.bindcheck.check_port", fake_check_port):
            got = await desktop_api._device_port_state()

        self.assertEqual(calls, [DEVICE_PORT], "必须只探测一次且探的是设备通道端口")
        self.assertEqual(got, probe, "探测结论必须原样透传")
        self.assertEqual(got["state"], "in_use_foreign")
        self.assertTrue(got["degraded"])

    async def test_second_call_within_ttl_hits_the_cache(self):
        calls: list[int] = []

        def fake_check_port(port):
            calls.append(port)
            return _ok_state(port)

        with mock.patch("flixcli.bindcheck.check_port", fake_check_port):
            first = await desktop_api._device_port_state()
            second = await desktop_api._device_port_state()

        self.assertEqual(len(calls), 1, "TTL 内第二次探测必须命中缓存，不许再探")
        self.assertEqual(first, second)
        self.assertNotIn("stale", second, "命中缓存不是 stale")

    async def test_cache_expires_after_ttl(self):
        calls: list[int] = []

        def fake_check_port(port):
            calls.append(port)
            return _ok_state(port)

        with mock.patch("flixcli.bindcheck.check_port", fake_check_port):
            await desktop_api._device_port_state()
            self.assertEqual(len(calls), 1)
            # 把缓存时间手动调老 20 秒（默认 TTL 10 秒）：不真等。
            desktop_api._PORT_STATE["at"] = time.monotonic() - 20.0
            await desktop_api._device_port_state()

        self.assertEqual(len(calls), 2, "TTL 过期后必须重新探测")

    async def test_timeout_reuses_previous_value_and_keeps_it_degraded(self):
        previous = {"state": "in_use_foreign", "port": DEVICE_PORT,
                    "owner_pid": 4242, "owner_name": "evil.exe",
                    "degraded": True}
        desktop_api._PORT_STATE.update(
            {"at": time.monotonic() - 20.0, "value": dict(previous)})

        def slow_check_port(port):
            time.sleep(0.3)  # 只睡到足够超时，不拖慢用例
            return _ok_state(port)

        with mock.patch("flixcli.bindcheck.check_port", slow_check_port), \
                mock.patch.object(desktop_api, "_PORT_DEADLINE_S", 0.05):
            got = await desktop_api._device_port_state()

        self.assertTrue(got.get("stale"), "超时复用旧值必须标 stale")
        self.assertEqual(got["state"], "in_use_foreign", "旧结论不能被洗成 ok")
        self.assertEqual(got["owner_pid"], 4242)
        self.assertIs(got["degraded"], True,
                      "超时不得把旧值里已有的 degraded 改成 False")

    async def test_timeout_without_previous_value_is_check_failed(self):
        def slow_check_port(port):
            time.sleep(0.3)
            return _ok_state(port)

        with mock.patch("flixcli.bindcheck.check_port", slow_check_port), \
                mock.patch.object(desktop_api, "_PORT_DEADLINE_S", 0.05):
            got = await desktop_api._device_port_state()

        self.assertEqual(got["state"], "check_failed")
        self.assertIs(got["degraded"], True)
        self.assertIs(got.get("stale"), True)
        self.assertEqual(got["port"], DEVICE_PORT)

    async def test_probe_exception_degrades_without_raising(self):
        def boom(port):
            raise RuntimeError("netstat exploded")

        with mock.patch("flixcli.bindcheck.check_port", boom):
            got = await desktop_api._device_port_state()  # 不许把异常抛给调用方

        self.assertEqual(got["state"], "check_failed")
        self.assertIs(got["degraded"], True)
        self.assertEqual(got["port"], DEVICE_PORT)
        self.assertIn("RuntimeError", got.get("detail", ""))
        self.assertIsNone(desktop_api._PORT_STATE["value"],
                          "探测失败不能把失败结论写进缓存")


class OverviewContractTests(unittest.IsolatedAsyncioTestCase):
    """走真实 ``make_desktop_app`` + aiohttp 测试客户端，钉住响应形状。"""

    async def asyncSetUp(self):
        _reset_port_cache()
        ratelimit.reset()
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "relaydesk.db")
        self.ident = {"fingerprint": "fp-me", "alias": "me"}
        app, self.publish = desktop_api.make_desktop_app(
            self.store, self.ident, lambda *args: None,
            channel_port=ISOLATED_CHANNEL_PORT)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.store.close()
        self._tmp.cleanup()
        ratelimit.reset()
        _reset_port_cache()

    async def _overview(self, check_port=None) -> dict:
        fake = check_port or (lambda port: _ok_state(port))
        with mock.patch("flixcli.bindcheck.check_port", fake):
            resp = await self.client.get("/api/overview")
            self.assertEqual(resp.status, 200, await resp.text())
            return await resp.json()

    async def test_overview_carries_ports_device_and_heal(self):
        body = await self._overview()
        self.assertIn("ports", body, "少了 ports 字段，GUI 读不到端口结论")
        self.assertIn("device", body["ports"])
        self.assertIsInstance(body["ports"]["device"], dict)
        self.assertIn("heal", body, "少了 heal 字段，运维视图看不到限频状态")

    async def test_ports_device_shape(self):
        dev = (await self._overview())["ports"]["device"]
        self.assertEqual(dev["port"], ISOLATED_CHANNEL_PORT,
                         "ports.device 必须是本实例的 channel_port，不是写死的 8891")
        self.assertEqual(DEVICE_PORT, 8891)
        self.assertIn(dev["state"], PORT_STATES)
        self.assertIsInstance(dev["degraded"], bool)
        for key in ("owner_pid", "owner_name"):
            self.assertIn(key, dev, f"缺字段 {key}（未知时应该是 null/空串）")

    async def test_heal_shape(self):
        heal = (await self._overview())["heal"]
        for key in ("tracked", "suppressed", "byFingerprint"):
            self.assertIn(key, heal, f"heal 缺字段 {key}")
        self.assertIsInstance(heal["tracked"], int)
        self.assertIsInstance(heal["suppressed"], int)
        self.assertIsInstance(heal["byFingerprint"], dict)

    async def test_probe_exception_does_not_turn_overview_into_500(self):
        def boom(port):
            raise RuntimeError("netstat exploded")

        body = await self._overview(check_port=boom)
        dev = body["ports"]["device"]
        self.assertEqual(dev["state"], "check_failed")
        self.assertIs(dev["degraded"], True)

    async def test_heal_is_empty_without_any_rate_limit_record(self):
        body = await self._overview()
        self.assertEqual(body["heal"],
                         {"tracked": 0, "suppressed": 0, "byFingerprint": {}})

    async def test_heal_reports_a_suppressed_attempt(self):
        limiter = ratelimit.limiter_for(self.store, "fp-x")
        self.assertEqual(limiter.allow(), (True, ratelimit.OK))
        # 默认 min_interval_s=60：紧接着的第二次必然被拦下（只累加 suppressed）。
        self.assertEqual(limiter.allow(), (False, ratelimit.COOLDOWN))

        heal = (await self._overview())["heal"]
        self.assertGreaterEqual(heal["suppressed"], 1,
                                "被拦下的自愈尝试必须在 overview 里可见")
        self.assertEqual(heal["tracked"], 1)
        self.assertIn("fp-x", heal["byFingerprint"])
        row = heal["byFingerprint"]["fp-x"]
        self.assertEqual(row["suppressed"], 1)
        self.assertGreater(row["next_allowed_at_s"], 0.0)


if __name__ == "__main__":
    unittest.main()
