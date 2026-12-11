"""Two-node HTTP integration + the desktop API media contract (v2.9).

The loopback WebRTC signaling test needs the optional ``[media]`` extra; the
desktop API half must run everywhere (它是排障入口，缺 aiortc 时更应该能看)。
"""
from __future__ import annotations

import asyncio
import contextlib
import sys
import tempfile
import unittest
from pathlib import Path

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from flixcli import model, secure_channel
from flixcli.config import Store
from flixcli.desktop_api import make_desktop_app
from flixcli.media_session import SessionManager
from flixcli.media_transport import MediaRuntime, available

# 两端共享的 HMAC 密钥（64 hex）。媒体请求现在**必须**带签名：配对 ≠ 授权，
# 而且来源 IP 不再是身份依据。
SECRET = "0123456789abcdef" * 4

# 契约字段（docs/media-v2.9.md）：桌面 API 必须原样返回这些键。
CONTRACT_INT_FIELDS = ("frames_sent", "frames_received", "bytes_sent",
                       "bytes_received", "started_at")

ME = "m" * 36
PEER = "p" * 36


def _signed(secret: str, path: str, body: bytes,
            fingerprint: str) -> dict[str, str]:
    return {**secure_channel.signature_headers(
                secret, method="POST", path=path, body=body,
                fingerprint=fingerprint),
            "Content-Type": "application/json"}


@contextlib.contextmanager
def _selector_loop():
    """Keep this loopback ICE test off the Windows Proactor event loop.

    With Proactor, a UDP ``sendto`` inside ``_loop_writing`` occasionally
    wedges in ``_overlapped.WSASendTo`` (4/8 runs on this host, 40 s+ stall).
    Selector is stable for aiortc and this test needs no asyncio subprocess.
    The daemon keeps the Proactor loop because remote-shell needs subprocess.
    """
    if sys.platform != "win32":
        yield
        return
    old = asyncio.get_event_loop_policy()
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        yield
    finally:
        asyncio.set_event_loop_policy(old)


@unittest.skipUnless(available(), "media extra not installed")
class MediaHttpTests(unittest.TestCase):
    def test_request_approve_and_authenticated_offer(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                a_fp, b_fp = "a" * 36, "b" * 36
                a_store = Store(Path(tmp) / "a.sqlite")
                b_store = Store(Path(tmp) / "b.sqlite")
                for store, peer, port in ((a_store, b_fp, 19492), (b_store, a_fp, 19491)):
                    store.upsert_device(peer, ip="127.0.0.1", port=port)
                    store.add_pair(peer, "0000")
                # 共享密钥（两端各持对方的）+ 接收方显式授予 screen（view 需要）。
                a_store.set_pair_secret(b_fp, SECRET)
                b_store.set_pair_secret(a_fp, SECRET)
                b_store.grant(a_fp, "screen")
                ma = SessionManager(a_fp, a_store.is_paired, lambda _fp: "127.0.0.1")
                mb = SessionManager(b_fp, b_store.is_paired, lambda _fp: "127.0.0.1")
                ra = MediaRuntime(ma, Path(tmp) / "frames-a")
                rb = MediaRuntime(mb, Path(tmp) / "frames-b")
                runners = []
                for store, ident, manager, runtime, port in (
                    (a_store, {"fingerprint": a_fp}, ma, ra, 19491),
                    (b_store, {"fingerprint": b_fp}, mb, rb, 19492),
                ):
                    app = make_app(store, ident, lambda *_: None,
                                   device_port=port, media_manager=manager,
                                   media_runtime=runtime)
                    runner = web.AppRunner(app)
                    await runner.setup()
                    await web.TCPSite(runner, "127.0.0.1", port).start()
                    runners.append(runner)
                try:
                    request = ma.request(b_fp, ["view"])
                    payload = {"action": "request", "from": a_fp,
                               "callId": request["callId"],
                               "capabilities": ["view"],
                               "publicKey": request["publicKey"]}
                    body = model.dumps(payload)
                    async with aiohttp.ClientSession() as client:
                        async with client.post("http://127.0.0.1:19492/webrtc/v1/session",
                                               data=body,
                                               headers=_signed(
                                                   SECRET, "/webrtc/v1/session",
                                                   body, a_fp)) as response:
                            detail = await response.text()
                            self.assertEqual(response.status, 200, detail)
                    decision = mb.approve(request["callId"], ["view"])
                    ma.accept_decision(request["callId"], decision["approved"],
                                       decision["publicKey"], decision["expiresAt"] / 1000)
                    offer_peer = ra.create(request["callId"])
                    offer_peer.add_control_channel()
                    offer = await offer_peer.offer()
                    envelope = ma.next_signal(request["callId"], "offer", offer)
                    async with aiohttp.ClientSession() as client:
                        async with client.post("http://127.0.0.1:19492/webrtc/v1/signal",
                                               json=envelope) as response:
                            body = await response.json()
                            self.assertEqual(response.status, 200, body)
                    answer = body["signal"]
                    ma.verify_signal(answer, source_ip="127.0.0.1")
                    await offer_peer.apply_answer(answer["payload"])
                    await asyncio.sleep(0.3)
                    self.assertIn(ma.require(request["callId"]).state,
                                  ("connecting", "active"))
                    await offer_peer.close()
                    await rb.get(request["callId"]).close()
                    await asyncio.sleep(0.05)
                finally:
                    for runner in runners:
                        await runner.cleanup()
                    await ma.close()
                    await mb.close()
                    a_store.close(); b_store.close()
        with _selector_loop():
            asyncio.run(asyncio.wait_for(run(), timeout=30))


class MediaSessionApiTests(unittest.IsolatedAsyncioTestCase):
    """GET /api/media/sessions 与 /api/media/sessions/<callId>（契约字段）。"""

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "relaydesk.db")
        self.clock = lambda: 1_700_000_000.0
        self.manager = SessionManager(ME, lambda fp: True,
                                      lambda fp: "127.0.0.1", self.clock,
                                      frame_timeout=0)
        app, _publish = make_desktop_app(
            self.store, {"fingerprint": ME, "alias": "me"}, lambda *args: None,
            media_manager=self.manager)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        await self.manager.close()
        self.store.close()
        self._tmp.cleanup()

    async def live_session(self, capabilities=("view",)):
        request = self.manager.request(PEER, list(capabilities), incoming=True,
                                       peer_public_key=SessionManager._new_key()[1])
        call_id = request["callId"]
        self.manager.approve(call_id, list(capabilities))
        self.manager.mark_media(call_id, "active", event="media-connected")
        self.manager.note_frame(call_id, "sent", 300)
        self.manager.note_frame(call_id, "received", 700)
        return call_id

    async def test_sessions_index_returns_contract_fields(self):
        call_id = await self.live_session()
        response = await self.client.get("/api/media/sessions")
        body = await response.json()
        self.assertEqual(response.status, 200, body)
        self.assertTrue(body["ok"])
        self.assertIn("audit", body)
        row = next(s for s in body["sessions"] if s["callId"] == call_id)
        for key in CONTRACT_INT_FIELDS:
            self.assertIn(key, row)
            self.assertIsInstance(row[key], int, key)
        self.assertEqual(row["frames_sent"], 1)
        self.assertEqual(row["bytes_sent"], 300)
        self.assertEqual(row["frames_received"], 1)
        self.assertEqual(row["bytes_received"], 700)
        self.assertEqual(row["started_at"], 1_700_000_000_000)
        self.assertIsNone(row["ended_at"])
        self.assertIsNone(row["last_error"])
        self.assertTrue(row["live"])
        # camelCase 镜像（JS 桌面端）
        self.assertEqual(row["framesSent"], row["frames_sent"])

    async def test_session_detail_reports_live_and_ended_state(self):
        call_id = await self.live_session(capabilities=("view", "control"))
        response = await self.client.get(f"/api/media/sessions/{call_id}")
        body = await response.json()
        self.assertEqual(response.status, 200, body)
        session = body["session"]
        self.assertEqual(session["callId"], call_id)
        self.assertEqual(session["state"], "active")
        self.assertTrue(session["live"])
        self.assertEqual(session["approved"], ["control", "view"])

        self.manager.revoke(call_id, "peer hangup")
        await self.manager.drain()
        response = await self.client.get(f"/api/media/sessions/{call_id}")
        ended = (await response.json())["session"]
        self.assertEqual(ended["state"], "closed")
        self.assertFalse(ended["live"])
        self.assertEqual(ended["last_error"], "peer-hangup")
        self.assertIsInstance(ended["ended_at"], int)
        self.assertEqual(ended["ended_at"], 1_700_000_000_000)

    async def test_unknown_call_id_is_404(self):
        response = await self.client.get(
            "/api/media/sessions/00000000-0000-4000-8000-000000000000")
        body = await response.json()
        self.assertEqual(response.status, 404, body)
        self.assertEqual(body["error"], "no-session")

    async def test_media_disabled_answers_503(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "no-media.db")
            try:
                app, _ = make_desktop_app(store, {"fingerprint": ME, "alias": "me"},
                                         lambda *args: None)
                client = TestClient(TestServer(app))
                await client.start_server()
                try:
                    index = await client.get("/api/media/sessions")
                    detail = await client.get(f"/api/media/sessions/{PEER}")
                finally:
                    await client.close()
            finally:
                store.close()
        self.assertEqual(index.status, 503)
        self.assertEqual(detail.status, 503)


if __name__ == "__main__":
    unittest.main()
