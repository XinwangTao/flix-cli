"""回归测试：认证的、有边界的文件接收 + v2.8.0 的地址漂移契约。

**v2.8.0 的产品决策（用户）**：不要配对密钥，局域网内自动扫描就配对好，并且
要和官方 Flix 通信。官方客户端实测没有共享密钥 / 没有签名头 / 不校验配对码，
所以「强制签名」等于「永远连不上官方」。身份模型改成：**配对即身份，密钥是
可选增强；真正的安全边界由能力授权（capability_grants）承担**。

地址漂移（来源 IP 与配对时记录的地址不一致）的新契约：
  * **基础通道**（/bubble、/file、剪贴板、群同步、agent）：配对 + 私有网段来源
    -> 允许**地址自愈**（写回新地址）并放行。这是有意的放宽，风险见下。
  * **特权通道**（rdShell、/shell/pty、/webrtc）：地址漂移一律 403
    ``address-drift-needs-repair``，**不自愈、不写回**；地址一致时按
    「能力授权」放行（exec/screen/control 必须本机显式授予）。
  * **签名**：有密钥且验签通过 -> 放行并写回地址（密码学证明仍是最强身份）；
    完全没有签名 -> 退回「配对 + 来源地址」判定；**签名存在却错误 -> 403**，
    绝不允许坏签名把请求挤到弱路径上。

残余风险（有意接受，不许悄悄改回去）：fingerprint 在 announce / ping_v2 上是
公开的，所以**同私有网段**的任何主机只要知道 fingerprint，就能冒充某台已配对
设备发气泡 / 传文件 / 写剪贴板（消息级冒充）。特权能力（执行命令 / 看屏幕 /
远程控制）不在这条放宽路径上：要么地址严格一致且能力已授权，要么带有效签名。
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from aiohttp import ClientSession, web

from flixcli import model, secure_channel, server
from flixcli.config import Store
from flixcli.model import BUBBLE_FILE, BUBBLE_TEXT
from flixcli.server import make_app

PHOTO = "photo.bin"


class TransferSecurityTests(unittest.TestCase):
    def test_unpaired_and_source_mismatch_cannot_upload(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                store = Store(root / "db.sqlite")
                store.set_pref("saveDir", str(root / "downloads"))
                ident = {"fingerprint": "self", "alias": "test",
                         "deviceModel": "Windows"}
                app = make_app(store, ident, lambda *_: None)
                runner = web.AppRunner(app); await runner.setup()
                await web.TCPSite(runner, "127.0.0.1", 19591).start()
                try:
                    rid = str(uuid.uuid4())
                    bubble = {"id": rid, "from": "attacker", "to": "self",
                              "type": BUBBLE_FILE, "time": 1, "groupId": "",
                              "content": {"state": 2,
                                          "meta": {"resourceId": rid,
                                                   "name": "evil.bin",
                                                   "size": 4,
                                                   "mimeType":
                                                       "application/octet-stream"},
                                          "waitingForAccept": True}}
                    async with ClientSession() as client:
                        # Hardening: an unpaired sender cannot even register a
                        # file bubble now (it used to be stored for later).
                        r = await client.post("http://127.0.0.1:19591/bubble",
                                              json=bubble)
                        self.assertEqual(r.status, 403)
                        r = await client.post(
                            "http://127.0.0.1:19591/file",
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
                store.set_pref("saveDir", str(downloads))
                store.set_pref("max_receive_bytes", 32)
                sender = "sender"
                ident = {"fingerprint": "self", "alias": "test",
                         "deviceModel": "Windows"}
                store.upsert_device(sender, ip="127.0.0.1", port=19592)
                store.add_pair(sender, "0000")
                app = make_app(store, ident, lambda *_: None)
                runner = web.AppRunner(app); await runner.setup()
                await web.TCPSite(runner, "127.0.0.1", 19592).start()
                try:
                    for rid, declared, body in ((str(uuid.uuid4()), 4, b"12345"),
                                                (str(uuid.uuid4()), 4, b"123")):
                        bubble = {"id": rid, "from": sender, "to": "self",
                                  "type": BUBBLE_FILE, "time": 1, "groupId": "",
                                  "content": {"state": 2,
                                              "meta": {"resourceId": rid,
                                                       "name": "safe.bin",
                                                       "size": declared,
                                                       "mimeType":
                                                           "application/octet-stream"},
                                              "waitingForAccept": True}}
                        async with ClientSession() as client:
                            r = await client.post(
                                "http://127.0.0.1:19592/bubble", json=bubble)
                            self.assertEqual(r.status, 200)
                            r = await client.post(
                                "http://127.0.0.1:19592/file",
                                params={"share_id": rid,
                                        "file_name": "safe.bin"}, data=body)
                            self.assertNotEqual(r.status, 200)
                    target = downloads / "safe.bin"
                    target.write_bytes(b"original")
                    rid = str(uuid.uuid4())
                    bubble = {"id": rid, "from": sender, "to": "self",
                              "type": BUBBLE_FILE, "time": 1, "groupId": "",
                              "content": {"state": 2,
                                          "meta": {"resourceId": rid,
                                                   "name": "safe.bin",
                                                   "size": 4,
                                                   "mimeType":
                                                       "application/octet-stream"},
                                          "waitingForAccept": True}}
                    async with ClientSession() as client:
                        await client.post("http://127.0.0.1:19592/bubble",
                                          json=bubble)
                        r = await client.post(
                            "http://127.0.0.1:19592/file",
                            params={"share_id": rid, "file_name": "safe.bin"},
                            data=b"new!")
                        # 2026-11-24 联调结论：这里回 409 会让官方端整单
                        # upload-failed（手机只显示"发送失败"），而"再发一次同名
                        # 图片"是完全正常的操作，所以改为改名落盘。
                        self.assertEqual(r.status, 200)
                        self.assertEqual(target.read_bytes(), b"original")
                        landed = downloads / "safe (1).bin"
                        self.assertTrue(landed.exists(),
                                        "collision did not land beside the original")
                        self.assertEqual(landed.read_bytes(), b"new!")
                        # 但同一个 share_id 重复上传仍然要拒绝（已提交）。
                        r = await client.post(
                            "http://127.0.0.1:19592/file",
                            params={"share_id": rid, "file_name": "safe.bin"},
                            data=b"new!")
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


class _DriftCase(unittest.TestCase):
    """共用夹具：已配对 peer，记录地址与真实来源不一致（地址漂移现场）。"""

    SENDER = "d8c6383e-65a9-48d8-82b2-82afc57b0fde"
    STALE_IP = "192.168.137.1"
    STORED_PORT = 18991
    SECRET = "0123456789abcdef" * 4

    def setUp(self):
        secure_channel.NONCES.clear()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.downloads = self.root / "downloads"
        self.downloads.mkdir()
        self.store = Store(self.root / "db.sqlite")
        self.store.set_pref("saveDir", str(self.downloads))
        self.store.upsert_device(self.SENDER, alias="PHONE", ip=self.STALE_IP,
                                 port=self.STORED_PORT)
        self.store.add_pair(self.SENDER, "0000")
        self.ident = {"fingerprint": "self", "alias": "test",
                      "deviceModel": "Windows"}
        self.clipboard: list[str] = []
        self.runner = None

    def tearDown(self):
        secure_channel.NONCES.clear()
        self.store.close()
        self._tmp.cleanup()

    def exchange_secret(self) -> str:
        """模拟「配对时交换了密钥」：两端都存同一份。"""
        self.store.set_pair_secret(self.SENDER, self.SECRET)
        return self.SECRET

    def sender_ip(self) -> str:
        row = self.store.con.execute(
            "SELECT COALESCE(ip,'') FROM persistence_devices WHERE fingerprint=?",
            (self.SENDER,)).fetchone()
        return row[0] if row else ""

    async def _clipboard_setter(self, text: str) -> None:
        self.clipboard.append(text)

    def _scenario(self, scenario):
        """同一个事件循环里：起接收器 -> 跑场景 -> 收尾。"""

        async def run():
            app = make_app(self.store, self.ident, lambda *_: None,
                           clipboard_setter=self._clipboard_setter)
            self.runner = web.AppRunner(app)
            await self.runner.setup()
            await web.TCPSite(self.runner, "127.0.0.1", 0).start()
            base = f"http://127.0.0.1:{self.runner.addresses[0][1]}"
            try:
                async with ClientSession() as client:
                    return await scenario(client, base)
            finally:
                await self.runner.cleanup()
                self.runner = None

        return asyncio.run(run())

    def _arm_pending_file(self, rid: str, name: str = PHOTO,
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


def _signed(secret: str, *, path: str, body: bytes = b"",
            fingerprint: str) -> dict[str, str]:
    return secure_channel.signature_headers(secret, method="POST", path=path,
                                            body=body, fingerprint=fingerprint)


class AddressDriftRefusedTests(_DriftCase):
    """**没有共享密钥**的已配对 peer，地址漂移时：基础通道自愈，特权通道拒绝。

    类名沿用旧契约（SECURITY.md 引用了它），但断言已翻转为 v2.8.0：
    基础通道（bubble/file/剪贴板/群同步）的漂移**有意**被自愈 —— 这是官方
    客户端（不签名）能连上的前提；rdShell / PTY 仍必须拒绝，见本类后两条。
    """

    def test_private_drift_heals_and_uploads_without_a_secret(self):
        """基础通道 /file：私有来源漂移 -> 自愈写回 + 放行（v2.8.0 有意放开）。"""
        calls: list = []

        async def fake_ping(ip, ident, **kwargs):
            calls.append((ip, kwargs.get("port")))
            return {"fingerprint": self.SENDER, "port": kwargs.get("port")}

        async def scenario(client, base):
            rid = str(uuid.uuid4())
            self._arm_pending_file(rid)
            with patch("flixcli.channel.ping_v2", fake_ping):
                response = await client.post(
                    f"{base}/file",
                    params={"share_id": rid, "file_name": PHOTO}, data=b"data")
                return response.status, await response.text()

        status, detail = self._scenario(scenario)
        self.assertEqual(status, 200, detail)
        self.assertEqual((self.downloads / PHOTO).read_bytes(), b"data")
        self.assertEqual(self.sender_ip(), "127.0.0.1",
                         "私有网段来源漂移必须写回新地址")
        self.assertEqual(calls, [],
                         "自愈的信任来自「配对 + 私有来源」，不是对端自报的 /ping_v2")

    def test_bubble_entry_heals_and_is_stored(self):
        """基础通道 /bubble：漂移自愈后气泡入库（消息级可被同网段冒充，已记录）。"""

        async def scenario(client, base):
            bubble = {"id": str(uuid.uuid4()), "from": self.SENDER,
                      "to": "self", "type": BUBBLE_TEXT, "time": 1,
                      "groupId": "", "content": "hello"}
            response = await client.post(f"{base}/bubble", json=bubble)
            return response.status, await response.text()

        status, detail = self._scenario(scenario)
        self.assertEqual(status, 200, detail)
        self.assertEqual(len(self.store.bubbles()), 1)
        self.assertEqual(self.sender_ip(), "127.0.0.1")

    def test_clipboard_entry_heals_and_sets_the_clipboard(self):
        """基础通道 /intent 剪贴板：漂移自愈后写入本机剪贴板。"""

        async def scenario(client, base):
            intent = {"action": model.ACTION_CLIPBOARD,
                      "deviceId": self.SENDER,
                      "extra": {"text": json.dumps({"text": "drifted"})}}
            response = await client.post(f"{base}/intent", json=intent)
            return response.status, await response.text()

        status, detail = self._scenario(scenario)
        self.assertEqual(status, 200, detail)
        self.assertEqual(self.clipboard, ["drifted"])
        self.assertEqual(self.sender_ip(), "127.0.0.1")

    def test_group_sync_entry_heals_and_merges(self):
        """基础通道群同步：漂移自愈后快照入库。"""
        gid = "11111111-1111-4111-8111-111111111111"

        async def scenario(client, base):
            intent = model.group_sync_intent(
                self.SENDER, gid, "研发群", [self.SENDER, "self"], 1)
            response = await client.post(f"{base}/intent", json=intent)
            return response.status, await response.text()

        status, text = self._scenario(scenario)
        self.assertEqual(status, 200, text)
        self.assertEqual(self.store.group_rev(gid), 1,
                         "自愈放行的群同步必须真的写进 groups")
        self.assertEqual(self.sender_ip(), "127.0.0.1")

    def test_rd_shell_entry_is_refused_too(self):
        async def scenario(client, base):
            intent = model.shell_intent(self.SENDER, "self", "sid-drift",
                                        "echo healed", 10)
            response = await client.post(f"{base}/intent", json=intent)
            return response.status, await response.text()

        status, detail = self._scenario(scenario)
        self.assertEqual(status, 403, detail)
        self.assertIn(server.ADDRESS_DRIFT_NEEDS_REPAIR, detail)
        self.assertEqual(self.store.shell_audit(), [])
        self.assertEqual(self.sender_ip(), self.STALE_IP)

    def test_pty_entry_is_refused_too(self):
        async def scenario(client, base):
            response = await client.get(f"{base}/shell/pty?from={self.SENDER}")
            return response.status, await response.json()

        status, payload = self._scenario(scenario)
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"], "source-mismatch")
        self.assertIn(server.ADDRESS_DRIFT_NEEDS_REPAIR, payload["detail"])

    def test_matching_address_never_probes_the_peer(self):
        # 热路径：地址一致时零网络开销（/bubble 每条消息都走这里）。
        self.store.con.execute(
            "UPDATE persistence_devices SET ip='127.0.0.1' WHERE fingerprint=?",
            (self.SENDER,))
        self.store.con.commit()

        async def forbidden_ping(ip, ident, **kwargs):
            raise AssertionError("a matched address must not be probed")

        async def scenario(client, base):
            bubble = {"id": str(uuid.uuid4()), "from": self.SENDER,
                      "to": "self", "type": BUBBLE_TEXT, "time": 1,
                      "groupId": "", "content": "hello"}
            with patch("flixcli.channel.ping_v2", forbidden_ping):
                response = await client.post(f"{base}/bubble", json=bubble)
                return response.status

        self.assertEqual(self._scenario(scenario), 200)
        self.assertEqual(len(self.store.bubbles()), 1)


class AddressDriftSignedTests(_DriftCase):
    """**有共享密钥**：有效签名仍是最强身份证明；坏签名绝不降级。

    v2.8.0 变更：**没有签名不再等于拒绝**（官方客户端不签名）。缺签名时退回
    「配对 + 私有来源地址」这条基础通道判定；但签名存在却验不过（坏密钥 /
    过期 / 重放）仍然 403 —— 否则发个烂签名就能绕过签名层。
    """

    def test_signed_file_upload_lands_and_heals(self):
        secret = self.exchange_secret()

        async def scenario(client, base):
            rid = str(uuid.uuid4())
            self._arm_pending_file(rid)
            response = await client.post(
                f"{base}/file",
                params={"share_id": rid, "file_name": PHOTO}, data=b"data",
                headers=_signed(secret, path="/file", fingerprint=self.SENDER))
            return response.status

        self.assertEqual(self._scenario(scenario), 200)
        self.assertEqual((self.downloads / PHOTO).read_bytes(), b"data")
        self.assertEqual(self.sender_ip(), "127.0.0.1", "验签成功才写回地址")

    def test_unsigned_file_upload_with_a_secret_falls_back_to_pairing(self):
        """有密钥但**不签名**：v2.8.0 不再拒绝，退回配对+私有来源并自愈。

        这是官方互通的直接代价：官方 Flix 客户端根本不发签名头。安全边界改由
        能力授权承担（/file 属于 message 能力，配对即授予）。
        """
        self.exchange_secret()

        async def scenario(client, base):
            rid = str(uuid.uuid4())
            self._arm_pending_file(rid)
            response = await client.post(
                f"{base}/file",
                params={"share_id": rid, "file_name": PHOTO}, data=b"data")
            return response.status, await response.text()

        status, detail = self._scenario(scenario)
        self.assertEqual(status, 200, detail)
        self.assertEqual((self.downloads / PHOTO).read_bytes(), b"data")
        self.assertEqual(self.sender_ip(), "127.0.0.1",
                         "缺签名的漂移请求由私有来源自愈写回")

    def test_wrong_secret_is_refused_and_never_heals(self):
        self.exchange_secret()

        async def scenario(client, base):
            rid = str(uuid.uuid4())
            self._arm_pending_file(rid)
            response = await client.post(
                f"{base}/file",
                params={"share_id": rid, "file_name": PHOTO}, data=b"data",
                headers=_signed("f" * 64, path="/file",
                                fingerprint=self.SENDER))
            return response.status, await response.text()

        status, detail = self._scenario(scenario)
        self.assertEqual(status, 403)
        self.assertIn(secure_channel.BAD_SIGNATURE, detail)
        self.assertEqual(self.sender_ip(), self.STALE_IP)

    def test_signed_bubble_heals_and_is_stored(self):
        secret = self.exchange_secret()

        async def scenario(client, base):
            bubble = {"id": str(uuid.uuid4()), "from": self.SENDER,
                      "to": "self", "type": BUBBLE_TEXT, "time": 1,
                      "groupId": "", "content": "signed hello"}
            body = model.dumps(bubble)
            response = await client.post(
                f"{base}/bubble", data=body,
                headers={**_signed(secret, path="/bubble", body=body,
                                   fingerprint=self.SENDER),
                         "Content-Type": "application/json"})
            return response.status, await response.text()

        status, text = self._scenario(scenario)
        self.assertEqual(status, 200, text)
        self.assertEqual(len(self.store.bubbles()), 1)
        self.assertEqual(self.sender_ip(), "127.0.0.1")


if __name__ == "__main__":
    unittest.main()
