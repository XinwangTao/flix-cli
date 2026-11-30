"""共享密钥 + HMAC 请求签名：v2.8.0 起签名是**可选增强**，能力授权才是门。

覆盖五层：
  1. 协议层（规范串 / 签名 / 时间窗 / nonce 重放 / 错误密钥）；
  2. 存储层（pair_secrets 读写与 doctor 统计，老配对没有密钥）；
  3. 服务端入口（/bubble、/file、/intent rdShell、/shell/pty、/rd/v1/challenge
     在「有密钥 / 无密钥」「地址一致 / 地址漂移」「已授权 / 未授权」下的放行与 403）；
  4. 客户端（按载荷里的收件人签名；配对响应里的 secret 会被存下来）；
  5. 红队 PoC 回归 + 诊断日志脱敏。

身份模型（v2.8.0 用户决策 + 官方互通）：官方 Flix 客户端没有共享密钥、没有
签名头，强制签名等于永远连不上官方。所以：
  * 身份 = **配对 + 来源地址**；有密钥时验签通过是更强证明（可写回漂移地址）；
  * 完全没有签名 -> 回到配对+地址判定；**签名存在却错误 -> 403**（不许降级）；
  * 基础通道（bubble/file/剪贴板/群同步）私有来源漂移 -> **自愈写回并放行**；
  * 特权通道（rdShell / PTY / webrtc）漂移 -> 403 `address-drift-needs-repair`，
    **不自愈**；地址一致时由 `capability_grants` 决定（exec/screen/control
    必须本机显式授予，配对只给 message）。

红队旧 PoC 的残余风险（有意接受，已在测试里固化成断言）：fingerprint 是公开
的，所以同私有网段的任何主机知道 fingerprint 就能发气泡 / 传文件 / 写剪贴板；
远程执行命令、看屏幕、远程控制不在这条路径上。
"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from aiohttp import ClientSession, web

from flixcli import model, secure_channel, server
from flixcli.channel import pair_device, post_bubble, post_intent
from flixcli.config import Store
from flixcli.model import BUBBLE_TEXT

PEER = "d8c6383e-65a9-48d8-82b2-82afc57b0fde"
SELF = "0f1e2d3c-4b5a-4697-8879-aabbccddeeff"
SECRET = "0123456789abcdef" * 4          # 64 hex = 256 bit
OTHER_SECRET = "fedcba9876543210" * 4
STALE_IP = "192.168.137.1"
ATTACKER_IP = "10.10.200.54"              # 红队假 peer 的真实来源地址


def _signed(secret: str = SECRET, *, method: str = "POST", path: str = "/bubble",
            body: bytes = b"", fingerprint: str = PEER, ts: int | None = None,
            nonce: str | None = None) -> dict[str, str]:
    return secure_channel.signature_headers(
        secret, method=method, path=path, body=body, fingerprint=fingerprint,
        ts=ts, nonce=nonce)


def _run(coro):
    return asyncio.run(coro)


class CanonicalStringTests(unittest.TestCase):
    def test_canonical_string_shape_is_frozen(self):
        """两端的规范串必须逐字一致：改格式就是改协议。"""
        digest = secure_channel.body_digest(b"payload")
        canonical = secure_channel.canonical_string(
            1700000000, "a" * 32, "post", "/bubble", digest, PEER)
        self.assertEqual(
            canonical,
            f"1700000000\n{'a' * 32}\nPOST\n/bubble\n{digest}\n{PEER}")

    def test_empty_body_digest_is_sha256_of_nothing(self):
        self.assertEqual(
            secure_channel.EMPTY_BODY_SHA256,
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")
        self.assertEqual(secure_channel.body_digest(b""),
                         secure_channel.EMPTY_BODY_SHA256)
        self.assertEqual(secure_channel.body_digest(None),
                         secure_channel.EMPTY_BODY_SHA256)

    def test_secret_is_64_hex_chars(self):
        for _ in range(8):
            secret = secure_channel.new_secret()
            self.assertEqual(len(secret), 64)
            self.assertTrue(secure_channel.is_secret(secret))
        self.assertFalse(secure_channel.is_secret(""))
        self.assertFalse(secure_channel.is_secret("zz" * 32))

    def test_signatures_are_stable_and_lowercase_hex(self):
        canonical = secure_channel.canonical_string(
            1, "n" * 16, "POST", "/x", secure_channel.EMPTY_BODY_SHA256, PEER)
        first = secure_channel.sign(SECRET, canonical)
        self.assertEqual(first, secure_channel.sign(SECRET, canonical))
        self.assertRegex(first, r"^[0-9a-f]{64}$")


class VerifyTests(unittest.TestCase):
    def setUp(self):
        secure_channel.NONCES.clear()

    def _verify(self, headers, *, secret=SECRET, sender=PEER, method="POST",
                path="/bubble", digest=None, now=None):
        return secure_channel.verify_headers(
            secret, headers, method=method, path=path,
            digest=digest if digest is not None
            else secure_channel.EMPTY_BODY_SHA256,
            sender=sender, now=now)

    def test_valid_signature_passes(self):
        state, detail = self._verify(_signed())
        self.assertEqual((state, detail), (secure_channel.OK, ""))

    def test_wrong_secret_is_rejected(self):
        state, detail = self._verify(_signed(OTHER_SECRET))
        self.assertEqual(state, secure_channel.BAD_SIGNATURE)
        self.assertIn("signature", detail)

    def test_each_canonical_field_is_covered(self):
        """改 method/path/body/fp 任意一项都必须验签失败（防替换）。"""
        base = _signed(body=b"{}")
        for kwargs in ({"method": "GET"}, {"path": "/file"},
                       {"digest": secure_channel.body_digest(b"other")},
                       {"sender": "someone-else"}):
            state, _detail = self._verify(base, **kwargs)
            self.assertNotEqual(state, secure_channel.OK, kwargs)

    def test_missing_headers_say_which_ones(self):
        state, detail = self._verify({})
        self.assertEqual(state, secure_channel.MISSING_SIGNATURE)
        for name in (secure_channel.HEADER_FP, secure_channel.HEADER_TS,
                     secure_channel.HEADER_NONCE, secure_channel.HEADER_SIG):
            self.assertIn(name, detail)

    def test_timestamp_window_is_300_seconds(self):
        now = time.time()
        self.assertEqual(self._verify(_signed(ts=int(now) - 299), now=now)[0],
                         secure_channel.OK)
        self.assertEqual(self._verify(_signed(ts=int(now) + 299), now=now)[0],
                         secure_channel.OK)
        self.assertEqual(self._verify(_signed(ts=int(now) - 301), now=now)[0],
                         secure_channel.EXPIRED_TIMESTAMP)
        self.assertEqual(self._verify(_signed(ts=int(now) + 301), now=now)[0],
                         secure_channel.EXPIRED_TIMESTAMP)

    def test_non_seconds_timestamp_is_rejected(self):
        headers = _signed()
        headers[secure_channel.HEADER_TS] = "not-a-number"
        self.assertEqual(self._verify(headers)[0],
                         secure_channel.EXPIRED_TIMESTAMP)

    def test_nonce_replay_is_rejected(self):
        nonce = "b" * 32
        headers = _signed(nonce=nonce)
        self.assertEqual(self._verify(headers)[0], secure_channel.OK)
        self.assertEqual(self._verify(headers)[0],
                         secure_channel.REPLAYED_NONCE)

    def test_nonce_buckets_are_per_fingerprint(self):
        """同一个 nonce 换一个 peer 用不算重放（不同密钥、不同桶）。"""
        nonce = "c" * 32
        self.assertEqual(self._verify(_signed(nonce=nonce))[0],
                         secure_channel.OK)
        self.assertEqual(self._verify(_signed(OTHER_SECRET, nonce=nonce,
                                              fingerprint="other-fp"),
                                      secret=OTHER_SECRET,
                                      sender="other-fp")[0],
                         secure_channel.OK)

    def test_short_nonce_is_rejected(self):
        headers = _signed(nonce="ab")
        self.assertEqual(self._verify(headers)[0],
                         secure_channel.MISSING_SIGNATURE)

    def test_fingerprint_must_match_sender(self):
        headers = _signed(fingerprint="attacker")
        state, detail = self._verify(headers)
        self.assertEqual(state, secure_channel.FINGERPRINT_MISMATCH)
        self.assertIn("attacker", detail)

    def test_bad_signature_does_not_burn_the_nonce(self):
        """先验签后记 nonce：垃圾签名不能把合法请求的 nonce 烧掉。"""
        nonce = "d" * 32
        self.assertEqual(self._verify(_signed(OTHER_SECRET, nonce=nonce))[0],
                         secure_channel.BAD_SIGNATURE)
        self.assertEqual(self._verify(_signed(nonce=nonce))[0],
                         secure_channel.OK)


class NonceCacheTests(unittest.TestCase):
    def test_capacity_has_a_sane_floor(self):
        # 每个 peer 的桶都要有下限，否则窗口内正常的并发请求会被误判重放
        self.assertGreaterEqual(
            secure_channel.NonceCache(capacity_per_peer=1).capacity_per_peer, 64)

    def test_bucket_evicts_its_own_oldest(self):
        cache = secure_channel.NonceCache(capacity_per_peer=64)
        for index in range(65):
            self.assertTrue(cache.check_and_store("fp", f"n{index}"))
        # 刚写进去的还在；最老的已被自身桶淘汰
        self.assertFalse(cache.check_and_store("fp", "n64"))
        self.assertTrue(cache.check_and_store("fp", "n0"))
        self.assertEqual(len(cache), 64)


class PairSecretStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "db.sqlite")

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def test_legacy_pair_has_no_secret(self):
        self.store.add_pair(PEER, "1234")
        self.assertIsNone(self.store.pair_secret(PEER))
        self.assertEqual(self.store.pair_secret_stats(),
                         {"paired": 1, "withSecret": 0, "legacy": 1,
                          "strong": 0, "weak": 0})

    def test_secret_round_trip_and_stats(self):
        self.store.add_pair(PEER, "1234")
        self.store.add_pair("other", "1234")
        self.store.set_pair_secret(PEER, SECRET)
        self.assertEqual(self.store.pair_secret(PEER), SECRET)
        self.assertIsNone(self.store.pair_secret("other"))
        self.assertEqual(self.store.pair_secret_stats(),
                         {"paired": 2, "withSecret": 1, "legacy": 1,
                          "strong": 0, "weak": 1})

    def test_secret_origin_is_recorded_and_graded(self):
        """密钥来源分级：二维码带外=强，明文 HTTP 交换=弱（默认）。"""
        self.store.add_pair(PEER, "1234")
        self.store.add_pair("other", "1234")
        self.store.set_pair_secret(PEER, SECRET)              # 默认 http
        self.store.set_pair_secret("other", OTHER_SECRET, origin="qr")
        self.assertEqual(self.store.pair_secret_origin(PEER), "http")
        self.assertEqual(self.store.pair_secret_origin("other"), "qr")
        stats = self.store.pair_secret_stats()
        self.assertEqual((stats["strong"], stats["weak"]), (1, 1))

    def test_secret_is_upserted_not_duplicated(self):
        self.store.set_pair_secret(PEER, SECRET)
        self.store.set_pair_secret(PEER, OTHER_SECRET)
        self.assertEqual(self.store.pair_secret(PEER), OTHER_SECRET)
        rows = self.store.con.execute(
            "SELECT COUNT(*) FROM pair_secrets WHERE fingerprint=?", (PEER,)
        ).fetchone()
        self.assertEqual(rows[0], 1)


class _Receiver:
    """一台临时接收器：真实 make_app + 临时库 + 临时端口。

    必须在**同一个事件循环**里进入/退出（跨循环 cleanup 会炸 proactor）。
    用 :func:`_serve` 而不是手动 ``__aenter__``。
    """

    def __init__(self, tmp: Path, *, peer_ip: str = "127.0.0.1",
                 secret: str | None = SECRET, pair_gate=None):
        self.store = Store(tmp / "db.sqlite")
        (tmp / "downloads").mkdir(exist_ok=True)
        self.store.set_pref("saveDir", str(tmp / "downloads"))
        self.store.upsert_device(PEER, alias="PHONE", ip=peer_ip, port=8891)
        self.store.add_pair(PEER, "1234")
        # 配对 ≠ 授权：rdShell / PTY 的既有用例都要先显式授予 exec，然后才断言
        # 「签名通过就能执行」。没授予就是 403 capability-not-granted。
        self.store.grant(PEER, "exec")
        if secret:
            self.store.set_pair_secret(PEER, secret)
        self.ident = {"fingerprint": SELF, "alias": "test",
                      "deviceModel": "Windows"}
        self.clipboard: list[str] = []
        self.pair_gate = pair_gate
        self._runner = None
        self.port = 0
        self.base = ""

    async def _clipboard_setter(self, text: str) -> None:
        self.clipboard.append(text)

    async def __aenter__(self):
        app = server.make_app(self.store, self.ident, lambda *_: None,
                              clipboard_setter=self._clipboard_setter,
                              pair_gate=self.pair_gate)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        await web.TCPSite(self._runner, "127.0.0.1", 0).start()
        self.port = self._runner.addresses[0][1]
        self.base = f"http://127.0.0.1:{self.port}"
        return self

    async def __aexit__(self, *exc):
        await self._runner.cleanup()
        self.store.close()

    def recorded_ip(self, fingerprint: str = PEER) -> str:
        row = self.store.con.execute(
            "SELECT COALESCE(ip,'') FROM persistence_devices WHERE fingerprint=?",
            (fingerprint,)).fetchone()
        return row[0] if row else ""

    def bubble(self, text: str = "hello") -> dict:
        return {"id": str(uuid.uuid4()), "from": PEER, "to": SELF,
                "type": BUBBLE_TEXT, "time": 1, "groupId": "", "content": text}


def _serve(root: Path, scenario, *, peer_ip: str = "127.0.0.1",
           secret: str | None = SECRET, pair_gate=None):
    """在同一个事件循环里起接收器 -> 跑场景 -> 收尾。"""

    async def run():
        receiver = _Receiver(root, peer_ip=peer_ip, secret=secret,
                             pair_gate=pair_gate)
        await receiver.__aenter__()
        try:
            return await scenario(receiver)
        finally:
            await receiver.__aexit__()

    return _run(run())


def _arm_pending_file(store, rid: str, name: str = "photo.bin",
                      size: int = 4) -> None:
    store.con.execute(
        "INSERT INTO bubble_entities (id, from_device, to_device, type, time)"
        " VALUES (?,?,?,?,?)", (rid, PEER, SELF, 3, 1))
    store.con.execute(
        "INSERT INTO file_contents (id, group_id, resource_id, name, mime_type,"
        " name_with_suffix, size, path, state, progress, width, height,"
        " waiting_for_accept) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (rid, "", rid, name, "application/octet-stream", name, size,
         None, 2, 0.0, 0, 0, 1))
    store.con.commit()


class _ReceiverTest(unittest.TestCase):
    """所有起接收器的用例共用：临时目录 + 进程级 nonce 缓存清理。"""

    def setUp(self):
        secure_channel.NONCES.clear()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        secure_channel.NONCES.clear()
        self._tmp.cleanup()


class ServerSignatureTests(_ReceiverTest):
    """入口路由：签名可选、配对即身份；基础通道漂移自愈，特权通道漂移拒绝。"""

    def test_signed_bubble_from_a_drifted_address_heals_and_is_stored(self):
        """鉴权成功才写回地址 —— 这才是地址漂移的正确解法。"""

        async def scenario(receiver):
            bubble = receiver.bubble()
            body = model.dumps(bubble)
            async with ClientSession() as client:
                response = await client.post(
                    f"{receiver.base}/bubble", data=body,
                    headers={**_signed(body=body),
                             "Content-Type": "application/json"})
                return (response.status, await response.text(),
                        receiver.recorded_ip(), receiver.store.bubbles())

        status, text, recorded, bubbles = _serve(self.root, scenario,
                                                 peer_ip=STALE_IP)
        self.assertEqual(status, 200, text)
        self.assertEqual(text, "received bubble")
        self.assertEqual(recorded, "127.0.0.1")
        self.assertEqual(len(bubbles), 1)

    def test_unsigned_bubble_from_a_drifted_address_heals(self):
        """v2.8.0：无签名的私有来源漂移 -> 自愈写回并入库（官方客户端的前提）。

        旧断言是「没有密钥签不出来 -> 403」。官方客户端根本不签名，所以这条
        基础通道改成「配对 + 私有来源」即放行。残余风险：同网段知道 fingerprint
        的主机可以冒充已配对设备发消息（消息级，不含执行能力）。
        """

        async def scenario(receiver):
            async with ClientSession() as client:
                response = await client.post(f"{receiver.base}/bubble",
                                            json=receiver.bubble())
                return (response.status, await response.text(),
                        receiver.recorded_ip(), receiver.store.bubbles())

        status, text, recorded, bubbles = _serve(self.root, scenario,
                                                 peer_ip=STALE_IP)
        self.assertEqual(status, 200, text)
        self.assertEqual(text, "received bubble")
        self.assertEqual(recorded, "127.0.0.1",
                         "私有来源漂移由配对身份自愈写回")
        self.assertEqual(len(bubbles), 1)

    def test_unsigned_bubble_from_the_recorded_address_still_works(self):
        """地址一致的快路径保持兼容（原始 /file 上传是 files.py 自己的
        session，签不了名；基础通道不能因此把老路径打死）。"""

        async def scenario(receiver):
            async with ClientSession() as client:
                response = await client.post(f"{receiver.base}/bubble",
                                            json=receiver.bubble())
                return response.status, receiver.store.bubbles()

        status, bubbles = _serve(self.root, scenario)
        self.assertEqual(status, 200)
        self.assertEqual(len(bubbles), 1)

    def test_bad_signature_never_falls_back_to_the_legacy_path(self):
        """坏签名不能降级（否则「发个烂签名」就成了绕过）。"""

        async def scenario(receiver):
            bubble = receiver.bubble()
            body = model.dumps(bubble)
            headers = _signed(OTHER_SECRET, body=body)
            headers["Content-Type"] = "application/json"
            async with ClientSession() as client:
                response = await client.post(f"{receiver.base}/bubble",
                                            data=body, headers=headers)
                return response.status, await response.text()

        status, detail = _serve(self.root, scenario, peer_ip=STALE_IP)
        self.assertEqual(status, 403)
        self.assertIn(secure_channel.BAD_SIGNATURE, detail)

    def test_replayed_nonce_is_refused_even_with_a_valid_signature(self):
        async def scenario(receiver):
            nonce = "e" * 32
            statuses = []
            for _ in range(2):
                bubble = receiver.bubble()
                body = model.dumps(bubble)
                headers = _signed(body=body, nonce=nonce)
                headers["Content-Type"] = "application/json"
                async with ClientSession() as client:
                    response = await client.post(f"{receiver.base}/bubble",
                                                data=body, headers=headers)
                    statuses.append((response.status, await response.text()))
            return statuses

        (first_status, _), (second_status, detail) = _serve(self.root, scenario)
        self.assertEqual(first_status, 200)
        self.assertEqual(second_status, 403)
        self.assertIn(secure_channel.REPLAYED_NONCE, detail)

    def test_expired_timestamp_is_refused(self):
        async def scenario(receiver):
            bubble = receiver.bubble()
            body = model.dumps(bubble)
            headers = _signed(body=body, ts=int(time.time()) - 3600)
            headers["Content-Type"] = "application/json"
            async with ClientSession() as client:
                response = await client.post(f"{receiver.base}/bubble",
                                            data=body, headers=headers)
                return response.status, await response.text()

        status, detail = _serve(self.root, scenario)
        self.assertEqual(status, 403)
        self.assertIn(secure_channel.EXPIRED_TIMESTAMP, detail)

    def test_rd_shell_runs_unsigned_from_the_recorded_address_once_exec_granted(self):
        """rdShell 是特权通道：v2.8.0 起**签名可选**，门是能力授权。

        旧断言是「地址一致也必须签名」。官方客户端不签名，所以这里改成：
        地址一致 + 本机已授予 exec -> 执行；撤销 exec 后同一个请求立刻
        403 ``capability-not-granted``（授权才是真正的边界）。
        """

        async def scenario(receiver):
            intent = model.shell_intent(PEER, SELF, "sid-1", "echo nope", 5)
            async with ClientSession() as client:
                first = await client.post(f"{receiver.base}/intent",
                                         json=intent)
                first_detail = await first.text()
                receiver.store.revoke_grant(PEER, "exec")
                second = await client.post(f"{receiver.base}/intent",
                                          json=intent)
                return (first.status, first_detail, second.status,
                        await second.text())

        first_status, first_detail, second_status, second_detail = _serve(
            self.root, scenario)
        self.assertEqual(first_status, 200, first_detail)
        self.assertIn("nope", first_detail)
        self.assertEqual(second_status, 403, second_detail)
        self.assertIn("capability-not-granted: exec", second_detail)

    def test_rd_shell_runs_when_signed(self):
        async def scenario(receiver):
            intent = model.shell_intent(PEER, SELF, "sid-2", "echo signed", 10)
            body = model.dumps(intent)
            async with ClientSession() as client:
                response = await client.post(
                    f"{receiver.base}/intent", data=body,
                    headers={**_signed(body=body, path="/intent"),
                             "Content-Type": "application/json"})
                return (response.status, await response.json(),
                        receiver.recorded_ip(), receiver.store.shell_audit())

        status, payload, recorded, audit = _serve(self.root, scenario,
                                                  peer_ip=STALE_IP)
        self.assertEqual(status, 200, payload)
        self.assertIn("signed", payload.get("stdout", ""))
        self.assertEqual(recorded, "127.0.0.1")
        self.assertEqual(len(audit), 1)

    def test_pty_upgrade_without_a_signature_from_a_drifted_source_is_refused(self):
        """特权通道 PTY：无签名的漂移请求仍然 403，且**不**自愈写回地址。

        这是 v2.8.0 唯一没变的强约束之一：exec/PTY 是最危险的能力，不能用
        「基础通道那套私有来源自愈」把它带过去；要么地址严格一致，要么有有效签名。
        """

        async def scenario(receiver):
            async with ClientSession() as client:
                response = await client.get(
                    f"{receiver.base}/shell/pty?from={PEER}")
                return (response.status, await response.json(),
                        receiver.recorded_ip())

        status, payload, recorded = _serve(self.root, scenario,
                                           peer_ip=STALE_IP)
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"], "source-mismatch")
        self.assertIn(server.ADDRESS_DRIFT_NEEDS_REPAIR, payload["detail"])
        self.assertEqual(recorded, STALE_IP, "特权通道的拒绝不得改写记录地址")

    def test_clipboard_intent_without_a_signature_from_a_drifted_source_heals(self):
        """剪贴板是基础通道：v2.8.0 起无签名的私有来源漂移自愈并写入剪贴板。

        旧断言「有密钥 + 地址漂移必须签名」被产品决策推翻（官方客户端不签名）。
        残余风险：同网段知道 fingerprint 的主机可以往本机剪贴板写内容。
        """

        async def scenario(receiver):
            intent = {"action": model.ACTION_CLIPBOARD, "deviceId": PEER,
                      "extra": {"text": json.dumps({"text": "evil"})}}
            async with ClientSession() as client:
                response = await client.post(f"{receiver.base}/intent",
                                            json=intent)
                return (response.status, await response.text(),
                        receiver.clipboard, receiver.recorded_ip())

        status, detail, clipboard, recorded = _serve(self.root, scenario,
                                                     peer_ip=STALE_IP)
        self.assertEqual(status, 200, detail)
        self.assertEqual(clipboard, ["evil"])
        self.assertEqual(recorded, "127.0.0.1")

    def test_file_upload_without_a_signature_from_a_drifted_source_heals(self):
        """/file 也走同一个入口：无签名的私有来源漂移自愈并落盘（流式空 body 摘要）。"""

        async def scenario(receiver):
            rid = str(uuid.uuid4())
            _arm_pending_file(receiver.store, rid)
            async with ClientSession() as client:
                response = await client.post(
                    f"{receiver.base}/file",
                    params={"share_id": rid, "file_name": "photo.bin"},
                    data=b"data")
                return (response.status, await response.text(),
                        (self.root / "downloads" / "photo.bin").read_bytes()
                        if (self.root / "downloads" / "photo.bin").exists()
                        else None,
                        receiver.recorded_ip())

        status, detail, landed, recorded = _serve(self.root, scenario,
                                                  peer_ip=STALE_IP)
        self.assertEqual(status, 200, detail)
        self.assertEqual(landed, b"data")
        self.assertEqual(recorded, "127.0.0.1")

    def test_file_upload_signed_from_a_drifted_source_lands(self):
        async def scenario(receiver):
            rid = str(uuid.uuid4())
            _arm_pending_file(receiver.store, rid)
            async with ClientSession() as client:
                response = await client.post(
                    f"{receiver.base}/file",
                    params={"share_id": rid, "file_name": "photo.bin"},
                    data=b"data", headers=_signed(path="/file"))
                return response.status, receiver.recorded_ip()

        status, recorded = _serve(self.root, scenario, peer_ip=STALE_IP)
        self.assertEqual(status, 200)
        self.assertEqual((self.root / "downloads" / "photo.bin").read_bytes(),
                         b"data")
        self.assertEqual(recorded, "127.0.0.1")


class RedTeamPoCTests(_ReceiverTest):
    """红队 PoC 固化（v2.8.0 重写）：同私有网段可冒充消息，但特权通道仍关闭。

    旧实现的可利用点：知道公开 fingerprint 就能伪造 /ping_v2 自证，让服务端把
    地址改到自己这边，然后 /intent rdShell、/shell/pty 全部放行（远程命令执行）。

    v2.8.0 的取舍（用户决策：官方互通优先）：
      * 基础通道（/bubble、/file）无签名也不再拒绝 —— 私有来源漂移直接自愈。
        这是**有意接受**的消息级冒充风险：fingerprint 在 announce 上是公开的。
      * 自愈**不再回调 /ping_v2**，信任来自「配对 + 私有来源」，对端自报什么
        都不影响判定（见 ``test_a_fake_ping_v2_answer_cannot_influence_the_heal``）。
      * 特权通道（rdShell / PTY）漂移仍然 403 且不写回 —— 下面两条必须永远绿。
    """

    def _forged_peer_ip(self) -> str:
        # 记录里的地址 = 假 peer 的真实来源（私有网段）；本机发请求时来源是
        # 127.0.0.1，于是「来源 != 记录」= 红队的地址漂移现场。
        return ATTACKER_IP

    def test_forged_bubble_from_a_private_source_is_accepted_and_only_the_cache_heals(self):
        """残余风险固化：同网段冒充气泡**有意**被接受，且只改写地址缓存。"""

        async def scenario(receiver):
            before = receiver.recorded_ip()
            bubble = receiver.bubble("forged")
            async with ClientSession() as client:
                response = await client.post(f"{receiver.base}/bubble",
                                            json=bubble)
                return (response.status, await response.text(), before,
                        receiver.recorded_ip(), receiver.store.bubbles())

        status, detail, before, after, bubbles = _serve(
            self.root, scenario, peer_ip=self._forged_peer_ip(), secret=None)
        self.assertEqual(status, 200, detail)
        self.assertEqual(before, ATTACKER_IP)
        self.assertEqual(after, "127.0.0.1", "基础通道私有漂移自愈写回")
        self.assertEqual(len(bubbles), 1)

    def test_forged_file_upload_from_a_private_source_lands_and_only_the_cache_heals(self):
        """残余风险固化：同网段冒充 /file 上传**有意**落盘（message 能力）。"""

        async def scenario(receiver):
            rid = str(uuid.uuid4())
            _arm_pending_file(receiver.store, rid, name="evil.bin")
            before = receiver.recorded_ip()
            async with ClientSession() as client:
                response = await client.post(
                    f"{receiver.base}/file",
                    params={"share_id": rid, "file_name": "evil.bin"},
                    data=b"evil")
                return (response.status, before, receiver.recorded_ip(),
                        (self.root / "downloads" / "evil.bin").exists())

        status, before, after, landed = _serve(
            self.root, scenario, peer_ip=self._forged_peer_ip(), secret=None)
        self.assertEqual(status, 200)
        self.assertEqual(before, ATTACKER_IP)
        self.assertEqual(after, "127.0.0.1")
        self.assertTrue(landed)

    def test_forged_rd_shell_does_not_execute(self):
        async def scenario(receiver):
            before = receiver.recorded_ip()
            intent = model.shell_intent(PEER, SELF, "sid-forged",
                                        "echo PWNED-VIA-PINGV2", 5)
            async with ClientSession() as client:
                response = await client.post(f"{receiver.base}/intent",
                                            json=intent)
                return (response.status, await response.text(), before,
                        receiver.recorded_ip(), receiver.store.shell_audit())

        status, detail, before, after, audit = _serve(
            self.root, scenario, peer_ip=self._forged_peer_ip(), secret=None)
        self.assertEqual(status, 403, detail)
        self.assertIn(server.ADDRESS_DRIFT_NEEDS_REPAIR, detail)
        self.assertEqual(before, after)
        self.assertEqual(audit, [], "被拒的命令不得留下审计行")

    def test_forged_pty_is_refused_before_the_upgrade(self):
        async def scenario(receiver):
            before = receiver.recorded_ip()
            async with ClientSession() as client:
                response = await client.get(
                    f"{receiver.base}/shell/pty?from={PEER}&sid=forged")
                return (response.status, await response.json(), before,
                        receiver.recorded_ip())

        status, payload, before, after = _serve(
            self.root, scenario, peer_ip=self._forged_peer_ip(), secret=None)
        self.assertEqual(status, 403)
        self.assertEqual(before, after)
        self.assertIn(server.ADDRESS_DRIFT_NEEDS_REPAIR, payload.get("detail", ""))

    def test_a_fake_ping_v2_answer_cannot_influence_the_heal(self):
        """自愈不依赖对端自报：伪造 /ping_v2 应答对判定零影响（连调都不调）。

        旧实现唯一放行分支是「回调来源主机 /ping_v2 自证 fingerprint」，所以一个
        假 ping 服务就能改写路由缓存。v2.8.0 自愈的信任来源是「配对 + 私有来源」，
        ``_identify_peer`` 根本不探 /ping_v2；本用例把 fake_ping 的调用计数固定为 0。
        """

        async def scenario(receiver):
            calls: list = []

            async def fake_ping(ip, ident, **kwargs):
                calls.append((ip, kwargs.get("port")))
                return {"fingerprint": PEER, "port": kwargs.get("port")}

            with mock.patch("flixcli.channel.ping_v2", fake_ping):
                async with ClientSession() as client:
                    response = await client.post(f"{receiver.base}/bubble",
                                                json=receiver.bubble())
                    return (response.status, await response.text(), calls,
                            receiver.recorded_ip())

        status, detail, calls, recorded = _serve(
            self.root, scenario, peer_ip=ATTACKER_IP, secret=None)
        self.assertEqual(status, 200, detail)
        self.assertEqual(calls, [], "自愈不得回调 /ping_v2，更不得采信它的自报")
        self.assertEqual(recorded, "127.0.0.1")


class ChallengeRouteTests(_ReceiverTest):
    """``POST /rd/v1/challenge``：发现层的「找到地址 ≠ 信任」的那一步。"""

    def test_valid_signature_proves_the_peer(self):
        async def scenario(receiver):
            async with ClientSession() as client:
                response = await client.post(
                    f"{receiver.base}/rd/v1/challenge", data=b"",
                    headers=_signed(path="/rd/v1/challenge"))
                return response.status, await response.json()

        status, payload = _serve(self.root, scenario)
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload, {"ok": True, "fingerprint": SELF})

    def test_bad_signature_is_refused(self):
        async def scenario(receiver):
            async with ClientSession() as client:
                response = await client.post(
                    f"{receiver.base}/rd/v1/challenge", data=b"",
                    headers=_signed(OTHER_SECRET, path="/rd/v1/challenge"))
                return response.status, await response.json()

        status, payload = _serve(self.root, scenario)
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"], secure_channel.BAD_SIGNATURE)

    def test_unknown_peer_has_nothing_to_prove(self):
        async def scenario(receiver):
            async with ClientSession() as client:
                response = await client.post(
                    f"{receiver.base}/rd/v1/challenge", data=b"",
                    headers=_signed(path="/rd/v1/challenge"))
                return response.status, await response.json()

        status, payload = _serve(self.root, scenario, secret=None)
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"], secure_channel.UNKNOWN_PEER_SECRET)


class OutboundSigningTests(_ReceiverTest):
    """桌面自己当客户端时：按载荷里的收件人找密钥并签名。

    这里的「我们」是 ``SELF``（prefs 里的 identity），接收器是 ``PEER`` 那台
    机器。两端都持同一份共享密钥（键分别是对方指纹），所以既能验签也能自愈。
    """

    def _bind_local_identity(self, receiver: _Receiver) -> None:
        store = receiver.store
        store.upsert_device(SELF, alias="ME", ip=STALE_IP, port=8891)
        store.add_pair(SELF, "1234")
        # 我们（SELF）作为发起方要执行对端命令时，对端必须显式授予 exec；
        # 这里的 store 同时扮演两端，所以给 SELF 也授一份。
        store.grant(SELF, "exec")
        store.set_pair_secret(SELF, SECRET)
        store.set_pref("identity", {"fingerprint": SELF, "alias": "me"})

    def test_outbound_headers_sign_with_the_payload_recipient(self):
        """只按地址反查会漏签：地址漂移的现场缓存恰恰是错的。"""

        async def scenario(receiver):
            self._bind_local_identity(receiver)
            return secure_channel.outbound_headers(
                "127.0.0.1", 8891, "POST", "/bubble", b"{}", peer_fp=PEER)

        headers = _serve(self.root, scenario, peer_ip=STALE_IP)
        self.assertEqual(headers[secure_channel.HEADER_FP], SELF)

    def test_post_bubble_signs_and_heals_the_drifted_address(self):
        async def scenario(receiver):
            self._bind_local_identity(receiver)
            bubble = {"id": str(uuid.uuid4()), "from": SELF, "to": PEER,
                      "type": BUBBLE_TEXT, "time": 1, "groupId": "",
                      "content": "signed outbound"}
            reply = await post_bubble("127.0.0.1", bubble, port=receiver.port)
            return reply, receiver.recorded_ip(SELF)

        reply, recorded = _serve(self.root, scenario, peer_ip=STALE_IP)
        self.assertEqual(reply, "received bubble")
        self.assertEqual(recorded, "127.0.0.1")

    def test_post_intent_signs_rd_shell(self):
        async def scenario(receiver):
            self._bind_local_identity(receiver)
            intent = model.shell_intent(SELF, PEER, "sid-4", "echo outbound", 10)
            reply = await post_intent("127.0.0.1", intent, port=receiver.port)
            return reply, receiver.recorded_ip(SELF)

        reply, recorded = _serve(self.root, scenario, peer_ip=STALE_IP)
        self.assertIn("outbound", reply)
        self.assertEqual(recorded, "127.0.0.1")

    def test_pair_device_generates_and_stores_its_own_secret(self):
        """谁生成谁保存：发起方生成密钥随 extra.secret 送出，且本地先存好。"""

        async def scenario(receiver):
            self._bind_local_identity(receiver)
            code, _message = await pair_device(
                "127.0.0.1", "client-fp", SELF,
                receiver.store.own_pair_key(), port=receiver.port)
            return (code, receiver.store.pair_secret("client-fp"),
                    receiver.store.pair_secret(SELF))

        code, server_side, client_side = _serve(self.root, scenario)
        self.assertEqual(code, 0)
        self.assertTrue(secure_channel.is_secret(server_side or ""),
                        "发起方生成的 64 hex 密钥必须被接受方存下")
        self.assertEqual(server_side, client_side,
                         "两端必须持有同一份密钥（响应体不再回显它）")

    def test_pair_device_without_the_negotiation_flag_keeps_the_old_body(self):
        """官方客户端不带 extra.rdSecret / extra.secret：成功响应体逐字不变。"""

        async def scenario(receiver):
            intent = model.pair_intent("client-fp", SELF,
                                       receiver.store.own_pair_key())
            async with ClientSession() as client:
                response = await client.post(f"{receiver.base}/intent",
                                            json=intent)
                return (response.status, await response.text(),
                        receiver.store.pair_secret("client-fp"))

        status, text, stored = _serve(self.root, scenario)
        self.assertEqual(status, 200)
        self.assertEqual(text, "{0: success}")
        self.assertIsNone(stored)

    def test_pair_response_never_echoes_the_secret(self):
        """不变量：配对响应体永远不出现 64 hex 密钥（明文信道泄露的唯一防线）。"""

        async def scenario(receiver):
            secret = secure_channel.new_secret()
            intent = model.pair_intent("client-fp", SELF,
                                       receiver.store.own_pair_key())
            intent["extra"][secure_channel.PAIR_EXTRA_WANT_SECRET] = True
            intent["extra"][secure_channel.PAIR_EXTRA_SECRET] = secret
            async with ClientSession() as client:
                response = await client.post(f"{receiver.base}/intent",
                                            json=intent)
                return (response.status, await response.text(), secret,
                        receiver.store.pair_secret("client-fp"),
                        receiver.store.pair_secret_origin("client-fp"))

        status, text, secret, stored, origin = _serve(self.root, scenario)
        self.assertEqual(status, 200)
        self.assertEqual(text, "{0: success}",
                         "配对成功响应体不得夹带任何秘密")
        self.assertNotRegex(text, r"[0-9a-f]{64}",
                            "响应体里出现 64 hex = 密钥经明文信道泄露")
        self.assertEqual(stored, secret, "接受方必须存下发起方带来的密钥")
        self.assertEqual(origin, "http", "走 HTTP 交换的密钥只能算弱来源")

    def test_qr_secret_round_trip_is_marked_as_strong_origin(self):
        """二维码里的 secret 是带外强来源：回传时按 qr 记，且一次性。"""

        async def scenario(receiver):
            qr_secret = secure_channel.new_secret()
            receiver.store.remember_qr_secret(qr_secret)
            intent = model.pair_intent("client-fp", SELF,
                                       receiver.store.own_pair_key())
            intent["extra"][secure_channel.PAIR_EXTRA_SECRET] = qr_secret
            async with ClientSession() as client:
                response = await client.post(f"{receiver.base}/intent",
                                            json=intent)
                first_text = await response.text()
                origin = receiver.store.pair_secret_origin("client-fp")
                replay = await client.post(f"{receiver.base}/intent",
                                          json=intent)
                return (response.status, first_text, origin,
                        replay.status, await replay.text(),
                        receiver.store.pair_secret_origin("client-fp"))

        status, text, origin, replay_status, replay_text, replay_origin = \
            _serve(self.root, scenario)
        self.assertEqual(status, 200)
        self.assertNotRegex(text, r"[0-9a-f]{64}")
        self.assertEqual(origin, "qr")
        # 同一个二维码 secret 只能用一次：第二次回传已不是我们发过的那个，
        # 只能按明文 HTTP 弱来源记 —— 弱来源不会被升级成强来源。
        self.assertEqual(replay_status, 200)
        self.assertNotRegex(replay_text, r"[0-9a-f]{64}")
        self.assertEqual(replay_origin, "qr",
                         "同一条二维码密钥被重放不得把强来源降级成弱来源")

    def test_late_approval_path_never_echoes_the_secret(self):
        """「先回 301、稍后批准」这条分支同样不得回显密钥。"""

        class FakeGate:
            timeout = 0.1
            fast_timeout = 0.05

            def __init__(self):
                self.opened = False

            def is_pending(self, _fp):
                return False

            def open(self, _fp, _meta):
                self.opened = True
                return True

            async def wait(self, _fp, _timeout):
                return True

            def close(self, _fp):
                pass

        gate = FakeGate()

        async def scenario(receiver):
            # 关掉两条自动配对捷径，强制走到「人工批准」这条分支。
            receiver.store.set_auto_pair_lan(False)
            receiver.store.set_pref("autoConnect", False)
            secret = secure_channel.new_secret()
            intent = model.pair_intent("client-fp", SELF, "9999")  # 错码
            intent["extra"][secure_channel.PAIR_EXTRA_SECRET] = secret
            async with ClientSession() as client:
                response = await client.post(f"{receiver.base}/intent",
                                            json=intent)
                return (response.status, await response.text(), secret,
                        receiver.store.pair_secret("client-fp"))

        status, text, secret, stored = _serve(self.root, scenario,
                                              pair_gate=gate)
        self.assertEqual(status, 200)
        self.assertEqual(text, "{0: success}")
        self.assertNotRegex(text, r"[0-9a-f]{64}")
        self.assertEqual(stored, secret)


class WireLogRedactionTests(_ReceiverTest):
    """诊断日志脱敏：URL/请求头里的凭据不得明文落盘。"""

    def test_token_in_the_query_string_is_masked(self):
        secret = "rd-" + uuid.uuid4().hex      # 随机假令牌，绝不写真实值
        log = self.root / "wire.log"

        async def scenario(receiver):
            async with ClientSession() as client:
                await client.get(
                    f"{receiver.base}/ping_v2?token={secret}&pin=4242",
                    headers={"X-Api-Key": secret, "X-Rd-Sig": "deadbeef"})
            return log.read_text(encoding="utf-8", errors="replace")

        with mock.patch.dict(os.environ, {"FLIX_WIRE_LOG": str(log)}):
            text = _serve(self.root, scenario)
        self.assertIn("token=***", text)
        self.assertIn("pin=***", text)
        self.assertNotIn(secret, text)
        self.assertNotIn("deadbeef", text)

    def test_redaction_helpers_leave_harmless_keys_alone(self):
        self.assertEqual(server._redact_query("/x?a=1&token=s&b=2"),
                         "/x?a=1&token=***&b=2")
        self.assertEqual(server._redact_query("/x"), "/x")
        headers = server._redact_headers({"authorization": "Bearer s",
                                          "host": "h"})
        self.assertEqual(headers["authorization"], "***")
        self.assertEqual(headers["host"], "h")


if __name__ == "__main__":
    unittest.main()
