"""Transport-level tests: frame accounting, teardown and the aiortc fallback.

Loopback WebRTC offer/answer needs the optional ``[media]`` extra; the metric,
cleanup and degradation contracts must hold with or without it (v2.9).
"""
from __future__ import annotations

import asyncio
import contextlib
import sys
import tempfile
import types
import unittest
from pathlib import Path

from flixcli.media_session import SessionError, SessionManager
from flixcli.media_transport import (
    MediaRuntime,
    PeerMedia,
    available,
    frame_bytes,
)

A = "a" * 36
B = "b" * 36
IPS = {A: "127.0.0.1", B: "127.0.0.1"}
PAIRED = lambda fp: fp in IPS


@contextlib.contextmanager
def _selector_loop():
    # See tests/test_media_http.py: Proactor's UDP sendto wedges on this host.
    if sys.platform != "win32":
        yield
        return
    old = asyncio.get_event_loop_policy()
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        yield
    finally:
        asyncio.set_event_loop_policy(old)


def live_session(manager, peer=B):
    """一个已批准、已 active 的会话（不创建真 PeerConnection）。"""
    request = manager.request(peer, ["view"], incoming=True,
                              peer_public_key=SessionManager._new_key()[1])
    call_id = request["callId"]
    manager.approve(call_id, ["view"])
    manager.mark_media(call_id, "active", event="media-connected")
    return call_id


class FrameBytesTests(unittest.TestCase):
    def test_planes_are_summed(self):
        frame = types.SimpleNamespace(
            planes=[types.SimpleNamespace(buffer_size=10),
                    types.SimpleNamespace(buffer_size=6)])
        self.assertEqual(frame_bytes(frame), 16)

    def test_falls_back_to_i420_size(self):
        frame = types.SimpleNamespace(width=8, height=4)
        self.assertEqual(frame_bytes(frame), 48)

    def test_garbage_is_zero_not_an_exception(self):
        self.assertEqual(frame_bytes(object()), 0)
        self.assertEqual(frame_bytes(types.SimpleNamespace(width="?", height=4)), 0)
        self.assertEqual(frame_bytes(types.SimpleNamespace(
            planes=[types.SimpleNamespace(buffer_size="?")],
            width=0, height=0)), 0)


class FakeTrack:
    """track.recv() 吐出预置帧，然后按 aiortc 关闭时的行为抛异常。"""

    def __init__(self, frames):
        self.frames = list(frames)

    async def recv(self):
        if self.frames:
            return self.frames.pop(0)
        raise RuntimeError("track closed")


class ReceiveLoopMetricTests(unittest.IsolatedAsyncioTestCase):
    async def test_received_frames_are_counted_on_the_session(self):
        manager = SessionManager(A, PAIRED, IPS.__getitem__, frame_timeout=0)
        self.addAsyncCleanup(manager.close)
        call_id = live_session(manager)
        subscriber = types.SimpleNamespace(manager=manager, call_id=call_id,
                                           frame_callback=None)
        track = FakeTrack([types.SimpleNamespace(width=4, height=2),
                           types.SimpleNamespace(width=4, height=2)])
        await PeerMedia._receive_video(subscriber, track)
        row = manager.describe(call_id)
        self.assertEqual(row["frames_received"], 2)
        self.assertEqual(row["bytes_received"], 2 * 12)  # 4x2 I420 = 12 字节
        self.assertIsNotNone(row["last_frame_at"])

    async def test_frames_after_teardown_are_ignored(self):
        manager = SessionManager(A, PAIRED, IPS.__getitem__, frame_timeout=0)
        self.addAsyncCleanup(manager.close)
        call_id = live_session(manager)
        manager.revoke(call_id, "peer hangup")
        manager.note_frame(call_id, "received", 24)
        self.assertEqual(manager.describe(call_id)["frames_received"], 0)


class MediaRuntimeDegradationTests(unittest.IsolatedAsyncioTestCase):
    async def test_runtime_create_reports_media_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = SessionManager(A, PAIRED, IPS.__getitem__, frame_timeout=0)
            self.addAsyncCleanup(manager.close)
            runtime = MediaRuntime(manager, Path(tmp) / "frames")
            self.assertIs(manager.media_runtime, runtime)
            call_id = live_session(manager)
            if available():
                peer = runtime.create(call_id)
                self.assertIn(call_id, runtime.peers)
                self.assertIs(manager.media[call_id], peer)
                await runtime.close()
                self.assertEqual(runtime.peers, {})
                self.assertEqual(manager.media, {})
                self.assertIsNone(manager.media_runtime)
            else:
                with self.assertRaises(SessionError) as raised:
                    runtime.create(call_id)
                self.assertEqual(raised.exception.kind, "media-unavailable")
                self.assertEqual(manager.media, {})

    async def test_session_end_forgets_the_runtime_peer(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = SessionManager(A, PAIRED, IPS.__getitem__, frame_timeout=0)
            self.addAsyncCleanup(manager.close)
            runtime = MediaRuntime(manager, Path(tmp) / "frames")
            call_id = live_session(manager)

            class FakeHandle:
                closed = 0

                async def close(self):
                    FakeHandle.closed += 1

            handle = FakeHandle()
            runtime.peers[call_id] = handle
            manager.media[call_id] = handle
            await manager.aclose(call_id, "peer hangup", error="peer-hangup")
            self.assertEqual(runtime.peers, {}, "runtime 索引没跟着会话清")
            self.assertEqual(manager.media, {})
            self.assertEqual(handle.closed, 1)


class MediaTransportTests(unittest.TestCase):
    @unittest.skipUnless(available(), "media extra not installed")
    def test_loopback_offer_answer_signaling(self):
        async def run():
            clock = lambda: 1000.0
            ma = SessionManager(A, PAIRED, IPS.__getitem__, clock, frame_timeout=5.0)
            mb = SessionManager(B, PAIRED, IPS.__getitem__, clock, frame_timeout=5.0)
            request = ma.request(B, ["view"])
            incoming = mb.request(A, ["view"], incoming=True,
                                  call_id=request["callId"], source_ip="127.0.0.1",
                                  peer_public_key=request["publicKey"])
            decision = mb.approve(incoming["callId"], ["view"])
            ma.accept_decision(request["callId"], decision["approved"],
                               decision["publicKey"], decision["expiresAt"] / 1000)
            offer_peer = PeerMedia(request["callId"], ma)
            answer_peer = PeerMedia(request["callId"], mb)
            offer_peer.add_control_channel()
            offer = await offer_peer.offer()
            answer = await answer_peer.answer(offer, share_screen=False)
            await offer_peer.apply_answer(answer)
            self.assertIn("a=ice-ufrag:", offer["sdp"])
            self.assertIn("a=ice-ufrag:", answer["sdp"])
            await asyncio.sleep(0.2)
            # close 幂等：重复关闭不能抛，也不能留下任务
            await offer_peer.close()
            await offer_peer.close()
            await answer_peer.close()
            await ma.close()
            await mb.close()
            self.assertEqual(ma.live, {})
            self.assertEqual(ma.media, {})
            self.assertEqual(mb.live, {})
            self.assertEqual(mb.media, {})
        with _selector_loop():
            asyncio.run(asyncio.wait_for(run(), timeout=30))


if __name__ == "__main__":
    unittest.main()
