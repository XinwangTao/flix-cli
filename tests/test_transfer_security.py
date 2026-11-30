"""Regression tests for authenticated, bounded file receiving."""
from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from aiohttp import ClientSession, web

from flixcli import model, server
from flixcli.config import Store
from flixcli.model import BUBBLE_FILE, BUBBLE_TEXT
from flixcli.server import make_app


class TransferSecurityTests(unittest.TestCase):
    def test_unpaired_and_source_mismatch_cannot_upload(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                store = Store(root / "db.sqlite")
                store.set_pref("saveDir", str(root / "downloads"))
                ident = {"fingerprint": "self", "alias": "test", "deviceModel": "Windows"}
                app = make_app(store, ident, lambda *_: None)
                runner = web.AppRunner(app); await runner.setup()
                await web.TCPSite(runner, "127.0.0.1", 19591).start()
                try:
                    rid = str(uuid.uuid4())
                    bubble = {"id": rid, "from": "attacker", "to": "self", "type": BUBBLE_FILE,
                              "time": 1, "groupId": "", "content": {"state": 2,
                              "meta": {"resourceId": rid, "name": "evil.bin", "size": 4,
                                       "mimeType": "application/octet-stream"},
                              "waitingForAccept": True}}
                    async with ClientSession() as client:
                        # Hardening: an unpaired sender cannot even register a
                        # file bubble now (it used to be stored for later).
                        r = await client.post("http://127.0.0.1:19591/bubble", json=bubble)
                        self.assertEqual(r.status, 403)
                        r = await client.post("http://127.0.0.1:19591/file",
                                              params={"share_id": rid, "file_name": "evil.bin"},
                                              data=b"evil")
                        self.assertNotEqual(r.status, 200)
                    self.assertFalse((root / "downloads" / "evil.bin").exists())
                finally:
                    await runner.cleanup(); store.close()
        asyncio.run(run())

    def test_paired_transfer_requires_exact_size_and_never_overwrites(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp); downloads = root / "downloads"; downloads.mkdir()
                store = Store(root / "db.sqlite")
                store.set_pref("saveDir", str(downloads)); store.set_pref("max_receive_bytes", 32)
                sender = "sender"; ident = {"fingerprint": "self", "alias": "test", "deviceModel": "Windows"}
                store.upsert_device(sender, ip="127.0.0.1", port=19592); store.add_pair(sender, "0000")
                app = make_app(store, ident, lambda *_: None)
                runner = web.AppRunner(app); await runner.setup()
                await web.TCPSite(runner, "127.0.0.1", 19592).start()
                try:
                    for rid, declared, body in ((str(uuid.uuid4()), 4, b"12345"),
                                                 (str(uuid.uuid4()), 4, b"123")):
                        bubble = {"id": rid, "from": sender, "to": "self", "type": BUBBLE_FILE,
                                  "time": 1, "groupId": "", "content": {"state": 2,
                                  "meta": {"resourceId": rid, "name": "safe.bin", "size": declared,
                                           "mimeType": "application/octet-stream"},
                                  "waitingForAccept": True}}
                        async with ClientSession() as client:
                            r = await client.post("http://127.0.0.1:19592/bubble", json=bubble)
                            self.assertEqual(r.status, 200)
                            r = await client.post("http://127.0.0.1:19592/file",
                                                  params={"share_id": rid, "file_name": "safe.bin"}, data=body)
                            self.assertNotEqual(r.status, 200)
                    target = downloads / "safe.bin"; target.write_bytes(b"original")
                    rid = str(uuid.uuid4())
                    bubble = {"id": rid, "from": sender, "to": "self", "type": BUBBLE_FILE,
                              "time": 1, "groupId": "", "content": {"state": 2,
                              "meta": {"resourceId": rid, "name": "safe.bin", "size": 4,
                                       "mimeType": "application/octet-stream"},
                              "waitingForAccept": True}}
                    async with ClientSession() as client:
                        await client.post("http://127.0.0.1:19592/bubble", json=bubble)
                        r = await client.post("http://127.0.0.1:19592/file",
                                              params={"share_id": rid, "file_name": "safe.bin"}, data=b"new!")
                        # 2026-11-24 联调结论：这里回 409 会让官方端整单
                        # upload-failed（手机只显示"发送失败"），而"再发一次同名
                        # 图片"是完全正常的操作，所以改为改名落盘。
                        self.assertEqual(r.status, 200)
                        self.assertEqual(target.read_bytes(), b"original")
                        landed = downloads / "safe (1).bin"
                        self.assertTrue(landed.exists(), "collision did not land beside the original")
                        self.assertEqual(landed.read_bytes(), b"new!")
                        # 但同一个 share_id 重复上传仍然要拒绝（已提交）。
                        r = await client.post("http://127.0.0.1:19592/file",
                                              params={"share_id": rid, "file_name": "safe.bin"}, data=b"new!")
                        self.assertEqual(r.status, 409)
                finally:
                    await runner.cleanup(); store.close()
        asyncio.run(run())

    def test_unique_destination_numbering(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = root / "photo.jpg"
            first.write_bytes(b"a")
            self.assertEqual(server._unique_destination(str(first)),
                             str(root / "photo (1).jpg"))
            (root / "photo (1).jpg").write_bytes(b"b")
            self.assertEqual(server._unique_destination(str(first)),
                             str(root / "photo (2).jpg"))
            # 没有扩展名 / 多个点都要保持原样拼接
            dotless = root / "README"
            dotless.write_bytes(b"c")
            self.assertEqual(server._unique_destination(str(dotless)),
                             str(root / "README (1)"))
            multi = root / "archive.tar.gz"
            multi.write_bytes(b"d")
            self.assertEqual(server._unique_destination(str(multi)),
                             str(root / "archive.tar (1).gz"))


class AddressDriftHealTests(unittest.TestCase):
    """地址漂移自愈：/file 的身份证明从「来源 IP 相等」换成「ping_v2 自报指纹」。

    真实现场（手机 logcat）：`file: rid=... remote=127.0.0.1`，而桌面设备表里存
    的还是 `192.168.137.1` → 旧代码 403 `source mismatch`，命令行侧只看到
    upload-failed，完全看不出这是地址漂移。修复后：已配对 + 气泡记录存在的前提
    不变，只有对端在来源地址上自报同一个 fingerprint 才改写地址并继续。
    """

    SENDER = "d8c6383e-65a9-48d8-82b2-82afc57b0fde"
    STALE_IP = "192.168.137.1"
    STORED_PORT = 19593

    def setUp(self):
        server._address_heal_marks.clear()
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.downloads = root / "downloads"
        self.downloads.mkdir()
        self.store = Store(root / "db.sqlite")
        self.store.set_pref("saveDir", str(self.downloads))
        self.store.upsert_device(self.SENDER, alias="PHONE", ip=self.STALE_IP,
                                 port=self.STORED_PORT)
        self.store.add_pair(self.SENDER, "0000")
        self.ident = {"fingerprint": "self", "alias": "test",
                      "deviceModel": "Windows"}
        self._runner = None

    def tearDown(self):
        server._address_heal_marks.clear()
        self.store.close()
        self._tmp.cleanup()

    def _arm_pending_file(self, rid: str, name: str = "photo.bin",
                          size: int = 4) -> None:
        """登记一条待落盘的 file 气泡（不走 /bubble：那条路由按来源 IP 拒绝）。"""
        self.store.con.execute(
            "INSERT INTO bubble_entities (id, from_device, to_device, type, time)"
            " VALUES (?,?,?,?,?)", (rid, self.SENDER, "self", 3, 1))
        self.store.con.execute(
            "INSERT INTO file_contents (id, group_id, resource_id, name, mime_type,"
            " name_with_suffix, size, path, state, progress, width, height,"
            " waiting_for_accept) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (rid, "", rid, name, "application/octet-stream", name, size,
             None, 2, 0.0, 0, 0, 1))
        self.store.con.commit()

    async def _post_file(self, rid: str, body: bytes,
                         name: str = "photo.bin"):
        app = make_app(self.store, self.ident, lambda *_: None)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        self._runner = runner
        port = runner.addresses[0][1]
        async with ClientSession() as client:
            return await client.post(
                f"http://127.0.0.1:{port}/file",
                params={"share_id": rid, "file_name": name}, data=body)

    def _sender_ip(self) -> str:
        row = self.store.con.execute(
            "SELECT COALESCE(ip,'') FROM persistence_devices WHERE fingerprint=?",
            (self.SENDER,)).fetchone()
        return row[0] if row else ""

    def _run_case(self, fake_ping):
        """发起一次漂移来源的上传，返回 (status, text) 并在结束后清理服务。"""

        async def run():
            rid = str(uuid.uuid4())
            self._arm_pending_file(rid)
            try:
                with patch("flixcli.channel.ping_v2", fake_ping):
                    response = await self._post_file(rid, b"data")
                    return response.status, await response.text()
            finally:
                if self._runner is not None:
                    await self._runner.cleanup()

        return asyncio.run(run())

    def test_proven_fingerprint_moves_the_address_and_accepts_the_upload(self):
        calls = []

        async def fake_ping(ip, ident, **kwargs):
            calls.append((ip, kwargs.get("port")))
            return {"fingerprint": self.SENDER, "port": kwargs.get("port")}

        status, text = self._run_case(fake_ping)
        self.assertEqual(status, 200, text)
        self.assertEqual((self.downloads / "photo.bin").read_bytes(), b"data")
        self.assertEqual(self._sender_ip(), "127.0.0.1")
        self.assertTrue(calls, "heal must prove the fingerprint by ping_v2")

    def test_wrong_fingerprint_keeps_403_but_explains_why(self):
        async def fake_ping(ip, ident, **kwargs):
            return {"fingerprint": "attacker", "port": kwargs.get("port")}

        status, detail = self._run_case(fake_ping)
        self.assertEqual(status, 403)
        self.assertIn(f"expected={self.STALE_IP}", detail)
        self.assertIn("remote=127.0.0.1", detail)
        self.assertIn("fingerprint", detail)
        self.assertEqual(self._sender_ip(), self.STALE_IP)
        self.assertFalse((self.downloads / "photo.bin").exists())

    def test_unreachable_source_keeps_403_and_says_nobody_answered(self):
        async def fake_ping(ip, ident, **kwargs):
            raise OSError("unreachable")

        status, detail = self._run_case(fake_ping)
        self.assertEqual(status, 403)
        self.assertIn("no ping_v2 answer", detail)
        self.assertEqual(self._sender_ip(), self.STALE_IP)

    def test_heal_is_rate_limited_per_fingerprint(self):
        calls = []

        async def fake_ping(ip, ident, **kwargs):
            calls.append(ip)
            return {"fingerprint": self.SENDER, "port": kwargs.get("port")}

        now = time.monotonic()
        server._address_heal_marks[self.SENDER] = [now, now, now]
        status, detail = self._run_case(fake_ping)
        self.assertEqual(status, 403)
        self.assertIn("limit", detail)
        self.assertEqual(calls, [], "over the limit no probe may be sent")
        self.assertEqual(self._sender_ip(), self.STALE_IP)


class EntryPointAddressDriftTests(unittest.TestCase):
    """入口路由的地址漂移自愈：/bubble、/intent（剪贴板/rdShell/群同步）同一套。

    真实现场：手机经 USB 回环（源 IP=127.0.0.1）向桌面发**第一帧气泡**，桌面设备
    表里记的却是 192.168.137.1。旧代码只在 /file 阶段自愈，入口这帧先被
    `_trusted_sender` 403，手机端直接 sendfile failed —— 文件阶段永远到不了。
    """

    SENDER = "4c4ca286-65a9-48d8-82b2-82afc57b0fde"
    STALE_IP = "192.168.137.1"
    STORED_PORT = 18991

    def setUp(self):
        server._address_heal_marks.clear()
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        (root / "downloads").mkdir()
        self.store = Store(root / "db.sqlite")
        self.store.set_pref("saveDir", str(root / "downloads"))
        self.store.upsert_device(self.SENDER, alias="PHONE", ip=self.STALE_IP,
                                 port=self.STORED_PORT)
        self.store.add_pair(self.SENDER, "0000")
        self.ident = {"fingerprint": "self", "alias": "test",
                      "deviceModel": "Windows"}
        self.clipboard: list[str] = []
        self._runner = None

    def tearDown(self):
        server._address_heal_marks.clear()
        self.store.close()
        self._tmp.cleanup()

    async def _clipboard_setter(self, text: str) -> None:
        self.clipboard.append(text)

    def _sender_ip(self) -> str:
        row = self.store.con.execute(
            "SELECT COALESCE(ip,'') FROM persistence_devices WHERE fingerprint=?",
            (self.SENDER,)).fetchone()
        return row[0] if row else ""

    def _bubble(self) -> dict:
        return {"id": str(uuid.uuid4()), "from": self.SENDER, "to": "self",
                "type": BUBBLE_TEXT, "time": 1, "groupId": "",
                "content": "hello from a drifted address"}

    def _run(self, scenario):
        """起一台临时接收器，把 (client, base_url) 交给 scenario。"""

        async def run():
            app = make_app(self.store, self.ident, lambda *_: None,
                           clipboard_setter=self._clipboard_setter)
            runner = web.AppRunner(app)
            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", 0).start()
            self._runner = runner
            base = f"http://127.0.0.1:{runner.addresses[0][1]}"
            try:
                async with ClientSession() as client:
                    return await scenario(client, base)
            finally:
                await runner.cleanup()

        return asyncio.run(run())

    def _matching_ping(self, calls: list) -> callable:
        async def fake_ping(ip, ident, **kwargs):
            calls.append((ip, kwargs.get("port")))
            return {"fingerprint": self.SENDER, "port": kwargs.get("port")}
        return fake_ping

    def test_bubble_heals_a_drifted_source_before_accepting_it(self):
        calls = []

        async def scenario(client, base):
            with patch("flixcli.channel.ping_v2", self._matching_ping(calls)):
                response = await client.post(f"{base}/bubble", json=self._bubble())
                return response.status, await response.text()

        status, text = self._run(scenario)
        self.assertEqual(status, 200, text)
        self.assertEqual(text, "received bubble")
        self.assertEqual(self._sender_ip(), "127.0.0.1")
        self.assertEqual(len(self.store.bubbles()), 1)
        self.assertTrue(calls, "the entry gate must prove the fingerprint first")

    def test_bubble_wrong_fingerprint_is_rejected_with_a_diagnosable_detail(self):
        async def fake_ping(ip, ident, **kwargs):
            return {"fingerprint": "attacker", "port": kwargs.get("port")}

        async def scenario(client, base):
            with patch("flixcli.channel.ping_v2", fake_ping):
                response = await client.post(f"{base}/bubble", json=self._bubble())
                return response.status, await response.text()

        status, detail = self._run(scenario)
        self.assertEqual(status, 403)
        self.assertIn(f"expected={self.STALE_IP}", detail)
        self.assertIn("remote=127.0.0.1", detail)
        self.assertIn("fingerprint", detail)
        self.assertEqual(self._sender_ip(), self.STALE_IP)
        self.assertEqual(self.store.bubbles(), [])

    def test_bubble_unreachable_source_is_rejected(self):
        async def fake_ping(ip, ident, **kwargs):
            raise OSError("connection refused")

        async def scenario(client, base):
            with patch("flixcli.channel.ping_v2", fake_ping):
                response = await client.post(f"{base}/bubble", json=self._bubble())
                return response.status, await response.text()

        status, detail = self._run(scenario)
        self.assertEqual(status, 403)
        self.assertIn("no ping_v2 answer", detail)
        self.assertEqual(self._sender_ip(), self.STALE_IP)
        self.assertEqual(self.store.bubbles(), [])

    def test_matching_address_never_pings_the_peer(self):
        # 热路径：地址一致时零网络开销（/bubble 每条消息都走这里）。
        self.store.con.execute(
            "UPDATE persistence_devices SET ip='127.0.0.1' WHERE fingerprint=?",
            (self.SENDER,))
        self.store.con.commit()

        async def forbidden_ping(ip, ident, **kwargs):
            raise AssertionError("a matched address must not be probed")

        async def scenario(client, base):
            with patch("flixcli.channel.ping_v2", forbidden_ping):
                response = await client.post(f"{base}/bubble", json=self._bubble())
                return response.status

        self.assertEqual(self._run(scenario), 200)
        self.assertEqual(len(self.store.bubbles()), 1)

    def test_rd_shell_intent_entry_heals_too(self):
        calls = []

        async def scenario(client, base):
            intent = model.shell_intent(self.SENDER, "self", "sid-drift",
                                        "echo healed", 10)
            with patch("flixcli.channel.ping_v2", self._matching_ping(calls)):
                response = await client.post(f"{base}/intent", json=intent)
                return response.status, await response.json()

        status, body = self._run(scenario)
        self.assertEqual(status, 200, body)
        self.assertIn("healed", body.get("stdout", ""))
        self.assertEqual(self._sender_ip(), "127.0.0.1")
        self.assertTrue(calls)

    def test_clipboard_intent_entry_heals_too(self):
        calls = []

        async def scenario(client, base):
            intent = {"action": model.ACTION_CLIPBOARD, "deviceId": self.SENDER,
                      "extra": {"text": json.dumps({"text": "drifted clipboard"})}}
            with patch("flixcli.channel.ping_v2", self._matching_ping(calls)):
                response = await client.post(f"{base}/intent", json=intent)
                return response.status, await response.text()

        status, text = self._run(scenario)
        self.assertEqual(status, 200, text)
        self.assertEqual(self.clipboard, ["drifted clipboard"])
        self.assertEqual(self._sender_ip(), "127.0.0.1")
        self.assertTrue(calls)

    def test_group_sync_entry_heals_too(self):
        calls = []

        async def scenario(client, base):
            intent = model.group_sync_intent(
                self.SENDER, "11111111-1111-4111-8111-111111111111", "研发群",
                [self.SENDER, "self"], 1)
            with patch("flixcli.channel.ping_v2", self._matching_ping(calls)):
                response = await client.post(f"{base}/intent", json=intent)
                return response.status, await response.text()

        status, text = self._run(scenario)
        self.assertEqual(status, 200, text)
        self.assertEqual(self.store.group_rev(
            "11111111-1111-4111-8111-111111111111"), 1)
        self.assertEqual(self._sender_ip(), "127.0.0.1")
        self.assertTrue(calls)

    def test_entry_heal_shares_the_same_rate_limit(self):
        calls = []

        async def fake_ping(ip, ident, **kwargs):
            calls.append(ip)
            return {"fingerprint": self.SENDER, "port": kwargs.get("port")}

        now = time.monotonic()
        server._address_heal_marks[self.SENDER] = [now, now, now]

        async def scenario(client, base):
            with patch("flixcli.channel.ping_v2", fake_ping):
                response = await client.post(f"{base}/bubble", json=self._bubble())
                return response.status, await response.text()

        status, detail = self._run(scenario)
        self.assertEqual(status, 403)
        self.assertIn("limit", detail)
        self.assertEqual(calls, [], "over the limit no probe may be sent")
        self.assertEqual(self._sender_ip(), self.STALE_IP)
        self.assertEqual(self.store.bubbles(), [])


if __name__ == "__main__":
    unittest.main()
