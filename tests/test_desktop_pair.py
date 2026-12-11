"""POST /api/pair — desktop-initiated pairing over the real aiohttp app."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from flixcli import channel, desktop_api
from flixcli.config import Store

PEER = "fp-peer-tablet"


class PairApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "relaydesk.db")
        self.store.upsert_device(PEER, alias="TABLET", device_model="Android",
                                 port=8891, version=1, ip="10.0.0.2", os_name="android")
        self.store.con.commit()
        self.ident = {"fingerprint": "fp-me", "alias": "me"}
        app, self.publish = desktop_api.make_desktop_app(
            self.store, self.ident, lambda *args: None)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.calls = []

    async def asyncTearDown(self):
        await self.client.close()
        self.store.close()
        self._tmp.cleanup()

    async def test_success_adds_pair_row(self):
        async def fake_pair(ip, my_fp, peer_fp, code, port=8891, timeout=6.0,
                            action="askPairDevice"):
            self.calls.append((ip, my_fp, peer_fp, port))
            return 0, "{0: success}"

        with mock.patch.object(channel, "pair_device", fake_pair):
            resp = await self.client.post("/api/pair", json={"to": PEER})
            body = await resp.json()
        self.assertEqual(resp.status, 200, body)
        self.assertTrue(body["paired"])
        self.assertEqual(body["peer"], PEER)
        self.assertEqual(self.calls, [("10.0.0.2", "fp-me", PEER, 8891)])
        self.assertTrue(self.store.is_paired(PEER))

    async def test_rejected_reply_is_not_a_pair(self):
        async def fake_pair(*args, **kwargs):
            return 302, "{302: device not match}"

        with mock.patch.object(channel, "pair_device", fake_pair):
            resp = await self.client.post("/api/pair", json={"to": PEER})
            body = await resp.json()
        self.assertEqual(resp.status, 400, body)
        self.assertFalse(body["ok"])
        self.assertEqual(body["replyCode"], 302)
        self.assertFalse(self.store.is_paired(PEER))

    async def test_unknown_device_is_404(self):
        resp = await self.client.post("/api/pair", json={"to": "nope-nope"})
        self.assertEqual(resp.status, 404)

    async def test_pair_repushes_groups_the_peer_belongs_to(self):
        from flixcli import groupchat
        self.store.create_group("g-1", "研发群")
        self.store.add_group_member("g-1", "fp-me")
        self.store.add_group_member("g-1", PEER)
        sent = []

        async def fake_pair(*args, **kwargs):
            return 0, "{0: success}"

        async def fake_post(ip, intent, port=8891, timeout=8.0):
            sent.append((ip, intent))
            return "{0: success}"

        with mock.patch.object(channel, "pair_device", fake_pair), \
                mock.patch.object(groupchat, "post_intent", fake_post):
            resp = await self.client.post("/api/pair", json={"to": PEER})
            body = await resp.json()
        self.assertEqual(resp.status, 200, body)
        syncs = [i for _ip, i in sent if i.get("action") == "rdGroupSync"]
        self.assertEqual(len(syncs), 1, sent)
        self.assertEqual(syncs[0]["extra"]["groupId"], "g-1")
        self.assertIn(PEER, syncs[0]["extra"]["members"])


class DesktopContractTests(unittest.IsolatedAsyncioTestCase):
    """v2.9.0 G6/G7/G8：与官方 2.4.0+127 `/api/*` 契约对齐（只做加法）。

    每条都用「旧调用方式仍然可用 + 新形状存在 + 守卫仍然拦得住」三段式钉住，
    因为这一层是**无认证的回环 API**：放宽字段可以，放宽守卫不行。
    """

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "relaydesk.db")
        self.store.upsert_device(PEER, alias="TABLET", device_model="Android",
                                 port=8891, version=1, ip="10.0.0.2",
                                 os_name="android")
        self.store.con.commit()
        self.ident = {"fingerprint": "fp-me", "alias": "me"}
        self.sent: list[tuple[str, str]] = []

        async def send_text(to: str, text: str) -> dict:
            self.sent.append((to, text))
            return {"ok": True, "to": to}

        app, self.publish = desktop_api.make_desktop_app(
            self.store, self.ident, send_text, channel_port=28991)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.store.close()
        self._tmp.cleanup()

    async def test_devices_rows_carry_the_official_keys(self):
        resp = await self.client.get("/api/devices")
        self.assertEqual(resp.status, 200)
        row = (await resp.json())[0]
        # 官方契约（baseline §2.2 #20）
        for key in ("id", "alias", "deviceModel", "deviceType", "ip", "port",
                    "online", "paired"):
            self.assertIn(key, row, f"缺官方字段 {key}")
        self.assertEqual(row["id"], PEER)
        self.assertFalse(row["paired"])
        # 旧字段一个都不许丢（向后兼容）
        for key in ("fingerprint", "version", "os", "seenAt"):
            self.assertIn(key, row, f"旧字段 {key} 被删了")

    async def test_send_text_accepts_deviceId_and_to(self):
        resp = await self.client.post("/api/send-text",
                                      json={"deviceId": PEER, "text": "hi"})
        self.assertEqual(resp.status, 200, await resp.text())
        resp = await self.client.post("/api/send-text",
                                      json={"to": PEER, "text": "hello"})
        self.assertEqual(resp.status, 200, await resp.text())
        self.assertEqual(self.sent, [(PEER, "hi"), (PEER, "hello")])
        # 坏参数仍然 400（不收窄也不放宽）
        bad = await self.client.post("/api/send-text", json={"text": "x"})
        self.assertEqual(bad.status, 400)

    async def test_send_files_accepts_deviceId(self):
        src = Path(self._tmp.name) / "a.txt"
        src.write_bytes(b"x")
        seen: list[str] = []

        async def fake_send_file(ip, path, *, from_fp, to_fp, port=8891,
                                 timeout=600.0):
            seen.append(to_fp)
            return {"ok": True, "id": "bid", "name": "a.txt", "size": 1,
                    "to": to_fp}

        with mock.patch("flixcli.files.send_file", fake_send_file):
            resp = await self.client.post(
                "/api/send-files", json={"deviceId": PEER, "paths": [str(src)]})
        self.assertEqual(resp.status, 200, await resp.text())
        self.assertEqual(seen, [PEER])

    async def test_options_preflight_is_204_with_loopback_cors(self):
        resp = await self.client.options(
            "/api/self", headers={"Origin": "http://127.0.0.1:8892"})
        self.assertEqual(resp.status, 204)
        self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"),
                         "http://127.0.0.1:8892")
        self.assertIn("POST", resp.headers.get("Access-Control-Allow-Methods", ""))
        self.assertNotEqual(resp.headers.get("Access-Control-Allow-Origin"), "*")

    async def test_foreign_origin_is_still_forbidden(self):
        # 守卫没有被削弱：非回环 Origin 在 GET / OPTIONS 上都必须 403。
        for method in ("get", "options"):
            resp = await getattr(self.client, method)(
                "/api/self", headers={"Origin": "https://evil.example"})
            self.assertEqual(resp.status, 403, f"{method} 放过了外来源 Origin")
            self.assertNotIn("Access-Control-Allow-Origin", resp.headers)

    async def test_mutations_still_require_json(self):
        resp = await self.client.post(
            "/api/send-text", data="to=fp-me&text=x",
            headers={"Content-Type": "text/plain"})
        self.assertEqual(resp.status, 415)


    async def test_bubbles_expose_the_trust_level(self):
        """v2.9.0 P0-2：`/api/bubbles` 必须把 trust 透出去，未验证来源可区分。"""
        self.store.upsert_device(PEER, alias="TABLET", ip="127.0.0.1",
                                 port=8891)
        self.store.add_text_bubble("b-in", PEER, "fp-me", "hi", 1, "")
        self.store.add_text_bubble("b-unknown", "fp-nobody", "fp-me", "x", 2, "")
        self.store.con.commit()
        resp = await self.client.get("/api/bubbles")
        self.assertEqual(resp.status, 200)
        rows = {row["id"]: row for row in await resp.json()}
        self.assertEqual(rows["b-in"]["trust"], "unverified")
        self.assertEqual(rows["b-unknown"]["trust"], "unknown")
        # 配对后同一行升级为 paired（派生值，不落库）
        self.store.add_pair(PEER, "0000")
        resp = await self.client.get("/api/bubbles")
        rows = {row["id"]: row for row in await resp.json()}
        self.assertEqual(rows["b-in"]["trust"], "paired")


class AliasPersistenceTests(unittest.TestCase):
    """v2.9.0 G5：`--alias` 写回 store，独立进程自报的也是这个名字。"""

    def test_alias_is_persisted_without_touching_the_fingerprint(self):
        from flixcli.cli import _persist_alias
        from flixcli.config import load_or_create_identity

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict("os.environ", {"APPDATA": tmp}):
            store = Store(Path(tmp) / "relaydesk.db")
            try:
                before = load_or_create_identity(store)
                after = _persist_alias(store, "RD-PROBE-29")
                self.assertEqual(after["alias"], "RD-PROBE-29")
                self.assertEqual(after["fingerprint"], before["fingerprint"],
                                 "改别名不得改身份")
                # 另一个进程（重新 load）看到的也是新名字
                self.assertEqual(load_or_create_identity(store)["alias"],
                                 "RD-PROBE-29")
                # 空别名不改动任何东西
                self.assertEqual(_persist_alias(store, "  ")["alias"],
                                 "RD-PROBE-29")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
