"""收尾缺口回归：files.send_file 的 HMAC 签名 + `--no-announce` 空开关。

签名口径以服务端实现为准（`server.py` `_identify_peer` / `_body_digest_for`，
不要按直觉猜）：

* 规范串里的 ``path`` 是 **``request.path``**（不含 query）；``/file`` 的
  ``share_id`` / ``file_name`` 在请求行里，但**不进**签名；
* ``/bubble`` 的摘要覆盖**实际发送的字节**（先 utf-8 编码，data 与签名同一份 bytes）；
* ``/file`` 是流式上传，两端约定 body 摘要固定为
  :data:`flixcli.secure_channel.EMPTY_BODY_SHA256`，不需要整文件读进内存；
* 没有共享密钥的老配对保持裸请求（不带任何 ``X-Rd-*`` 头）。

`flix serve --no-announce` 以前只跳过启动时那几次公告，30 秒周期任务仍无条件
创建；这里锁定「不建任务、不广播」。
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import tempfile
import unittest
from pathlib import Path

from aiohttp import web

from flixcli import daemon_runtime, files, secure_channel
from flixcli.config import Store
from flixcli.server import make_app

FROM_FP = "11111111-1111-4111-8111-111111111111"
TO_FP = "22222222-2222-4222-8222-222222222222"
SECRET = "ab" * 32  # 64 hex chars


def _signing_store(root: Path) -> Store:
    """一个「桌面端」状态库：本机身份 + 与手机共享的密钥。"""
    store = Store(root / "sender.sqlite")
    store.set_pref("identity", {"fingerprint": FROM_FP, "alias": "desk",
                                "deviceModel": "Windows"})
    store.set_pair_secret(TO_FP, SECRET)
    return store


class RecordingPeer:
    """记录真实请求行/头/体，并按官方语义回 200。"""

    def __init__(self) -> None:
        self.records: list[dict] = []
        self.port = 0
        self._runner: web.AppRunner | None = None

    async def start(self) -> int:
        app = web.Application()

        async def bubble(request: web.Request) -> web.Response:
            self.records.append({
                "kind": "bubble", "path": request.path,
                "path_qs": request.path_qs,
                "headers": dict(request.headers.items()),
                "body": await request.read()})
            return web.Response(text="received bubble")

        async def upload(request: web.Request) -> web.Response:
            digest = hashlib.sha256()
            total = 0
            async for chunk in request.content.iter_chunked(64 * 1024):
                digest.update(chunk)
                total += len(chunk)
            self.records.append({
                "kind": "file", "path": request.path,
                "path_qs": request.path_qs,
                "headers": dict(request.headers.items()),
                "body_sha256": digest.hexdigest(), "size": total})
            return web.Response(text="ok")

        app.router.add_post("/bubble", bubble)
        app.router.add_post("/file", upload)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        self._runner = runner
        self.port = runner.addresses[0][1]
        return self.port

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()


class FileSigningWireTests(unittest.TestCase):
    """签名覆盖的是实际线上请求：path 不含 query、/file 摘要为空 body。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.store = _signing_store(root)
        # 文件名带空格/多个点，确保 query 的百分号编码不会混进签名 path。
        self.src = root / "photo data.v2.bin"
        self.src.write_bytes(b"payload-" * 50_000)  # 跨多个 256 KiB 读块

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def _send(self) -> tuple[dict, list[dict]]:
        async def run():
            peer = RecordingPeer()
            port = await peer.start()
            try:
                result = await files.send_file(
                    "127.0.0.1", str(self.src), from_fp=FROM_FP,
                    to_fp=TO_FP, port=port)
            finally:
                await peer.stop()
            return result, peer.records

        return asyncio.run(run())

    def test_bubble_body_digest_and_file_path_follow_the_server_convention(self):
        result, records = self._send()
        self.assertTrue(result.get("ok"), result)
        self.assertEqual([r["kind"] for r in records], ["bubble", "file"])
        bubble, upload = records

        # /bubble：签名摘要必须覆盖实际收到的字节。
        self.assertEqual(bubble["path"], "/bubble")
        state, detail = secure_channel.verify_headers(
            SECRET, bubble["headers"], method="POST", path=bubble["path"],
            digest=secure_channel.body_digest(bubble["body"]),
            sender=FROM_FP)
        self.assertEqual((state, detail), (secure_channel.OK, ""))

        # /file：请求行带 query，签名 path 却是 request.path（不含 query=""）。
        self.assertEqual(upload["path"], "/file")
        self.assertTrue(upload["path_qs"].startswith("/file?"),
                        upload["path_qs"])
        self.assertIn("share_id=", upload["path_qs"])
        self.assertIn("file_name=", upload["path_qs"])
        state, detail = secure_channel.verify_headers(
            SECRET, upload["headers"], method="POST", path=upload["path"],
            digest=secure_channel.EMPTY_BODY_SHA256, sender=FROM_FP)
        self.assertEqual((state, detail), (secure_channel.OK, ""))

        # 反证一：Lead 描述的「path 含 query」口径与实现不符 —— 用它拼规范串验不过。
        ts = int(secure_channel.header_value(upload["headers"],
                                             secure_channel.HEADER_TS))
        nonce = secure_channel.header_value(upload["headers"],
                                            secure_channel.HEADER_NONCE)
        signature = secure_channel.header_value(upload["headers"],
                                                secure_channel.HEADER_SIG)
        canonical_qs = secure_channel.canonical_string(
            ts, nonce, "POST", upload["path_qs"],
            secure_channel.EMPTY_BODY_SHA256, FROM_FP)
        self.assertFalse(secure_channel.verify(SECRET, canonical_qs, signature))

        # 反证二：文件真实 sha256 也不是 /file 的摘要（服务端对 /file 用空 body）。
        self.assertNotEqual(upload["body_sha256"],
                            secure_channel.EMPTY_BODY_SHA256)
        canonical_file = secure_channel.canonical_string(
            ts, nonce, "POST", "/file", upload["body_sha256"], FROM_FP)
        self.assertFalse(secure_channel.verify(SECRET, canonical_file, signature))

    def test_legacy_peer_without_secret_sends_no_signature_headers(self):
        self.store.con.execute("DELETE FROM pair_secrets")
        self.store.con.commit()
        result, records = self._send()
        self.assertTrue(result.get("ok"), result)
        names = [n.lower() for r in records for n in r["headers"]]
        self.assertFalse([n for n in names if n.startswith("x-rd-")],
                         "旧配对（无共享密钥）不应带任何签名头")
        # Content-Type 仍在：签名只是叠加，不是替换原有头。
        for record in records:
            lowered = {k.lower(): v for k, v in record["headers"].items()}
            self.assertIn("content-type", lowered)


class SignedUploadEndToEndTests(unittest.TestCase):
    """真 /bubble + /file 验签：签名通过才放行，并顺带按签名自愈漂移地址。"""

    def test_signed_upload_from_a_drifted_address_lands_and_heals(self):
        async def run():
            root = Path(self._tmp.name)
            downloads = root / "downloads"
            downloads.mkdir()
            # 接收端 store 先建；发送端最后建（Store.__init__ 会把签名上下文
            # 绑到最近创建的实例，模拟两个进程时各绑各的）。
            receiver = Store(root / "receiver.sqlite")
            receiver.set_pref("saveDir", str(downloads))
            receiver.add_pair(FROM_FP, "0000")
            receiver.upsert_device(FROM_FP, alias="DESK",
                                   ip="192.168.137.1", port=18991)
            sender = _signing_store(root)
            # 本进程里接收端也走全局签名上下文，所以把对方要验的密钥也放这里。
            sender.set_pair_secret(FROM_FP, SECRET)
            ident = {"fingerprint": TO_FP, "alias": "phone",
                     "deviceModel": "Android"}
            app = make_app(receiver, ident, lambda *_: None)
            runner = web.AppRunner(app)
            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", 0).start()
            port = runner.addresses[0][1]
            try:
                result = await files.send_file(
                    "127.0.0.1", str(self.src), from_fp=FROM_FP,
                    to_fp=TO_FP, port=port)
                row = receiver.con.execute(
                    "SELECT COALESCE(ip,'') FROM persistence_devices"
                    " WHERE fingerprint=?", (FROM_FP,)).fetchone()
            finally:
                await runner.cleanup()
                sender.close()
                receiver.close()
            return result, row[0] if row else "", downloads

        self._tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(self._tmp.name)
            self.src = root / "holiday photo.bin"
            expected = b"landed-" * 10_000
            self.src.write_bytes(expected)
            result, healed_ip, downloads = asyncio.run(run())
            # 临时目录马上要删：先把落盘结果读出来再断言。
            landed = downloads / "holiday photo.bin"
            landed_exists = landed.exists()
            landed_bytes = landed.read_bytes() if landed_exists else b""
        finally:
            self._tmp.cleanup()

        self.assertTrue(result.get("ok"), result)
        self.assertTrue(landed_exists, "signed upload did not land")
        self.assertEqual(landed_bytes, expected)
        self.assertEqual(healed_ip, "127.0.0.1",
                         "valid signature must heal the drifted address")


class _FakeDiscovery:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def announce(self, ident, times: int = 1, port: int = 8891) -> None:
        self.calls.append((ident, times, port))


class NoAnnounceTests(unittest.IsolatedAsyncioTestCase):
    """`flix serve --no-announce`：不建周期任务，也不发任何公告。"""

    async def test_no_announce_creates_no_task_and_never_broadcasts(self):
        tasks: list[asyncio.Task] = []
        disc = _FakeDiscovery()
        started = daemon_runtime.start_periodic_announce(
            tasks, False, disc, {"fingerprint": "x"}, 8891)
        self.assertFalse(started)
        self.assertEqual(tasks, [], "announce=False must not create a task")
        await asyncio.sleep(0.05)
        self.assertEqual(disc.calls, [], "announce=False must not broadcast")

    async def test_announce_creates_the_periodic_task(self):
        tasks: list[asyncio.Task] = []
        disc = _FakeDiscovery()
        started = daemon_runtime.start_periodic_announce(
            tasks, True, disc, {"fingerprint": "x"}, 8891, interval=0.01)
        try:
            self.assertTrue(started)
            self.assertEqual(len(tasks), 1)
            for _ in range(50):
                await asyncio.sleep(0.01)
                if disc.calls:
                    break
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        self.assertTrue(disc.calls, "announce=True must broadcast periodically")
        self.assertEqual(disc.calls[0][1:], (2, 8891))

    def test_periodic_interval_stays_30s_by_default(self):
        default = inspect.signature(
            daemon_runtime.start_periodic_announce).parameters["interval"].default
        self.assertEqual(default, 30.0)


if __name__ == "__main__":
    unittest.main()
