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
import os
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


class _OfficialHarness(unittest.TestCase):
    """官方桌面端 wire 形状测试的共用夹具（无断言，只搭收发两端）。"""

    SENDER = "bfd8a976-42cb-4a9e-92ee-15cbe07331a9"   # 官方桌面端 fingerprint
    OUR_FP = "0bdf2d1b-3be6-42ee-8634-a8a1546c6223"

    def setUp(self):
        secure_channel.NONCES.clear()
        server._unverified_seen.clear()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.downloads = self.root / "downloads"
        self.downloads.mkdir()
        self.store = Store(self.root / "db.sqlite")
        self.store.set_pref("saveDir", str(self.downloads))
        self.ident = {"fingerprint": self.OUR_FP, "alias": "RD-PROBE-29",
                      "deviceModel": "Windows"}
        self.published: list[tuple[str, dict]] = []

    def tearDown(self):
        secure_channel.NONCES.clear()
        server._unverified_seen.clear()
        self.store.close()
        self._tmp.cleanup()

    def _run(self, scenario, *, clipboard: list[str] | None = None):
        async def run():
            app = make_app(self.store, self.ident,
                           lambda t, p: self.published.append((t, p)),
                           clipboard_setter=_clipboard_setter(clipboard))
            runner = web.AppRunner(app)
            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", 0).start()
            base = f"http://127.0.0.1:{runner.addresses[0][1]}"
            try:
                async with ClientSession() as client:
                    return await scenario(client, base)
            finally:
                await runner.cleanup()

        return asyncio.run(run())


class OfficialDesktopWireTests(_OfficialHarness):
    """v2.9.0 官方桌面端（2.4.0+127）实测形状的守卫。

    覆盖四件事，全部来自 docs/interop-v2.9-baseline.md 的逐字取证：

    G1  ``/file`` 的 ``share_id`` 是 **bubble.id**，而 ``meta.resourceId`` 是
        另一个 uuid（这版起二者不再相等）。旧实现只按 ``resource_id`` 查表，
        官方→我方的文件 100% 404（§4.5）。
    G9  ``cancelReceive``：气泡存在 → ``{0: success}``，不存在 → 500（§2.1 #10）。
    G10 ``POST /heartbeat`` → ``I'm living``（§2.1 #13）。
    G11 ``POST /dir_manifest`` 缺 ``share_id`` → ``400 share_id required``（§2.1 #12）。
    """

    # -- G1: official bubble.id / meta.resourceId split ---------------------
    def test_official_file_bubble_lands_by_bubble_id(self):
        bubble_id = "57d37be3-58be-4731-811a-ff0215589851"
        meta_rid = "faec303f-7571-48d4-90bb-5d0752fbb7dc"   # ≠ bubble id
        payload = b"official-desktop-bytes"
        self.store.upsert_device(self.SENDER, alias="DESKTOP-K087HI9",
                                 ip="127.0.0.1", port=8891)
        self.store.add_pair(self.SENDER, "0000")
        self.store.con.execute(
            "INSERT INTO bubble_entities (id, from_device, to_device, type, time)"
            " VALUES (?,?,?,?,?)", (bubble_id, self.SENDER, self.OUR_FP, 3, 1))
        self.store.con.execute(
            "INSERT INTO file_contents (id, group_id, resource_id, name,"
            " mime_type, name_with_suffix, size, path, state, progress, width,"
            " height, waiting_for_accept) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (bubble_id, "", meta_rid, "rd29-official.txt",
             "text/plain", "rd29-official.txt", len(payload), None, 8, 0.0,
             0, 0, 1))
        self.store.con.commit()

        async def scenario(client, base):
            # share_id = bubble.id（官方实线上就是这个值）
            response = await client.post(
                f"{base}/file",
                params={"share_id": bubble_id,
                        "file_name": "rd29-official.txt"},
                data=payload)
            return response.status, await response.text()

        status, detail = self._run(scenario)
        self.assertEqual(status, 200, detail)
        landed = self.downloads / "rd29-official.txt"
        self.assertTrue(landed.exists(), "官方文件没有真实落盘")
        self.assertEqual(landed.read_bytes(), payload)
        row = self.store.con.execute(
            "SELECT path, resource_id FROM file_contents WHERE id=?",
            (bubble_id,)).fetchone()
        # Windows 上 realpath 会经过 8.3 短名，字面比较会假红，只比同一文件。
        self.assertTrue(os.path.samefile(row[0], landed),
                        f"file_contents.path 必须指向落盘文件: {row[0]}")
        self.assertEqual(row[1], meta_rid, "resource_id 不该被改写")

    def test_file_by_bubble_id_still_rejects_an_unknown_share(self):
        async def scenario(client, base):
            response = await client.post(
                f"{base}/file",
                params={"share_id": "00000000-0000-4000-8000-000000000000",
                        "file_name": "nope.bin"}, data=b"x")
            return response.status, await response.text()

        status, detail = self._run(scenario)
        self.assertEqual(status, 404)
        self.assertEqual(detail, "Route not found")

    # -- G9: cancelReceive --------------------------------------------------
    def test_cancel_receive_answers_success_when_the_bubble_exists(self):
        bubble_id = "9bd4131c-2a7c-4ea8-8b7a-05097303cd10"
        self.store.upsert_device(self.SENDER, ip="127.0.0.1", port=8891)
        self.store.add_pair(self.SENDER, "0000")
        self.store.con.execute(
            "INSERT INTO bubble_entities (id, from_device, to_device, type, time)"
            " VALUES (?,?,?,?,?)", (bubble_id, self.SENDER, self.OUR_FP, 3, 1))
        self.store.con.execute(
            "INSERT INTO file_contents (id, group_id, resource_id, name,"
            " mime_type, name_with_suffix, size, path, state, progress, width,"
            " height, waiting_for_accept) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (bubble_id, "", bubble_id, "x.bin",
             "application/octet-stream", "x.bin", 4, None, 8, 0.0, 0, 0, 1))
        self.store.con.commit()

        async def scenario(client, base):
            intent = {"deviceId": self.SENDER, "bubbleId": bubble_id,
                      "action": "cancelReceive", "extra": {}}
            response = await client.post(f"{base}/intent", json=intent)
            return response.status, await response.text()

        status, text = self._run(scenario)
        self.assertEqual(status, 200)
        self.assertEqual(text, "{0: success}")
        waiting = self.store.con.execute(
            "SELECT waiting_for_accept FROM file_contents WHERE id=?",
            (bubble_id,)).fetchone()[0]
        self.assertEqual(waiting, 0, "取消后不得再等这次上传")

    def test_cancel_receive_keeps_500_for_missing_or_unpaired(self):
        async def scenario(client, base):
            missing = {"deviceId": self.SENDER, "bubbleId":
                       "00000000-0000-4000-8000-0000000000ff",
                       "action": "cancelReceive", "extra": {}}
            first = await client.post(f"{base}/intent", json=missing)
            # 气泡存在，但发送方没配对 -> 仍然 500（不放宽状态变更入口）
            bubble_id = "11111111-2222-4333-8444-555555555555"
            self.store.con.execute(
                "INSERT INTO bubble_entities (id, from_device, to_device, type,"
                " time) VALUES (?,?,?,?,?)",
                (bubble_id, "stranger-fp", self.OUR_FP, 3, 1))
            self.store.con.execute(
                "INSERT INTO file_contents (id, group_id, resource_id, name,"
                " mime_type, name_with_suffix, size, path, state, progress,"
                " width, height, waiting_for_accept)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (bubble_id, "", bubble_id, "y.bin",
                 "application/octet-stream", "y.bin", 4, None, 8, 0.0,
                 0, 0, 1))
            self.store.con.commit()
            second = await client.post(f"{base}/intent", json={
                "deviceId": "stranger-fp", "bubbleId": bubble_id,
                "action": "cancelReceive", "extra": {}})
            return (first.status, second.status,
                    self.store.con.execute(
                        "SELECT waiting_for_accept FROM file_contents WHERE id=?",
                        (bubble_id,)).fetchone()[0])

        first, second, waiting = self._run(scenario)
        self.assertEqual(first, 500)
        self.assertEqual(second, 500)
        self.assertEqual(waiting, 1, "未配对来源不得改动我们的待收状态")

    # -- G10 / G11: heartbeat + dir_manifest --------------------------------
    def test_heartbeat_answers_official_body(self):
        async def scenario(client, base):
            response = await client.post(f"{base}/heartbeat", json={})
            return response.status, await response.text()

        status, text = self._run(scenario)
        self.assertEqual(status, 200)
        self.assertEqual(text, "I'm living")

    def test_dir_manifest_requires_a_share_id(self):
        async def scenario(client, base):
            missing = await client.post(f"{base}/dir_manifest", json={})
            unknown = await client.post(f"{base}/dir_manifest",
                                        json={"share_id": "no-such-share"})
            return (missing.status, await missing.text(), unknown.status)

        missing_status, missing_text, unknown_status = self._run(scenario)
        self.assertEqual(missing_status, 400)
        self.assertEqual(missing_text, "share_id required")
        self.assertEqual(unknown_status, 404)


def _clipboard_setter(sink: list[str] | None):
    async def setter(text: str) -> None:
        if sink is not None:
            sink.append(text)

    return setter


class UnverifiedTextTests(_OfficialHarness):
    """P0-2：未配对首触文本「读侧降级」，能力边界一个字都不许松。

    只对「设备表里已在**同一来源地址**登记过」的 from 放行：文本落库、回 200、
    照旧发配对提示，但 pair_devices 不变、capability_grants 不变；陌生来源
    （没有设备行 / 地址不符 / 伪造 from）继续 403 且零入库。
    """

    def _remember_unpaired(self, port: int = 8891) -> None:
        self.store.upsert_device(self.SENDER, alias="DESKTOP-K087HI9",
                                 ip="127.0.0.1", port=port)
        self.store.con.commit()

    def _text(self, content: str = "hello", sender: str | None = None) -> dict:
        return {"id": str(uuid.uuid4()), "from": sender or self.SENDER,
                "to": self.OUR_FP, "type": BUBBLE_TEXT, "time": 1,
                "groupId": "", "content": content}

    def _no_prompt_ping(self):
        async def fake_ping(*args, **kwargs):
            return {"fingerprint": "not-the-sender"}
        return patch("flixcli.channel.ping_v2", fake_ping)

    def test_same_address_unpaired_text_is_kept_and_flagged(self):
        self._remember_unpaired()

        async def scenario(client, base):
            with self._no_prompt_ping():
                bubble = self._text("官方桌面端发的第一句话")
                response = await client.post(f"{base}/bubble", json=bubble)
                return response.status, await response.text(), bubble["id"]

        status, text, bid = self._run(scenario)
        self.assertEqual((status, text), (200, "received bubble"))
        stored = {b["id"]: b for b in self.store.bubbles()}
        self.assertIn(bid, stored)
        self.assertEqual(stored[bid]["content"], "官方桌面端发的第一句话")
        # 读侧降级 ≠ 信任升级
        self.assertFalse(self.store.is_paired(self.SENDER))
        self.assertEqual(self.store.grants(self.SENDER), [],
                         "未配对来源不得因为一条文本获得任何能力")
        flagged = [p for t, p in self.published
                   if t == "bubbleChanged" and p.get("bubbleId") == bid]
        self.assertTrue(flagged)
        self.assertEqual(flagged[0].get("trust"), "unverified",
                         "落库的气泡必须带 unverified 标记，UI 才能打角标")

    def test_unknown_sender_is_still_403_and_stores_nothing(self):
        # 设备表里没有它 —— 伪造 from 的陌生来源。
        async def scenario(client, base):
            response = await client.post(f"{base}/bubble",
                                         json=self._text("spoof", "stranger"))
            return response.status, await response.text()

        status, text = self._run(scenario)
        self.assertEqual(status, 403)
        self.assertIn("not paired", text)
        self.assertEqual(self.store.bubbles(), [])

    def test_wrong_source_address_is_still_403(self):
        self.store.upsert_device(self.SENDER, ip="192.168.137.9", port=8891)
        self.store.con.commit()

        async def scenario(client, base):
            with self._no_prompt_ping():
                response = await client.post(f"{base}/bubble",
                                             json=self._text("drifted"))
                return response.status

        self.assertEqual(self._run(scenario), 403)
        self.assertEqual(self.store.bubbles(), [])

    def test_unverified_sender_gets_no_privileged_channel(self):
        self._remember_unpaired()
        clip: list[str] = []

        async def scenario(client, base):
            with self._no_prompt_ping():
                await client.post(f"{base}/bubble", json=self._text("read me"))
                clipboard = await client.post(f"{base}/intent", json={
                    "action": model.ACTION_CLIPBOARD,
                    "deviceId": self.SENDER,
                    "extra": {"text": json.dumps({"text": "evil"})}})
                shell = await client.post(f"{base}/intent", json=model.shell_intent(
                    self.SENDER, self.OUR_FP, "sid-unverified", "echo x", 5))
                agent = await client.post(f"{base}/intent", json=model.agent_intent(
                    self.SENDER, self.OUR_FP, "mid-1", "hi"))
                file_bubble = {"id": str(uuid.uuid4()), "from": self.SENDER,
                               "to": self.OUR_FP, "type": BUBBLE_FILE,
                               "time": 1, "groupId": "", "content": {
                                   "state": 2, "waitingForAccept": True,
                                   "meta": {"resourceId": "r-1",
                                            "name": "x.bin", "size": 1}}}
                file_resp = await client.post(f"{base}/bubble",
                                              json=file_bubble)
                return (clipboard.status, shell.status, agent.status,
                        file_resp.status)

        clip_status, shell_status, agent_status, file_status = self._run(
            scenario, clipboard=clip)
        self.assertEqual(clip_status, 403, "剪贴板仍必须要求配对")
        self.assertEqual(clip, [], "未配对来源不得改写本机剪贴板")
        self.assertEqual(shell_status, 403, "rdShell 仍必须要求配对 + 能力授权")
        self.assertEqual(agent_status, 403, "rdAgent 仍必须要求配对")
        self.assertEqual(file_status, 403, "文件气泡（写侧）仍必须要求配对")
        self.assertEqual(self.store.shell_audit(), [])
        self.assertEqual(self.store.agent_inbox(), [])

    def test_bad_signature_never_falls_into_the_unverified_path(self):
        """带了签名却验不过 → 仍然 403，**不许**被 unverified 文本路径收下。

        否则攻击者随手加一个烂签名就能把自己挤到弱路径上，签名层等于不存在
        （`_identify_peer` 的既有铁律：坏签名绝不降级）。

        这里用「已配对 + 有密钥 + 错签名」构造：`_discovered_peer_at` 对它成立，
        所以只要漏判就会走到 unverified 分支拿到 200 —— 正是要钉住的回归。
        """
        secret = "ab" * 32
        self._remember_unpaired()
        self.store.add_pair(self.SENDER, "0000")
        self.store.set_pair_secret(self.SENDER, secret)
        self.store.con.commit()

        async def scenario(client, base):
            body = model.dumps(self._text("signed but wrong"))
            headers = secure_channel.signature_headers(
                "f" * 64, method="POST", path="/bubble", body=body,
                fingerprint=self.SENDER)
            headers["Content-Type"] = "application/json"
            response = await client.post(f"{base}/bubble", data=body,
                                         headers=headers)
            return response.status, await response.text()

        status, detail = self._run(scenario)
        self.assertEqual(status, 403, detail)
        self.assertIn(secure_channel.BAD_SIGNATURE, detail)
        self.assertEqual(self.store.bubbles(), [],
                         "坏签名的报文一条都不许入库")

    def test_replayed_nonce_never_falls_into_the_unverified_path(self):
        secret = "ab" * 32
        self._remember_unpaired()
        self.store.add_pair(self.SENDER, "0000")
        self.store.set_pair_secret(self.SENDER, secret)
        self.store.con.commit()

        async def scenario(client, base):
            nonce = "c" * 32
            statuses = []
            for i in range(2):
                body = model.dumps(self._text(f"replay {i}"))
                headers = secure_channel.signature_headers(
                    secret, method="POST", path="/bubble", body=body,
                    fingerprint=self.SENDER, nonce=nonce)
                headers["Content-Type"] = "application/json"
                response = await client.post(f"{base}/bubble", data=body,
                                             headers=headers)
                statuses.append((response.status, await response.text()))
            return statuses

        (first, _), (second, detail) = self._run(scenario)
        self.assertEqual(first, 200)
        self.assertEqual(second, 403, detail)
        self.assertEqual(len(self.store.bubbles()), 1,
                         "重放的那条不得入库")

    def test_unverified_text_is_rate_limited(self):
        self._remember_unpaired()

        async def scenario(client, base):
            with self._no_prompt_ping():
                statuses = []
                for i in range(server._UNVERIFIED_BUDGET + 1):
                    response = await client.post(
                        f"{base}/bubble", json=self._text(f"flood {i}"))
                    statuses.append(response.status)
                return statuses

        statuses = self._run(scenario)
        self.assertEqual(statuses[:server._UNVERIFIED_BUDGET],
                         [200] * server._UNVERIFIED_BUDGET)
        self.assertEqual(statuses[-1], 429,
                         "超过预算必须拒收，不能让未配对来源无限写库")
        self.assertEqual(len(self.store.bubbles()),
                         server._UNVERIFIED_BUDGET)


if __name__ == "__main__":
    unittest.main()
