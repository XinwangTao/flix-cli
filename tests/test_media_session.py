"""Security, observability and teardown tests for approved LAN media sessions.

v2.9 关注点：
* 会话指标字段的类型与初值（docs/media-v2.9.md「字段契约」）；
* 四条清理路径 —— 对端 hangup / 无帧超时 / 能力中途撤销 / daemon 退出；
  每条都断言：活动注册表移除、会话任务取消、传输层句柄归还、无 pending-task 警告。
"""
from __future__ import annotations

import asyncio
import contextlib
import gc
import tempfile
import unittest
import warnings
from pathlib import Path

from flixcli.config import Store
from flixcli.media_session import (
    ACTIVE_TTL,
    DEFAULT_FRAME_TIMEOUT,
    FRAME_POLL_INTERVAL,
    MAX_HISTORY,
    SessionError,
    SessionManager,
)

A = "a" * 36
B = "b" * 36
IPS = {A: "10.0.0.1", B: "10.0.0.2"}
PAIRED = lambda fp: fp in IPS
LOOKUP = lambda fp: IPS.get(fp)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def public_key() -> str:
    """一把一次性 X25519 公钥（请求里携带，批准后用来派生 token）。"""
    return SessionManager._new_key()[1]


class FakePeer:
    """伪 transport：模拟 PeerMedia 的异步 close + 一条内部接收任务。"""

    def __init__(self):
        self.close_calls = 0
        self.worker = asyncio.create_task(asyncio.sleep(60))

    async def close(self):
        self.close_calls += 1
        self.worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.worker


class PendingTaskGuard:
    """捕获「任务泄漏」的两种信号：loop 异常处理器的 Task 警告 + RuntimeWarning。"""

    def __init__(self, testcase):
        self.testcase = testcase
        self.records: list[dict] = []
        self.caught = None
        self._cm = None

    async def __aenter__(self):
        loop = asyncio.get_running_loop()
        self._loop = loop
        self._old_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, ctx: self.records.append(ctx))
        self._cm = warnings.catch_warnings(record=True)
        self.caught = self._cm.__enter__()
        warnings.simplefilter("always")
        return self

    async def __aexit__(self, *exc_info):
        try:
            await asyncio.sleep(0)
            gc.collect()
            await asyncio.sleep(0)
            gc.collect()
        finally:
            self._cm.__exit__(*exc_info)
            self._loop.set_exception_handler(self._old_handler)
        if exc_info[0] is not None:
            return False
        messages = " ".join(str(r.get("message", "")) for r in self.records).lower()
        for needle in ("task was destroyed", "never retrieved",
                       "destroyed but it is pending"):
            self.testcase.assertNotIn(needle, messages,
                                      f"出现 pending-task 警告：{messages}")
        warned = " ".join(str(w.message) for w in self.caught).lower()
        for needle in ("never awaited", "never retrieved", "destroyed but it is pending"):
            self.testcase.assertNotIn(needle, warned, f"出现任务泄漏告警：{warned}")
        remaining = [t for t in asyncio.all_tasks()
                     if t is not asyncio.current_task()]
        self.testcase.assertEqual(remaining, [], "清理后仍有未结束的任务")
        return False


class _PairMixin:
    def build_pair(self):
        self.clock = Clock()
        self.ma = SessionManager(A, PAIRED, LOOKUP, self.clock)
        self.mb = SessionManager(B, PAIRED, LOOKUP, self.clock)

    def approved_pair(self):
        outgoing = self.ma.request(B, ["view", "control"])
        incoming = self.mb.request(A, ["view", "control"], incoming=True,
                                   call_id=outgoing["callId"], source_ip="10.0.0.1",
                                   peer_public_key=outgoing["publicKey"])
        decision = self.mb.approve(incoming["callId"], ["view", "control"])
        self.ma.accept_decision(outgoing["callId"], decision["approved"],
                                decision["publicKey"], decision["expiresAt"] / 1000)
        return outgoing["callId"]


class MediaSessionTests(_PairMixin, unittest.TestCase):
    def setUp(self):
        self.build_pair()

    def test_key_exchange_and_authenticated_signal(self):
        call_id = self.approved_pair()
        self.assertEqual(self.ma.require(call_id).token, self.mb.require(call_id).token)
        envelope = self.ma.sign(call_id, A, B, "offer", {"sdp": "x"}, 1)
        session = self.mb.verify_signal(envelope, source_ip="10.0.0.1")
        self.assertEqual(session.call_id, call_id)
        with self.assertRaisesRegex(SessionError, "replay"):
            self.mb.verify_signal(envelope, source_ip="10.0.0.1")

    def test_tamper_source_and_sequence_are_rejected(self):
        call_id = self.approved_pair()
        envelope = self.ma.sign(call_id, A, B, "offer", {"sdp": "x"}, 1)
        with self.assertRaisesRegex(SessionError, "source IP"):
            self.mb.verify_signal(envelope, source_ip="10.0.0.99")
        broken = dict(envelope)
        broken["payload"] = {"sdp": "tampered"}
        with self.assertRaisesRegex(SessionError, "bad-auth"):
            self.mb.verify_signal(broken, source_ip="10.0.0.1")

    def test_request_requires_pair_and_view(self):
        with self.assertRaisesRegex(SessionError, "paired"):
            self.ma.request("unknown", ["view"])
        with self.assertRaisesRegex(SessionError, "view is required"):
            self.ma.request(B, ["control"])

    def test_only_receiver_approves_requested_capabilities(self):
        outgoing = self.ma.request(B, ["view"])
        incoming = self.mb.request(A, ["view"], incoming=True,
                                   call_id=outgoing["callId"], source_ip="10.0.0.1",
                                   peer_public_key=outgoing["publicKey"])
        with self.assertRaisesRegex(SessionError, "requested"):
            self.mb.approve(incoming["callId"], ["view", "control"])
        with self.assertRaisesRegex(SessionError, "receiver"):
            self.ma.approve(outgoing["callId"], ["view"])

    def test_expiry_clears_active_token(self):
        call_id = self.approved_pair()
        self.clock.now += ACTIVE_TTL + 1
        self.assertEqual(self.ma.require(call_id).state, "expired")
        self.assertEqual(self.ma.require(call_id).token, "")

    def test_control_requires_active_and_approval(self):
        call_id = self.approved_pair()
        with self.assertRaisesRegex(SessionError, "control-not-approved"):
            self.mb.handle_control(call_id, {"v": 1, "seq": 1, "kind": "pointer",
                                             "x": 0.2, "y": 0.3})


class MediaMetricsContractTests(_PairMixin, unittest.TestCase):
    """字段契约：类型与初值（docs/media-v2.9.md「字段契约」）。"""

    CONTRACT = ("frames_sent", "frames_received", "bytes_sent",
                "bytes_received", "started_at", "ended_at", "last_error")

    def setUp(self):
        self.build_pair()

    def test_metric_types_and_initial_values(self):
        call_id = self.approved_pair()
        row = self.ma.describe(call_id)
        for key in self.CONTRACT:
            self.assertIn(key, row, f"契约字段缺失：{key}")
        for key in ("frames_sent", "frames_received", "bytes_sent", "bytes_received"):
            self.assertIsInstance(row[key], int, key)
            self.assertEqual(row[key], 0, key)
        self.assertIsInstance(row["started_at"], int)
        self.assertEqual(row["started_at"], 1_000_000)  # Clock 起点 1000.0s
        self.assertIsNone(row["ended_at"])
        self.assertIsNone(row["last_error"])
        self.assertIsInstance(row["live"], bool)
        self.assertTrue(row["live"])
        # camelCase 镜像同值（JS 桌面端沿用既有 callId/createdAt 风格）
        self.assertEqual(row["framesSent"], row["frames_sent"])
        self.assertEqual(row["bytesReceived"], row["bytes_received"])
        self.assertEqual(row["lastError"], row["last_error"])
        self.assertEqual(row["startedAt"], row["started_at"])
        self.assertEqual(row["endedAt"], row["ended_at"])

    def test_note_frame_accumulates_frames_and_bytes(self):
        call_id = self.approved_pair()
        self.ma.note_frame(call_id, "sent", 1024)
        self.ma.note_frame(call_id, "sent", "48")     # 字符串也吃
        self.ma.note_frame(call_id, "received", 2048)
        self.ma.note_frame(call_id, "received", -5)   # 负数钳到 0
        session = self.ma.require(call_id)
        self.assertEqual(session.frames_sent, 2)
        self.assertEqual(session.bytes_sent, 1072)
        self.assertEqual(session.frames_received, 2)
        self.assertEqual(session.bytes_received, 2048)
        self.assertEqual(session.last_frame_at, self.clock.now)
        row = self.ma.describe(call_id)
        self.assertEqual(row["frames_sent"], 2)
        self.assertEqual(row["bytes_received"], 2048)
        self.assertEqual(row["last_frame_at"], int(self.clock.now * 1000))

    def test_terminal_state_stamps_ended_at_and_last_error(self):
        call_id = self.approved_pair()
        self.clock.now += 2.5
        self.ma.revoke(call_id, "peer hangup")
        row = self.ma.describe(call_id)
        self.assertEqual(row["state"], "closed")
        self.assertIsInstance(row["ended_at"], int)
        self.assertEqual(row["ended_at"], 1_002_500)
        self.assertEqual(row["last_error"], "peer-hangup")
        self.assertFalse(row["live"])
        # 幂等：第二次 revoke 不改 ended_at、不覆盖 last_error
        self.ma.revoke(call_id, "revoked")
        again = self.ma.describe(call_id)
        self.assertEqual(again["ended_at"], row["ended_at"])
        self.assertEqual(again["last_error"], "peer-hangup")

    def test_audit_carries_error_and_counters(self):
        call_id = self.approved_pair()
        self.ma.note_frame(call_id, "received", 10)
        self.ma.revoke(call_id, "peer hangup")
        closed = [row for row in self.ma.audit if row["event"] == "closed"]
        self.assertTrue(closed)
        self.assertEqual(closed[-1]["callId"], call_id)
        self.assertEqual(closed[-1]["lastError"], "peer-hangup")
        self.assertEqual(closed[-1]["framesReceived"], 1)

    def test_live_registry_and_history_are_bounded(self):
        self.assertEqual(MAX_HISTORY, 50)
        for _ in range(MAX_HISTORY + 5):
            session = self.ma.request(B, ["view"], incoming=True,
                                       peer_public_key=public_key())
            self.ma.deny(session["callId"], "nope")
        self.assertEqual(self.ma.live, {})
        self.assertLessEqual(len(self.ma.sessions), MAX_HISTORY)
        # 全部是终态历史；活动会话已不在注册表里
        self.assertTrue(all(row["live"] is False for row in self.ma.list()))


class SessionTeardownTests(unittest.IsolatedAsyncioTestCase):
    """四条清理路径（① hangup ② 无帧超时 ③ 能力撤销 ④ daemon 退出）。"""

    async def asyncSetUp(self):
        self.clock = Clock()
        self.manager = SessionManager(A, PAIRED, LOOKUP, self.clock,
                                      frame_timeout=0)  # 默认关看门狗，逐条精确控制
        self.events: list[dict] = []
        self.manager.on_event(self.events.append)

    async def asyncTearDown(self):
        await self.manager.close()
        gc.collect()
        await asyncio.sleep(0)

    async def live_session(self, manager=None, caps=("view",), peer=B):
        manager = manager or self.manager
        request = manager.request(peer, list(caps), incoming=True,
                                  peer_public_key=public_key())
        call_id = request["callId"]
        manager.approve(call_id, list(caps))
        handle = FakePeer()
        manager.media[call_id] = handle
        manager.mark_media(call_id, "active", event="media-connected")
        return call_id, handle

    def assert_torn_down(self, manager, call_id, handle, state, error):
        self.assertNotIn(call_id, manager.live, "活动注册表没移除")
        session = manager.sessions[call_id]
        self.assertEqual(session.state, state)
        self.assertEqual(session.last_error, error)
        self.assertIsInstance(session.ended_at, int)
        self.assertEqual(session.token, "")
        self.assertEqual(manager.media, {}, "传输层句柄没归还")
        self.assertEqual(handle.close_calls, 1, "伪 transport 没被关一次")
        self.assertTrue(handle.worker.cancelled(), "传输层内部任务没取消")
        self.assertFalse(manager._tasks.get(call_id), "会话任务表没清空")

    # ① 对端 hangup：server.py 的 hangup 信号就是 revoke(id, "peer hangup")

    async def test_peer_hangup_releases_session_and_handle(self):
        call_id, handle = await self.live_session()
        async with PendingTaskGuard(self):
            self.manager.revoke(call_id, "peer hangup")
            await self.manager.drain()
            self.assert_torn_down(self.manager, call_id, handle, "closed",
                                  "peer-hangup")
        self.assertTrue(any(e["event"] == "closed" for e in self.events))

    async def test_hangup_helper_awaits_teardown(self):
        call_id, handle = await self.live_session()
        async with PendingTaskGuard(self):
            await self.manager.hangup(call_id)
            self.assert_torn_down(self.manager, call_id, handle, "closed",
                                  "peer-hangup")

    # ② 无帧超时：阈值可配，默认 15s；触发后 revoke 且 last_error=frame-timeout

    def test_frame_timeout_defaults_are_sane(self):
        self.assertEqual(DEFAULT_FRAME_TIMEOUT, 15.0)
        self.assertGreater(FRAME_POLL_INTERVAL, 0)
        self.assertEqual(SessionManager(A, PAIRED).frame_timeout,
                         DEFAULT_FRAME_TIMEOUT)

    async def test_no_frame_timeout_tears_down_with_frame_timeout_error(self):
        manager = SessionManager(A, PAIRED, LOOKUP, self.clock, frame_timeout=2.0)
        self.addAsyncCleanup(manager.close)
        call_id, handle = await self.live_session(manager)
        clock_before = self.clock.now
        self.clock.now += 3.0
        async with PendingTaskGuard(self):
            ended = manager.enforce(call_id)
            await manager.drain()
            self.assertEqual(ended, [call_id])
            self.assert_torn_down(manager, call_id, handle, "closed",
                                  "frame-timeout")
            self.assertGreater(self.clock.now - clock_before, 2.0)

    async def test_frames_reset_the_no_frame_timer(self):
        manager = SessionManager(A, PAIRED, LOOKUP, self.clock, frame_timeout=2.0)
        self.addAsyncCleanup(manager.close)
        call_id, _handle = await self.live_session(manager)
        for _ in range(4):
            self.clock.now += 1.0
            manager.note_frame(call_id, "received", 16)
            self.assertEqual(manager.enforce(call_id), [])
            self.assertIn(call_id, manager.live)

    async def test_watchdog_fires_without_any_test_driving(self):
        manager = SessionManager(A, PAIRED, LOOKUP, frame_timeout=0.05,
                                 frame_poll=0.01)
        self.addAsyncCleanup(manager.close)
        call_id, handle = await self.live_session(manager)
        async with PendingTaskGuard(self):
            for _ in range(100):
                if call_id not in manager.live:
                    break
                await asyncio.sleep(0.01)
            self.assertNotIn(call_id, manager.live, "看门狗没有自动触发")
            await manager.drain()
            self.assert_torn_down(manager, call_id, handle, "closed",
                                  "frame-timeout")

    async def test_frame_timeout_zero_disables_the_watchdog(self):
        manager = SessionManager(A, PAIRED, LOOKUP, self.clock, frame_timeout=0)
        self.addAsyncCleanup(manager.close)
        call_id, _handle = await self.live_session(manager)
        self.clock.now += 10_000
        self.assertEqual(manager.enforce(call_id), [])
        self.assertIn(call_id, manager.live)

    # ③ capability 中途撤销：403 语义不变，同时掐断会话并归还资源

    async def test_capability_revoked_mid_call_is_torn_down(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "grant.db")
            try:
                store.upsert_device(B, ip="10.0.0.2")
                store.add_pair(B, "0000")
                self.assertTrue(store.grant(B, "screen"))
                manager = SessionManager(A, store.is_paired, LOOKUP, self.clock,
                                          store.has_grant, frame_timeout=0)
                self.addAsyncCleanup(manager.close)
                call_id, handle = await self.live_session(manager)
                self.assertTrue(store.revoke_grant(B, "screen"))
                async with PendingTaskGuard(self):
                    ended = manager.enforce()
                    await manager.drain()
                    self.assertEqual(ended, [call_id])
                    self.assert_torn_down(manager, call_id, handle, "closed",
                                          "capability-revoked")
            finally:
                store.close()

    async def test_control_event_after_revoke_is_403_and_tears_down(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "grant.db")
            try:
                store.upsert_device(B, ip="10.0.0.2")
                store.add_pair(B, "0000")
                store.grant(B, "screen")
                store.grant(B, "control")
                manager = SessionManager(A, store.is_paired, LOOKUP, self.clock,
                                          store.has_grant, frame_timeout=0)
                self.addAsyncCleanup(manager.close)
                call_id, handle = await self.live_session(
                    manager, caps=("view", "control"))
                store.revoke_grant(B, "control")
                async with PendingTaskGuard(self):
                    with self.assertRaises(SessionError) as raised:
                        manager.handle_control(call_id, {"v": 1, "seq": 1,
                                                         "kind": "pointer",
                                                         "x": 0.2, "y": 0.3})
                    self.assertEqual(raised.exception.kind,
                                     "capability-not-granted")
                    await manager.drain()
                    self.assert_torn_down(manager, call_id, handle, "closed",
                                          "capability-revoked")
            finally:
                store.close()

    # ④ daemon 退出 / SessionManager.close()

    async def test_manager_close_releases_everything(self):
        first, first_handle = await self.live_session()
        second, second_handle = await self.live_session(caps=("view", "control"))
        pending = self.manager.request(B, ["view"], incoming=True,
                                       peer_public_key=public_key())
        self.assertEqual(len(self.manager.live), 3)
        async with PendingTaskGuard(self):
            await self.manager.close()
            self.assertEqual(self.manager.live, {})
            self.assertEqual(self.manager.media, {})
            self.assertEqual(self.manager.sessions, {})
            self.assertEqual(self.manager._tasks, {})
            self.assertEqual(self.manager._watchdogs, {})
            self.assertTrue(self.manager.closed)
            self.assertTrue(first_handle.worker.cancelled())
            self.assertTrue(second_handle.worker.cancelled())
            self.assertEqual(first_handle.close_calls, 1)
            self.assertEqual(second_handle.close_calls, 1)
            for call_id in (first, second, pending["callId"]):
                self.assertNotIn(call_id, self.manager.live)
            with self.assertRaises(SessionError) as raised:
                self.manager.request(B, ["view"], incoming=True,
                                     peer_public_key=public_key())
            self.assertEqual(raised.exception.kind, "manager-closed")
        errors = [row["lastError"] for row in self.manager.audit
                  if row["event"] == "closed"]
        self.assertIn("daemon-shutdown", errors)

    async def test_close_cancels_running_watchdog(self):
        manager = SessionManager(A, PAIRED, LOOKUP, frame_timeout=30.0,
                                 frame_poll=0.01)
        call_id, _handle = await self.live_session(manager)
        self.assertIn(call_id, manager._watchdogs)
        watchdog = manager._watchdogs[call_id]
        async with PendingTaskGuard(self):
            await manager.close()
            self.assertTrue(watchdog.done(), "看门狗任务没被取消")
            self.assertEqual(manager._watchdogs, {})


if __name__ == "__main__":
    unittest.main()
