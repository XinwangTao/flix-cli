"""``desktop_api`` 端口状态的三条真实缺陷回归（v2.10 审计 R3 复核）。

缺陷来自对 ``_device_port_state()`` 的复核，**不是**假设：

1. **忽略 channel_port。** ``make_desktop_app(channel_port=...)`` 支持隔离实例
   （28991/18991 这类），但端口探测永远探 ``DEVICE_PORT``。于是一个跑在 28991 的
   daemon 会把「8891 被官方 Flix 占着」写进自己的 ``ports.device``，徽标指着
   别人的端口、用户去关错的进程。
2. **缓存只有一个槽。** 两个端口（默认口 + 隔离口）会互相覆盖，谁后写谁生效。
3. **超时探测会叠加子进程。** overview 每 2.5 秒被 GUI 拉一次，而单次探测的硬
   deadline 只有 2.5 秒；``asyncio.wait_for`` 超时只是取消 await，``to_thread``
   里那条线程与它起的 ``netstat`` 子进程还活着。下一次轮询又开一条 —— 在这台装了
   终端防护的机器上 netstat 要好几个秒，子进程会一直堆。

修法（本文件的验收口径）：
- 按传入的 channel_port 探测，缓存按端口隔离；
- **同一端口 single-flight**：并发/接续的轮询共享同一次探测，超时只决定「这次回答
  用不用旧值」，探测本身继续跑完并回填缓存，下一次轮询直接命中；
- deadline 留足 GUI 轮询预算（≥ 5s，约两个轮询周期），不再踩在超时边缘。

测试一律 mock ``flixcli.bindcheck.check_port``（真实现会起 netstat 子进程），
并且只用 28xxx / 28991 这类测试端口，绝不碰 8891 或用户实例。
"""
from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from flixcli import DEVICE_PORT, desktop_api
from flixcli.config import Store


def _reset_port_cache() -> None:
    """原地清空模块级缓存（含按端口的槽与 inflight 登记）。

    必须 mutate：``_device_port_state`` 引用的是模块属性，重新绑定性也能生效，
    但原地清空更接近「清缓存」语义，也与既有 overview 用例的助手保持一致。
    """
    desktop_api._PORT_STATE.clear()
    desktop_api._PORT_STATE.update({"at": 0.0, "value": None})


def _ok_state(port: int) -> dict:
    return {"state": "ok", "port": port, "owner_pid": None,
            "owner_name": "", "degraded": False}


class DevicePortStatePortAwareTests(unittest.IsolatedAsyncioTestCase):
    """``_device_port_state()`` 的端口参数 / 缓存隔离 / single-flight。"""

    def setUp(self) -> None:
        _reset_port_cache()

    def tearDown(self) -> None:
        _reset_port_cache()

    async def test_probe_uses_the_channel_port_it_was_given(self) -> None:
        calls: list[int] = []

        def fake_check_port(port):
            calls.append(port)
            return _ok_state(port)

        with mock.patch("flixcli.bindcheck.check_port", fake_check_port):
            got = await desktop_api._device_port_state(28991)

        self.assertEqual(calls, [28991],
                         "必须探传入的 channel_port，不是写死的 DEVICE_PORT")
        self.assertEqual(got["port"], 28991,
                         "结论里的 port 必须是真探的那个端口（徽标要显示它）")

    async def test_default_argument_still_probes_the_device_port(self) -> None:
        calls: list[int] = []

        def fake_check_port(port):
            calls.append(port)
            return _ok_state(port)

        with mock.patch("flixcli.bindcheck.check_port", fake_check_port):
            got = await desktop_api._device_port_state()

        self.assertEqual(calls, [DEVICE_PORT], "无参调用必须退回设备通道默认口")
        self.assertEqual(got["port"], DEVICE_PORT)

    async def test_overview_probes_the_apps_channel_port(self) -> None:
        """走真实 aiohttp 路由：overview 的 ports.device 必须属于本实例的口。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(Path(tmp.name) / "relaydesk.db")
        self.addCleanup(store.close)
        app, _publish = desktop_api.make_desktop_app(
            store, {"fingerprint": "fp-me", "alias": "me"},
            lambda *args: None, channel_port=28991)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)

        with mock.patch("flixcli.bindcheck.check_port",
                        lambda port: _ok_state(port)):
            resp = await client.get("/api/overview")
            self.assertEqual(resp.status, 200, await resp.text())
            body = await resp.json()

        dev = body["ports"]["device"]
        self.assertEqual(dev["port"], 28991,
                         "隔离实例（channel_port=28991）的端口状态不能报 8891")

    async def test_cache_is_isolated_per_port(self) -> None:
        calls: list[int] = []

        def fake_check_port(port):
            calls.append(port)
            return _ok_state(port)

        with mock.patch("flixcli.bindcheck.check_port", fake_check_port):
            first = await desktop_api._device_port_state(28991)
            again = await desktop_api._device_port_state(28991)   # TTL 内命中缓存
            other = await desktop_api._device_port_state(28992)   # 另一个口，必须真探
            first_again = await desktop_api._device_port_state(28991)

        self.assertEqual(calls, [28991, 28992],
                         "缓存必须按端口隔离：一个口的缓存不能被另一个口顶掉")
        self.assertEqual(first, again)
        self.assertEqual(first, first_again)
        self.assertEqual(other["port"], 28992)

    async def test_concurrent_expired_polls_share_one_probe(self) -> None:
        """并发轮询（GUI 双击 / 多标签）只能开一次探测，不能各起一条线程。"""
        calls: list[int] = []

        def slow_check_port(port):
            calls.append(port)
            time.sleep(0.2)
            return _ok_state(port)

        with mock.patch("flixcli.bindcheck.check_port", slow_check_port), \
                mock.patch.object(desktop_api, "_PORT_DEADLINE_S", 5.0):
            first, second = await asyncio.gather(
                desktop_api._device_port_state(28991),
                desktop_api._device_port_state(28991))

        self.assertEqual(calls, [28991], "同一端口的并发探测必须 single-flight")
        self.assertEqual(first, second)
        self.assertEqual(first["state"], "ok")

    async def test_timed_out_probe_is_not_restarted_on_the_next_poll(self) -> None:
        """超时后下一次轮询必须加入同一次探测，而不是再起一条线程/子进程。"""
        calls: list[int] = []

        def slow_check_port(port):
            calls.append(port)
            time.sleep(0.3)
            return _ok_state(port)

        with mock.patch("flixcli.bindcheck.check_port", slow_check_port), \
                mock.patch.object(desktop_api, "_PORT_DEADLINE_S", 0.05):
            first = await desktop_api._device_port_state(28991)   # 超时，没有旧值
            second = await desktop_api._device_port_state(28991)  # 立刻再拉一次
            self.assertEqual(calls, [28991],
                             "过期探测必须 single-flight，不许堆叠子进程")
            # 等后台那次探测跑完：它要把结论回填进缓存，下一次轮询直接命中。
            await asyncio.sleep(0.4)
            third = await desktop_api._device_port_state(28991)

        self.assertEqual(first["state"], "check_failed")
        self.assertIs(first["degraded"], True)
        self.assertIs(first.get("stale"), True)
        self.assertEqual(first["port"], 28991)
        self.assertEqual(second["state"], "check_failed")
        self.assertEqual(calls, [28991], "回填缓存后不得再新开探测")
        self.assertEqual(third["state"], "ok", "跑完的探测结论必须回填缓存")
        self.assertNotIn("stale", third, "命中缓存不是 stale")


class PortStateBudgetTests(unittest.TestCase):
    """非功能契约：deadline 要给 GUI 轮询留够预算。"""

    def test_deadline_covers_at_least_two_gui_poll_cycles(self) -> None:
        # gui.py: ``self.timer.start(2500)`` —— overview 每 2.5 秒一拉。
        # 2.5 秒的硬超时正好落在「探测还可能很快」的边界上，本机 netstat 要好几个
        # 秒，结果是每次都超时、状态永远 stale。留两个轮询周期。
        self.assertGreaterEqual(desktop_api._PORT_DEADLINE_S, 5.0)

    def test_ttl_is_longer_than_the_deadline(self) -> None:
        # TTL ≤ deadline 会让缓存比探测还短命：每次轮询都过期，等于没有缓存。
        self.assertGreater(desktop_api._PORT_TTL_S, desktop_api._PORT_DEADLINE_S)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
