"""Auto-join / one-tap pairing tests (2026-11-17).

Covers the three pieces that make manual IP entry unnecessary:
  * active LAN scan (`scan_lan`) proves identity via /ping_v2
  * the pair gate holds a code-less ask until the operator decides
  * the desktop API exposes pending asks and can approve them

v2.8.0：入站 ``askPairDevice`` 在私有网段 + 开关默认开时**零交互直配**，
不再经过 pair gate；gate 仍是「非私有来源 / 开关关闭」时的兜底路径
（见 LatePairApprovalTests，用例名沿用旧契约、断言已按新契约改写）。
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from flixcli import desktop_api, model, pairgate
from flixcli.config import Store
from flixcli.discovery import scan_lan
from flixcli.pairgate import PairGate


def _recorded_ip(store, fingerprint: str) -> str:
    row = store.con.execute(
        "SELECT COALESCE(ip,'') FROM persistence_devices WHERE fingerprint=?",
        (fingerprint,)).fetchone()
    return row[0] if row else ""


class PairGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_approval_resolves_the_waiter(self):
        gate = PairGate(timeout=1.0)
        task = asyncio.create_task(gate.ask("fp-a", {"ip": "10.0.0.9"}))
        for _ in range(20):
            await asyncio.sleep(0.01)
            if gate.pending():
                break
        self.assertEqual(gate.pending()[0]["fingerprint"], "fp-a")
        self.assertTrue(gate.approve("fp-a", True))
        self.assertIs(await task, True)

    async def test_rejection_and_timeout_are_false(self):
        gate = PairGate(timeout=1.0)
        task = asyncio.create_task(gate.ask("fp-b", {}))
        await asyncio.sleep(0.01)
        self.assertTrue(gate.approve("fp-b", False))
        self.assertIs(await task, False)

        gate = PairGate(timeout=0.05)
        self.assertIs(await gate.ask("fp-c", {}), False)

    async def test_unknown_fingerprint_cannot_be_approved(self):
        gate = PairGate(timeout=0.05)
        self.assertFalse(gate.approve("nobody", True))


class ScanTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        peer = {"alias": "phone", "fingerprint": "peer-fp",
                "deviceModel": "Android", "deviceType": "tablet",
                "os": "android"}

        async def ping(request: web.Request) -> web.Response:
            payload = await request.json()
            modal = payload.get("deviceModal") or {}
            own = model.device_modal(peer, 8891, from_=modal.get("from", ""))
            return web.Response(
                text=json.dumps(json.dumps(own, separators=(",", ":")),
                                separators=(",", ":")),
                content_type="text/plain")

        app = web.Application()
        app.router.add_post("/ping_v2", ping)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await self.site.start()
        self.port = self.site._server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        await self.runner.cleanup()

    async def test_scan_finds_peer_and_filters_self(self):
        seen = []
        ident = {"fingerprint": "me-fp", "alias": "me"}
        found = await scan_lan(seen.append, ident, device_port=18991,
                               ports=(self.port,), hosts=["127.0.0.1"])
        self.assertEqual([d["fingerprint"] for d in found], ["peer-fp"])
        self.assertEqual(found[0]["ip"], "127.0.0.1")
        self.assertEqual([d["fingerprint"] for d in seen], ["peer-fp"])

    async def test_scan_skips_own_fingerprint(self):
        seen = []
        ident = {"fingerprint": "peer-fp", "alias": "me"}
        found = await scan_lan(seen.append, ident, ports=(self.port,),
                               hosts=["127.0.0.1"])
        self.assertEqual(found, [])
        self.assertEqual(seen, [])


class PendingPairApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "db.sqlite")
        self.ident = {"fingerprint": "me-fp", "alias": "me"}

        async def fake_scan():
            return [{"fingerprint": "scan-fp", "alias": "SCAN",
                     "ip": "192.0.2.7", "port": 8891}]

        app, _publish = desktop_api.make_desktop_app(
            self.store, self.ident, lambda *args: None, scan_fn=fake_scan)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.store.close()
        self._tmp.cleanup()

    async def test_overview_lists_pending_and_approve_resolves(self):
        gate = pairgate.GATE
        task = asyncio.create_task(gate.ask("pending-fp", {"ip": "10.0.0.3"}))
        for _ in range(20):
            await asyncio.sleep(0.01)
            if gate.pending():
                break
        resp = await self.client.get("/api/overview")
        body = await resp.json()
        self.assertIn("pendingPairs", body)
        self.assertEqual(body["pendingPairs"][0]["fingerprint"], "pending-fp")
        resp = await self.client.post(
            "/api/pair/approve", json={"fingerprint": "pending-fp", "accept": True})
        self.assertEqual(resp.status, 200)
        self.assertIs(await task, True)

    async def test_scan_endpoint_returns_found(self):
        resp = await self.client.post("/api/discover/scan", json={})
        body = await resp.json()
        self.assertEqual(resp.status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["found"][0]["fingerprint"], "scan-fp")

    async def test_approve_unknown_is_404(self):
        resp = await self.client.post(
            "/api/pair/approve", json={"fingerprint": "nobody", "accept": True})
        self.assertEqual(resp.status, 404)


if __name__ == "__main__":
    unittest.main()


class FirstContactTests(unittest.IsolatedAsyncioTestCase):
    """A discovered, unpaired peer (the official app) gets one prompt."""

    async def asyncSetUp(self):
        from flixcli.server import make_app
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "db.sqlite")
        self.ident = {"fingerprint": "me-fp", "alias": "me"}
        self.store.upsert_device("official-fp", alias="OPPO", port=8891,
                                 version=132, ip="127.0.0.1", os_name="android")
        self.store.con.commit()
        self.gate = PairGate(timeout=1.0)
        self.app = make_app(self.store, self.ident, lambda *_: None,
                            pair_gate=self.gate)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.store.close()
        self._tmp.cleanup()

    def _bubble(self):
        return {"id": "b-1", "from": "official-fp", "to": "me-fp", "type": 0,
                "time": 1, "groupId": "", "content": "hello"}

    async def test_first_message_prompts_then_pairs(self):
        """v2.9.0 P0-2：未配对首触**不再静默丢弃**，但仍不算配对。

        官方桌面端没有任何「接受配对」入口，旧实现的 403 让用户的消息凭空
        消失（官方那侧还显示「已发送」）。现在：来源已在设备表同一地址上 →
        文本落库并标记 unverified、回 `200 received bubble`、**照样**发配对
        提示；信任升级仍然只能由配对批准完成（下面的 gate.approve）。
        """
        async def fake_ping(*args, **kwargs):
            return {"fingerprint": "official-fp"}

        with mock.patch("flixcli.channel.ping_v2", fake_ping):
            resp = await self.client.post("/bubble", json=self._bubble())
            self.assertEqual(resp.status, 200)
            self.assertEqual(await resp.text(), "received bubble")
            # 消息留下来了，但发送方**没有**因此变成已配对。
            self.assertFalse(self.store.is_paired("official-fp"))
            self.assertEqual([b["id"] for b in self.store.bubbles()], ["b-1"])
            for _ in range(50):
                await asyncio.sleep(0.01)
                if self.gate.pending():
                    break
            self.assertEqual([p["fingerprint"] for p in self.gate.pending()],
                             ["official-fp"])
            self.assertTrue(self.gate.approve("official-fp", True))
            for _ in range(50):
                await asyncio.sleep(0.01)
                if self.store.is_paired("official-fp"):
                    break
            self.assertTrue(self.store.is_paired("official-fp"))
        resp = await self.client.post("/bubble", json=self._bubble())
        self.assertEqual(resp.status, 200)
        self.assertEqual(await resp.text(), "received bubble")

    async def test_forged_sender_never_prompts(self):
        bubble = self._bubble()
        bubble["from"] = "not-discovered"
        resp = await self.client.post("/bubble", json=bubble)
        self.assertEqual(resp.status, 403)
        await asyncio.sleep(0.05)
        self.assertEqual(self.gate.pending(), [])


class LatePairApprovalTests(unittest.IsolatedAsyncioTestCase):
    """v2.8.0：私有网段直配不再有「迟到批准」；公网来源仍走 pair_gate。"""

    async def asyncSetUp(self):
        from flixcli.server import make_app
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "db.sqlite")
        # 固定本机配对码，"0000" 一定是错码。
        self.store.set_pref("device_pair_key", "4321")
        self.ident = {"fingerprint": "me-fp", "alias": "me"}
        self.store.upsert_device("late-fp", alias="phone", port=8899,
                                 version=1, ip="127.0.0.1", os_name="android")
        self.store.con.commit()
        # 默认开关全开：私有网段入站直配生效；公网来源才回落到 gate。
        self.gate = PairGate(timeout=2.0, fast_timeout=0.05)
        self.app = make_app(self.store, self.ident, lambda *_: None,
                            pair_gate=self.gate)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.store.close()
        self._tmp.cleanup()

    async def test_late_approval_confirms_peer(self):
        """v2.8.0 契约：局域网私有网段零交互配对（官方不校验配对码），
        安全边界改由 capability_grants 承担。

        旧断言：错码 → 先回 301，操作员「迟到批准」后再用
        confirmPairDevice 通知对端（codes[0] 是 confirmPairDevice）。
        新断言：来源 127.0.0.1 属私有网段 + 开关默认开 → 请求内直接配对并回
        ``{0: success}``；没有「迟到批准」这回事：pair_gate 未打开、
        confirmPairDevice 回执也不再补发（应答本身已是对端的成功凭据）。
        风险边界：同网段可冒充身份，所以配对只授予 message。

        （用例名沿用旧契约；断言已按 v2.8.0 改写。）
        """
        posts = []

        async def fake_post(ip, intent, port=8891, timeout=8.0):
            posts.append((ip, port, intent))
            return "{0: success}"

        body = {"action": "askPairDevice", "deviceId": "late-fp",
                "extra": {"verifyDevice": "me-fp", "verifyCode": "0000"}}
        with mock.patch("flixcli.channel.post_intent", fake_post):
            r = await self.client.post("/intent", json=body)
            text = await r.text()
        self.assertEqual(r.status, 200)
        self.assertEqual(text, "{0: success}")
        self.assertTrue(self.store.is_paired("late-fp"))
        self.assertFalse(self.gate.is_pending("late-fp"),
                         "私有网段直配不得打开 pair_gate")
        self.assertEqual(posts, [],
                         "直配成功即应答，无需事后 confirmPairDevice")
        self.assertEqual(self.store.grants("late-fp"), ["message"])

    async def test_late_approval_resolves_current_port(self):
        """v2.8.0 契约：局域网私有网段零交互配对（官方不校验配对码），
        安全边界改由 capability_grants 承担。

        旧断言：迟到的批准要先用该 peer 的 ping modal 解析它当前端口，再发
        confirmPairDevice（codes[0][1] == 19001）。
        新断言：私有网段直配不经过迟到批准，也就不需要「解析当前端口」——
        配对按**来源地址**记录，不 ping、不补发 confirm。这钉住一个边界：
        直配的信任来自来源网段，不来自对端自报的端口/指纹。

        （用例名沿用旧契约；断言已按 v2.8.0 改写。）
        """
        self.store.upsert_device("late2-fp", alias="phone2", port=8899,
                                 version=1, ip="127.0.0.1", os_name="android")
        self.store.con.commit()
        pings = []
        posts = []

        async def fake_ping(ip, ident, port=8891, device_port=8891, timeout=6.0,
                            from_="manual"):
            pings.append((ip, port))
            return {"fingerprint": "late2-fp", "port": 19001}

        async def fake_post(ip, intent, port=8891, timeout=8.0):
            posts.append((ip, port, intent))
            return "{0: success}"

        body = {"action": "askPairDevice", "deviceId": "late2-fp",
                "extra": {"verifyDevice": "me-fp", "verifyCode": "0000"}}
        with mock.patch("flixcli.channel.ping_v2", fake_ping), \
                mock.patch("flixcli.channel.post_intent", fake_post):
            r = await self.client.post("/intent", json=body)
            text = await r.text()
        self.assertEqual(text, "{0: success}")
        self.assertTrue(self.store.is_paired("late2-fp"))
        self.assertEqual(pings, [],
                         "直配不解析对端端口：身份来自来源网段")
        self.assertEqual(posts, [], "直配不补发 confirmPairDevice")
        self.assertEqual(_recorded_ip(self.store, "late2-fp"), "127.0.0.1")

    async def test_public_source_still_uses_the_gate(self):
        """v2.8.0 契约：公网来源不享受局域网零交互配对，仍走 pair_gate。

        aiohttp 测试客户端只能从 127.0.0.1 发起，所以这里把**来源分类**函数
        打桩成「公网」（只替换 ``_is_private_remote`` 的判定，handler 其余分支
        全部走真实实现）。公网 + 错码 + 不带 extra.auto → 必须 301 + 挂起等
        操作员，绝不直配；操作员拒绝后仍不配对。
        """
        body = {"action": "askPairDevice", "deviceId": "late-fp",
                "extra": {"verifyDevice": "me-fp", "verifyCode": "0000"}}
        with mock.patch("flixcli.server._is_private_remote", lambda *_: False):
            r = await self.client.post("/intent", json=body)
            text = await r.text()
        self.assertEqual(r.status, 200)
        self.assertIn("301", text)
        for _ in range(50):
            await asyncio.sleep(0.01)
            if self.gate.is_pending("late-fp"):
                break
        self.assertTrue(self.gate.is_pending("late-fp"),
                        "公网来源必须挂起等操作员")
        self.assertEqual([p["fingerprint"] for p in self.gate.pending()],
                         ["late-fp"])
        self.assertFalse(self.store.is_paired("late-fp"))
        self.assertTrue(self.gate.approve("late-fp", False))
        await asyncio.sleep(0.02)
        self.assertFalse(self.store.is_paired("late-fp"))
