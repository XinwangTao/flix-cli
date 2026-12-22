"""``/api/overview`` 的 ADB 设备快照缓存（v2.10 审计：每轮同步 ``adb devices -l``）。

缺陷不是假设出来的：``desktop_api.overview_get`` 每被拉一次就 ``await
adb_client.devices()``，而 ``/api/overview`` 是 GUI 心跳（``gui.py`` 每 2.5 秒
一次）。后果有三条：

1. 首次调用要等 adb server 起来（常常 1~2 秒），GUI 的首轮身份核对会撞上它；
   设备卡住时还要等适配器自己的 10 秒 subprocess 超时。
2. 每 2.5 秒一次 ``adb devices -l`` 子进程，而设备列表几秒内基本不变。
3. 超时如果被当成「终止这次调用」，下一轮又会重开一次 loader —— 正是端口探测
   在 v2.10 R3 里踩过的坑（见 ``tests/test_desktop_api_port_state.py``）。

验收口径（本文件钉住）：
- 命中 TTL 时不再调用 loader；TTL 用 monotonic 时钟，边界是 ``< ttl``；
- 同一时刻只有一个 loader 在跑（single-flight），并发/接续的请求共享它；
- deadline 只结束「等待」，**绝不终止 loader**：超时后下一次请求仍加入同一次
  刷新，刷新完成会回填缓存，下一次直接命中且 ``stale=False``；
- 有旧快照时超时/异常复用旧值并标 ``stale``；没有旧快照时如实报错
  （``ok=False`` + ``error=timeout``），不许假成功；
- 阻塞 loader 必须移出事件循环（线程里跑），事件循环仍能处理别的请求；
- 缓存是 **app 级**（``make_desktop_app`` 每实例一份），两个 app 不共享。

安全：全部用合成数据（``AdbDevice`` 与 FakeAdbClient），绝不调用真的 adb、
不启动 daemon、不碰 8891 / 用户实例；端口探测一律 mock（真实现会起 netstat）。
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from flixcli import desktop_api
from flixcli.adb import AdbDevice, AdbError
from flixcli.adb_snapshot import AdbSnapshotCache, SnapshotClosedError
from flixcli.config import Store


def _device(serial: str = "emu-1") -> AdbDevice:
    return AdbDevice(serial, "device", model="Pixel", product="panther",
                     transport="1")


def _port_ok(port: int) -> dict:
    return {"state": "ok", "port": port, "owner_pid": None,
            "owner_name": "", "degraded": False}


def _reset_port_cache() -> None:
    desktop_api._PORT_STATE.clear()
    desktop_api._PORT_STATE.update({"at": 0.0, "value": None})


class FakeClock:
    """手动推进的 monotonic 替代，让 TTL 边界可断言而不用 sleep。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class SnapshotCacheTests(unittest.IsolatedAsyncioTestCase):
    """``AdbSnapshotCache`` 自身：TTL / single-flight / 超时 / 异常 / 线程。"""

    async def test_fresh_snapshot_is_served_from_cache(self) -> None:
        clock = FakeClock()
        calls: list[int] = []

        async def loader() -> list[AdbDevice]:
            calls.append(1)
            return [_device()]

        cache = AdbSnapshotCache(loader, ttl=5.0, clock=clock)
        first = await cache.snapshot()
        again = await cache.snapshot()

        self.assertEqual(calls, [1], "同一快照不许重复调用 loader")
        self.assertEqual([d.serial for d in first.devices], ["emu-1"])
        self.assertFalse(first.stale)
        self.assertIsNone(first.error)
        self.assertFalse(again.stale)
        self.assertEqual([d.serial for d in again.devices], ["emu-1"])

    async def test_ttl_boundary_is_monotonic_and_relative(self) -> None:
        clock = FakeClock()
        calls: list[int] = []
        gate = asyncio.Event()

        async def loader() -> list[AdbDevice]:
            calls.append(1)
            if len(calls) > 1:
                await gate.wait()  # 第二次刷新挂住：证明它是后台跑的
            return [_device()]

        cache = AdbSnapshotCache(loader, ttl=5.0, clock=clock)
        await cache.snapshot()
        clock.advance(4.999)
        within = await cache.snapshot()
        self.assertEqual(len(calls), 1, "TTL 内（哪怕只差 1ms）必须命中缓存")
        self.assertFalse(within.stale)
        self.assertAlmostEqual(within.age, 4.999, places=3)

        clock.advance(0.002)  # 累计 5.001 > ttl
        expired = await cache.snapshot()
        self.assertTrue(expired.stale,
                        "有过期快照时先回旧值（stale），刷新在后台跑，不等 adb")
        self.assertEqual([d.serial for d in expired.devices], ["emu-1"])
        self.assertAlmostEqual(expired.age, 5.001, places=3)
        for _ in range(5):  # 让后台刷新真的跑起来（挂在 gate 上）
            await asyncio.sleep(0)
        self.assertEqual(len(calls), 2, "超过 TTL 必须触发一次刷新")

        gate.set()
        # 明确的刷新请求会等这次（已在飞的）刷新完成并回填。
        fresh = await cache.snapshot(refresh=True)
        self.assertEqual(len(calls), 2, "刷新完成后不许再拉一次")
        self.assertFalse(fresh.stale)
        self.assertLess(fresh.age, 0.01)
        self.assertIsNone(fresh.error)

    async def test_concurrent_callers_share_one_loader(self) -> None:
        gate = asyncio.Event()
        calls: list[int] = []

        async def loader() -> list[AdbDevice]:
            calls.append(1)
            await gate.wait()
            return [_device()]

        cache = AdbSnapshotCache(loader, ttl=5.0)
        first = asyncio.ensure_future(cache.snapshot())
        second = asyncio.ensure_future(cache.snapshot())
        for _ in range(5):
            await asyncio.sleep(0)
        self.assertEqual(len(calls), 1, "并发请求必须共享同一次刷新")

        gate.set()
        got = await asyncio.gather(first, second)
        self.assertEqual(len(calls), 1)
        for snap in got:
            self.assertEqual([d.serial for d in snap.devices], ["emu-1"])
            self.assertFalse(snap.stale)

    async def test_refresh_bypasses_ttl_but_still_single_flight(self) -> None:
        calls: list[int] = []

        async def loader() -> list[AdbDevice]:
            calls.append(1)
            return [_device()]

        cache = AdbSnapshotCache(loader, ttl=60.0)
        await cache.snapshot()
        await cache.snapshot()
        self.assertEqual(len(calls), 1)

        await cache.snapshot(refresh=True)
        self.assertEqual(len(calls), 2,
                          "refresh=True 是明确的用户语义，必须绕过 TTL")

    async def test_timeout_without_snapshot_reports_the_error(self) -> None:
        release = asyncio.Event()
        calls: list[int] = []

        async def loader() -> list[AdbDevice]:
            calls.append(1)
            await release.wait()
            return [_device()]

        cache = AdbSnapshotCache(loader, ttl=5.0, deadline=0.02)
        got = await cache.snapshot()

        self.assertIsNone(got.devices, "没有旧快照时不许拿空列表冒充成功")
        self.assertIsInstance(got.error, TimeoutError)
        self.assertEqual(len(calls), 1)
        release.set()

    async def test_deadline_never_kills_or_restarts_the_loader(self) -> None:
        """v2.10 R3 的坑：异步超时只是结束等待，loader 必须继续跑完并回填。"""
        release = asyncio.Event()
        calls: list[int] = []

        async def loader() -> list[AdbDevice]:
            calls.append(1)
            await release.wait()
            return [_device()]

        cache = AdbSnapshotCache(loader, ttl=5.0, deadline=0.02)
        timed_out = await cache.snapshot()
        self.assertIsNone(timed_out.devices)
        second = await cache.snapshot()  # 仍加入同一次刷新，不新开 loader
        self.assertIsNone(second.devices)
        self.assertEqual(len(calls), 1, "超时不得终止 loader，也不得每轮重启它")

        release.set()
        filled = await cache.snapshot()  # 加入正在跑的刷新并等它完成
        self.assertEqual(len(calls), 1)
        self.assertFalse(filled.stale, "刷新完成后必须回填，下一次不许再标 stale")
        self.assertEqual([d.serial for d in filled.devices], ["emu-1"])

        hit = await cache.snapshot()  # TTL 命中
        self.assertEqual(len(calls), 1)
        self.assertFalse(hit.stale)

    async def test_loader_error_keeps_previous_snapshot_as_stale(self) -> None:
        clock = FakeClock()
        failing = {"on": False}

        async def loader() -> list[AdbDevice]:
            if failing["on"]:
                raise AdbError("adb-error", "adb went away")
            return [_device()]

        cache = AdbSnapshotCache(loader, ttl=0.0, clock=clock)
        await cache.snapshot()

        failing["on"] = True
        stale = await cache.snapshot()  # 过期旧值立即回去，失败的刷新在后台
        self.assertTrue(stale.stale)
        self.assertEqual([d.serial for d in stale.devices], ["emu-1"],
                         "旧设备列表不能因为一次失败就消失")

        failed = await cache.snapshot(refresh=True)  # 明确要求刷新：等它失败
        self.assertTrue(failed.stale, "刷新失败必须标 stale，而不是洗成正常")
        self.assertIsInstance(failed.error, AdbError)
        self.assertEqual(failed.error.kind, "adb-error")
        self.assertEqual([d.serial for d in failed.devices], ["emu-1"])

        failing["on"] = False
        recovered = await cache.snapshot(refresh=True)
        self.assertFalse(recovered.stale, "恢复后必须回到新鲜快照")
        self.assertIsNone(recovered.error)

    async def test_stale_answer_keeps_the_last_refresh_error(self) -> None:
        """后台刷新失败后，过期回答要带上失败原因——否则 GUI 只有旧列表、没有信号。"""
        failing = {"on": False}

        async def loader() -> list[AdbDevice]:
            if failing["on"]:
                raise AdbError("adb-timeout", "device offline")
            return [_device()]

        cache = AdbSnapshotCache(loader, ttl=0.0)
        await cache.snapshot()
        failing["on"] = True
        stale_started = await cache.snapshot()  # 过期旧值 + 后台失败刷新
        self.assertIsNone(stale_started.error, "这次刷新还没失败，不能先报错")
        for _ in range(2):
            await asyncio.sleep(0)  # 让后台刷新真的失败

        stale = await cache.snapshot()
        self.assertTrue(stale.stale)
        self.assertEqual([d.serial for d in stale.devices], ["emu-1"])
        self.assertIsInstance(stale.error, AdbError)
        self.assertEqual(stale.error.kind, "adb-timeout")

    async def test_error_without_snapshot_is_preserved(self) -> None:
        async def loader() -> list[AdbDevice]:
            raise AdbError("adb-not-found", "adb executable not found")

        cache = AdbSnapshotCache(loader, ttl=5.0)
        got = await cache.snapshot()

        self.assertIsNone(got.devices)
        self.assertFalse(got.stale, "从没成功过，就没有「旧」可复用")
        self.assertIsInstance(got.error, AdbError)
        self.assertEqual(got.error.kind, "adb-not-found")
        self.assertIn("not found", got.error.detail)

    async def test_blocking_loader_runs_off_the_event_loop(self) -> None:
        seen_threads: list[threading.Thread] = []

        def loader() -> list[AdbDevice]:  # 普通阻塞函数，模拟同步 subprocess
            seen_threads.append(threading.current_thread())
            time.sleep(0.08)
            return [_device()]

        ticks = 0

        async def ticker() -> None:
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        cache = AdbSnapshotCache(loader, ttl=5.0, deadline=2.0)
        beat = asyncio.ensure_future(ticker())
        got = await cache.snapshot()
        beat.cancel()

        self.assertEqual([d.serial for d in got.devices], ["emu-1"])
        self.assertTrue(seen_threads, "loader 必须真的被调用")
        self.assertIsNot(seen_threads[0], threading.main_thread(),
                         "阻塞 loader 必须移出事件循环（线程里跑）")
        self.assertGreaterEqual(ticks, 3,
                                "loader 阻塞期间事件循环必须还能跑别的协程")

    async def test_close_is_safe_and_settles(self) -> None:
        release = asyncio.Event()

        async def loader() -> list[AdbDevice]:
            await release.wait()
            return [_device()]

        cache = AdbSnapshotCache(loader, ttl=5.0, deadline=0.01)
        await cache.snapshot()
        cache.close()
        cache.close()  # 幂等
        release.set()
        await asyncio.sleep(0.01)


class ClosedCacheTests(unittest.IsolatedAsyncioTestCase):
    """v2.10 review P2：``close()`` 必须是**终态**，不许再起 loader。

    复现的缺陷：``close()`` 之后再拉一次（哪怕 ``ttl=0`` 或 ``refresh=True``）
    会重新 ``create_task(self._refresh(...))`` —— app 已经在关停，却又拉起一次
    ``adb devices``（close + refresh=True 时 loader 调用数 1 → 2）。
    """

    async def test_closed_cache_never_starts_another_loader(self) -> None:
        calls: list[int] = []

        async def loader() -> list[AdbDevice]:
            calls.append(1)
            return [_device()]

        cache = AdbSnapshotCache(loader, ttl=0.0)
        first = await cache.snapshot()
        self.assertFalse(first.stale)
        cache.close()

        after = await cache.snapshot()
        self.assertEqual(calls, [1], "close() 之后再拉一次不许再起 loader")
        self.assertEqual([d.serial for d in after.devices], ["emu-1"])
        self.assertTrue(after.stale, "关停后没有刷新，只能如实标 stale")
        self.assertIsInstance(after.error, SnapshotClosedError)

    async def test_closed_cache_ignores_explicit_refresh(self) -> None:
        calls: list[int] = []

        async def loader() -> list[AdbDevice]:
            calls.append(1)
            return [_device()]

        cache = AdbSnapshotCache(loader, ttl=5.0)
        await cache.snapshot()
        cache.close()
        refreshed = await cache.snapshot(refresh=True)
        self.assertEqual(calls, [1],
                         "refresh=True 也不许在 close() 之后拉起 loader")
        self.assertTrue(refreshed.stale)
        self.assertIsInstance(refreshed.error, SnapshotClosedError)

    async def test_closed_without_snapshot_reports_a_closed_error(self) -> None:
        calls: list[int] = []

        async def loader() -> list[AdbDevice]:
            calls.append(1)
            return [_device()]

        cache = AdbSnapshotCache(loader, ttl=5.0)
        cache.close()
        got = await cache.snapshot()

        self.assertEqual(calls, [], "从没拉过、已关闭：根本不许调用 loader")
        self.assertIsNone(got.devices)
        self.assertIsInstance(got.error, SnapshotClosedError)
        self.assertEqual(got.error.kind, "closed")

    async def test_close_cancels_and_consumes_the_inflight_refresh(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def loader() -> list[AdbDevice]:
            started.set()
            await release.wait()
            return [_device()]

        cache = AdbSnapshotCache(loader, ttl=5.0, deadline=0.05)
        timed_out = await asyncio.wait_for(cache.snapshot(), timeout=2.0)
        self.assertIsNone(timed_out.devices)  # 首次就超时，没有旧快照
        task = cache._inflight
        self.assertIsNotNone(task, "超时后刷新必须还在跑（不是被终止）")

        cache.close()
        for _ in range(5):
            await asyncio.sleep(0)
        self.assertTrue(task.done(), "close() 必须结束在飞的刷新")
        self.assertTrue(task.cancelled(), "在飞刷新应被取消，而不是继续跑")
        self.assertIsNone(cache._inflight)

        # 取消必须被消费：之后再有调用只能拿到明确的 closed 结果。
        got = await cache.snapshot()
        self.assertIsInstance(got.error, SnapshotClosedError)
        release.set()
        await asyncio.sleep(0.01)


class FailedRefreshVisibilityTests(unittest.IsolatedAsyncioTestCase):
    """v2.10 review P3：刷新失败后，TTL 快路径不许把失败洗成「新鲜且正常」。"""

    async def test_failed_refresh_marks_the_ttl_fast_path_stale(self) -> None:
        calls: list[int] = []
        failing = {"on": False}

        async def loader() -> list[AdbDevice]:
            calls.append(1)
            if failing["on"]:
                raise AdbError("adb-error", "adb went away")
            return [_device()]

        cache = AdbSnapshotCache(loader, ttl=5.0)
        await cache.snapshot()          # 第一次成功，age≈0

        failing["on"] = True
        failed = await cache.snapshot(refresh=True)   # 明确刷新 → 失败
        self.assertTrue(failed.stale)
        self.assertEqual(failed.error.kind, "adb-error")

        # age 仍 < ttl（失败不更新 at），下一个心跳会命中 TTL 快路径 ——
        # 但数据背后那次刷新是失败的，不许报「新鲜、无错」。
        fast = await cache.snapshot()
        self.assertTrue(fast.stale, "刷新失败后必须继续标 stale，直到下一次成功")
        self.assertIsInstance(fast.error, AdbError)
        self.assertEqual(fast.error.kind, "adb-error")
        self.assertEqual([d.serial for d in fast.devices], ["emu-1"])

        failing["on"] = False
        recovered = await cache.snapshot(refresh=True)
        self.assertFalse(recovered.stale, "成功刷新后 stale 必须清掉")
        self.assertIsNone(recovered.error)
        healthy = await cache.snapshot()
        self.assertFalse(healthy.stale)
        self.assertIsNone(healthy.error, "恢复后 TTL 快路径也不许再带旧错误")


class FakeAdbClient:
    """合成 adb 客户端：只记账，绝不起子进程、不碰真设备。"""

    def __init__(self, serials=("emu-1",), *, delay: float = 0.0,
                 error: BaseException | None = None) -> None:
        self.serials = list(serials)
        self.delay = delay
        self.error = error
        self.calls = 0
        self.adb_path = "adb-not-real"

    async def devices(self) -> list[AdbDevice]:
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return [AdbDevice(serial, "device", model="Pixel") for serial in self.serials]


class OverviewAdbSnapshotTests(unittest.IsolatedAsyncioTestCase):
    """走真实 ``make_desktop_app`` + aiohttp 测试客户端。"""

    async def asyncSetUp(self) -> None:
        _reset_port_cache()
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "relaydesk.db")
        self._clients: list[TestClient] = []

    async def asyncTearDown(self) -> None:
        for client in self._clients:
            await client.close()
        self.store.close()
        self._tmp.cleanup()
        _reset_port_cache()

    async def _start(self, adb_client) -> tuple[TestClient, object]:
        app, _publish = desktop_api.make_desktop_app(
            self.store, {"fingerprint": "fp-me", "alias": "me"},
            lambda *args: None, channel_port=28991, adb_client=adb_client)
        client = TestClient(TestServer(app))
        await client.start_server()
        self._clients.append(client)
        return client, app

    async def _overview(self, client: TestClient) -> dict:
        with mock.patch("flixcli.bindcheck.check_port", _port_ok):
            resp = await client.get("/api/overview")
            self.assertEqual(resp.status, 200, await resp.text())
            return await resp.json()

    async def test_overview_serves_one_cached_snapshot(self) -> None:
        fake = FakeAdbClient()
        client, _app = await self._start(fake)

        first = await self._overview(client)
        second = await self._overview(client)

        self.assertEqual(fake.calls, 1, "TTL 内的两次 overview 只许拉一次 adb")
        self.assertIs(first["adb"]["ok"], True)
        self.assertEqual(first["adb"]["devices"][0]["serial"], "emu-1")
        self.assertIn("authorized", first["adb"]["devices"][0],
                      "设备行必须还是适配器的 as_dict 形状")
        self.assertIs(first["adb"]["stale"], False)
        self.assertGreaterEqual(first["adb"]["age"], 0.0)
        self.assertNotIn("error", first["adb"])
        self.assertNotIn("error", second["adb"])

    async def test_disabled_adb_shape_is_unchanged(self) -> None:
        client, _app = await self._start(None)
        body = await self._overview(client)
        self.assertEqual(body["adb"],
                         {"ok": False, "error": "adb-disabled", "devices": []})

    async def test_first_adb_failure_is_not_disguised_as_success(self) -> None:
        fake = FakeAdbClient(error=AdbError("adb-error", "device offline"))
        client, _app = await self._start(fake)
        body = await self._overview(client)

        self.assertIs(body["adb"]["ok"], False)
        self.assertEqual(body["adb"]["error"], "adb-error")
        self.assertEqual(body["adb"]["detail"], "device offline")
        self.assertEqual(body["adb"]["devices"], [])

    async def test_timeout_without_snapshot_reports_timeout(self) -> None:
        fake = FakeAdbClient(delay=0.15)
        client, app = await self._start(fake)
        app[desktop_api.ADB_SNAPSHOT_KEY].deadline = 0.02

        body = await self._overview(client)
        self.assertIs(body["adb"]["ok"], False)
        self.assertEqual(body["adb"]["error"], "timeout")
        self.assertEqual(body["adb"]["devices"], [])

        await asyncio.sleep(0.3)  # 让那次刷新自己跑完
        recovered = await self._overview(client)
        self.assertEqual(fake.calls, 1,
                         "超时不许重启 loader：下一次请求加入并回填同一次刷新")
        self.assertIs(recovered["adb"]["ok"], True)
        self.assertEqual(recovered["adb"]["devices"][0]["serial"], "emu-1")

    async def test_slow_refresh_reuses_previous_rows_as_stale(self) -> None:
        fake = FakeAdbClient()
        client, app = await self._start(fake)
        await self._overview(client)

        cache = app[desktop_api.ADB_SNAPSHOT_KEY]
        fake.delay = 0.15
        cache.ttl = 0.0        # 强制过期（不用 sleep 等 TTL）
        cache.deadline = 0.02
        body = await self._overview(client)

        self.assertIs(body["adb"]["ok"], True, "旧快照仍可用：不许把设备列表洗空")
        self.assertIs(body["adb"]["stale"], True,
                      "过期快照必须立即回 stale，刷新在后台跑（不等 3 秒预算）")
        self.assertEqual(body["adb"]["devices"][0]["serial"], "emu-1")
        self.assertGreater(body["adb"]["age"], 0.0)

        await asyncio.sleep(0.3)  # 后台刷新完成
        cache.ttl = 5.0          # 恢复正常 TTL（前面是为了强制过期才置 0）
        refreshed = await self._overview(client)
        self.assertEqual(fake.calls, 2, "后台只刷新一次，完成后不许再拉")
        self.assertIs(refreshed["adb"]["stale"], False)

    async def test_caches_are_per_app(self) -> None:
        first_fake = FakeAdbClient(serials=("emu-1",))
        second_fake = FakeAdbClient(serials=("emu-2",))
        client_a, app_a = await self._start(first_fake)
        client_b, app_b = await self._start(second_fake)

        self.assertIsNot(app_a[desktop_api.ADB_SNAPSHOT_KEY], app_b[desktop_api.ADB_SNAPSHOT_KEY],
                         "快照必须 app 级：两个实例不许共享（多 app/多 loop 污染）")

        body_a = await self._overview(client_a)
        body_b = await self._overview(client_b)
        self.assertEqual(body_a["adb"]["devices"][0]["serial"], "emu-1")
        self.assertEqual(body_b["adb"]["devices"][0]["serial"], "emu-2")
        self.assertEqual((first_fake.calls, second_fake.calls), (1, 1))

    async def test_slow_adb_refresh_keeps_the_event_loop_responsive(self) -> None:
        fake = FakeAdbClient(delay=0.5)
        client, _app = await self._start(fake)

        overview = asyncio.ensure_future(self._overview(client))
        await asyncio.sleep(0.05)  # 让它进入 adb 等待

        started = time.monotonic()
        with mock.patch("flixcli.bindcheck.check_port", _port_ok):
            self_resp = await client.get("/api/self")
        elapsed = time.monotonic() - started
        self.assertEqual(self_resp.status, 200)
        self.assertFalse(overview.done(),
                         "adb 慢刷新期间 overview 还没回来是对的")
        self.assertLess(elapsed, 0.5,
                        "adb 刷新阻塞时事件循环必须还能处理别的请求")

        body = await overview
        self.assertIs(body["adb"]["ok"], True, await overview)
        self.assertEqual(body["adb"]["devices"][0]["serial"], "emu-1")


class _ObservedSlot(dict):
    """记录「写 at 的那一刻槽里是什么」的槽替身（F2 撕裂快照回归用）。"""

    def __init__(self, initial: dict, observations: list[dict]) -> None:
        super().__init__(initial)
        self._observations = observations

    def __setitem__(self, key, value) -> None:
        super().__setitem__(key, value)
        if key == "at":
            self._observations.append(dict(self))


class PortCacheRaceTests(unittest.IsolatedAsyncioTestCase):
    """v2.10 F2：端口快照回填必须是「一次原子更新」。

    旧实现 ``slot["at"], slot["value"] = time.monotonic(), value`` 先写 at 再写
    value：事件循环线程在这个窗口里读，就会拿到「新 at + 旧 value」——把上一次
    的结论冒充成刚测出来的结论（既不标 stale，也不会再刷新）。修法是把
    token 校验、撤登记、回填快照放进同一个锁内临界区，并且先 value 后 at。
    """

    PORT = 28991

    def setUp(self) -> None:
        desktop_api._PORT_STATE.clear()
        desktop_api._PORT_STATE.update({"at": 0.0, "value": None})

    def tearDown(self) -> None:
        desktop_api._PORT_STATE.clear()
        desktop_api._PORT_STATE.update({"at": 0.0, "value": None})

    async def test_slot_is_written_value_before_at(self) -> None:
        observations: list[dict] = []
        slot = _ObservedSlot({"at": 0.0, "value": {"state": "in_use_foreign"}},
                             observations)
        desktop_api._PORT_STATE.setdefault("ports", {})[self.PORT] = slot

        with mock.patch("flixcli.bindcheck.check_port", _port_ok):
            got = await desktop_api._device_port_state(self.PORT)

        self.assertEqual(got["state"], "ok")
        self.assertTrue(observations, "必须真的经过一次回填")
        self.assertEqual(observations[0]["value"], got,
                         "写 at 的那一刻 value 必须已是新结论；否则读者会看到"
                         "「新 at + 旧 value」")

    async def test_readers_never_see_a_torn_snapshot(self) -> None:
        """写者不停回填，读者拿到的 at/value 必须来自同一次写入。"""
        written: dict[int, float] = {}
        done = threading.Event()

        def writer() -> None:
            for gen in range(1, 2001):
                with desktop_api._PORT_LOCK:
                    slot = desktop_api._port_slot(self.PORT, 8891)
                    slot["value"] = {"gen": gen}
                    at = time.monotonic()
                    slot["at"] = at
                    written[gen] = at
            done.set()

        worker = threading.Thread(target=writer, daemon=True)
        switch = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)  # 逼出尽可能多的线程切换
        try:
            worker.start()
            while not done.is_set():
                at, value = desktop_api._read_port_slot(self.PORT, 8891)
                if value is None:
                    continue
                self.assertEqual(at, written[value["gen"]],
                                 "读到的 at 与 value 必须属于同一次写入（撕裂快照）")
        finally:
            if not done.is_set():
                worker.join(timeout=5)
            sys.setswitchinterval(switch)
        self.assertGreater(len(written), 0)


class OverviewPortStaleTests(unittest.IsolatedAsyncioTestCase):
    """v2.10 F6：有过期端口结论时 overview 先回 stale，不许等慢探测。"""

    PORT = 28991

    async def asyncSetUp(self) -> None:
        desktop_api._PORT_STATE.clear()
        desktop_api._PORT_STATE.update({"at": 0.0, "value": None})
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "relaydesk.db")
        app, _publish = desktop_api.make_desktop_app(
            self.store, {"fingerprint": "fp-me", "alias": "me"},
            lambda *args: None, channel_port=self.PORT)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        self.store.close()
        self._tmp.cleanup()
        desktop_api._PORT_STATE.clear()
        desktop_api._PORT_STATE.update({"at": 0.0, "value": None})

    async def test_expired_port_state_is_served_stale_without_waiting(self) -> None:
        previous = {"state": "in_use_foreign", "port": self.PORT,
                    "owner_pid": 4242, "owner_name": "evil.exe",
                    "degraded": True}
        desktop_api._PORT_STATE.setdefault("ports", {})[self.PORT] = {
            "at": time.monotonic() - 20.0, "value": dict(previous)}

        def slow_probe(port):
            time.sleep(0.4)
            return _port_ok(port)

        with mock.patch("flixcli.bindcheck.check_port", slow_probe):
            started = time.monotonic()
            resp = await self.client.get("/api/overview")
            elapsed = time.monotonic() - started
            body = await resp.json()

        self.assertEqual(resp.status, 200)
        self.assertLess(elapsed, 0.3,
                        "有过期结论时 overview 必须立即回 stale，不许等探测预算")
        dev = body["ports"]["device"]
        self.assertIs(dev.get("stale"), True)
        self.assertEqual(dev["state"], "in_use_foreign", "旧结论不许被洗成 ok")
        self.assertIs(dev["degraded"], True)

        # 后台那次探测必须自己跑完并回填（single-flight，不许被超时终止）。
        for _ in range(100):
            at, value = desktop_api._read_port_slot(self.PORT, 8891)
            if value and value.get("state") == "ok" and at:
                break
            await asyncio.sleep(0.02)
        else:
            self.fail("后台探测没有回填缓存")

        body2 = await (await self.client.get("/api/overview")).json()
        self.assertEqual(body2["ports"]["device"]["state"], "ok")
        self.assertNotIn("stale", body2["ports"]["device"])

    async def test_stale_answer_declares_the_refresh_is_pending(self) -> None:
        """过期但**没失败过**：说清楚「这是旧值、刷新在路上」，别让它看起来正常。"""
        desktop_api._PORT_STATE.setdefault("ports", {})[self.PORT] = {
            "at": time.monotonic() - 20.0, "value": _port_ok(self.PORT)}

        def slow_probe(port):
            time.sleep(0.4)
            return _port_ok(port)

        with mock.patch("flixcli.bindcheck.check_port", slow_probe):
            body = await (await self.client.get("/api/overview")).json()

        dev = body["ports"]["device"]
        self.assertIs(dev.get("stale"), True)
        self.assertEqual(dev.get("diagnostic"), "refresh-pending",
                         "过期且刷新在跑：必须显式声明 pending，而不是只剩 stale")
        self.assertIs(dev["degraded"], False,
                      "不能因为「数据旧」就把一个原本正常的状态降级占用")
        self.assertNotIn("probe_error", dev, "还没失败，不该凭空报错")

    async def test_failed_probe_is_visible_on_the_next_stale_answer(self) -> None:
        """过期 + 上次探测真的失败：stale 之外必须有 ``probe_error``，不能假绿。"""
        desktop_api._PORT_STATE.setdefault("ports", {})[self.PORT] = {
            "at": time.monotonic() - 20.0, "value": _port_ok(self.PORT)}

        def boom(port):
            raise RuntimeError("netstat exploded")

        with mock.patch("flixcli.bindcheck.check_port", boom):
            first = await (await self.client.get("/api/overview")).json()
            dev = first["ports"]["device"]
            # 第一次只是「旧值 + 刷新在跑」，失败还没发生。
            self.assertIs(dev.get("stale"), True)

            for _ in range(100):  # 等后台探测失败并记账
                if desktop_api._read_port_error(self.PORT) is not None:
                    break
                await asyncio.sleep(0.02)
            else:
                self.fail("失败的探测没有被记账")

            second = await (await self.client.get("/api/overview")).json()

        dev2 = second["ports"]["device"]
        self.assertIs(dev2.get("stale"), True)
        self.assertIn("probe_error", dev2,
                      "刷新一直失败时，只给 stale=True 会让 UI 看起来一切正常（假绿）")
        self.assertIn("RuntimeError", dev2["probe_error"])
        self.assertEqual(dev2["state"], "ok", "旧结论本身仍是最后一次真实结论")
        self.assertIs(dev2["degraded"], False,
                      "已有正常结论不因「诊断在坏」被一律降级占用")

    async def test_fresh_hit_still_reports_a_recorded_probe_failure(self) -> None:
        """TTL 未过期 ≠ 探测健康：失败记账还在时必须继续报 ``probe_error``。"""
        desktop_api._PORT_STATE.setdefault("ports", {})[self.PORT] = {
            "at": time.monotonic(), "value": _port_ok(self.PORT)}
        desktop_api._PORT_STATE.setdefault("errors", {})[self.PORT] = {
            "kind": "RuntimeError", "detail": "netstat exploded"}

        body = await (await self.client.get("/api/overview")).json()

        dev = body["ports"]["device"]
        self.assertNotIn("stale", dev, "TTL 内命中仍是新鲜数据")
        self.assertIn("probe_error", dev,
                      "缓存没过 TTL 但上次探测失败：不许当成一切正常")
        self.assertIn("RuntimeError", dev["probe_error"])
        self.assertIs(dev["degraded"], False,
                      "探测失败不改写已有结论的降级判定（那是 bindcheck 的结论）")

    async def test_probe_error_clears_after_a_successful_probe(self) -> None:
        desktop_api._PORT_STATE.setdefault("ports", {})[self.PORT] = {
            "at": time.monotonic() - 20.0, "value": _port_ok(self.PORT)}
        failures = {"left": 1}

        def flaky(port):
            if failures["left"]:
                failures["left"] -= 1
                raise RuntimeError("netstat exploded")
            return _port_ok(port)

        with mock.patch("flixcli.bindcheck.check_port", flaky):
            await self.client.get("/api/overview")
            for _ in range(100):
                if desktop_api._read_port_error(self.PORT) is not None:
                    break
                await asyncio.sleep(0.02)
            desktop_api._PORT_STATE.setdefault("ports", {})[self.PORT]["at"] = (
                time.monotonic() - 20.0)  # 再过期一次
            await self.client.get("/api/overview")
            for _ in range(100):
                at, value = desktop_api._read_port_slot(self.PORT, 8891)
                if value and value.get("state") == "ok" and at:
                    break
                await asyncio.sleep(0.02)

        dev = (await (await self.client.get("/api/overview")).json())["ports"]["device"]
        self.assertNotIn("probe_error", dev, "探测成功后必须清掉失败记账")
        self.assertEqual(dev["state"], "ok")


if __name__ == "__main__":
    unittest.main()
