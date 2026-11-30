"""能力授权层：配对 ≠ 授权 —— exec / screen / control 必须本机显式授予。

第一性原理：身份 → 能力 → 执行 是**三段**。配对（身份）只说明「我认识这台设备」，
不代表我允许它执行命令 / 看屏幕 / 控制我的桌面。本层要保证：

  * 配对只自动授予 ``message``（气泡/文件/剪贴板/群同步，日常功能不回归）；
  * ``exec`` / ``screen`` / ``control`` **默认全拒**，只能由本机显式授予
    （``flix trust … --allow``），撤销立刻生效；
  * 旧库升级不隐式授予任何特权；
  * ``/webrtc/v1/session`` 的 request / decision 必须过 ``_identify_peer``
    （配对 + 来源地址，签名在 v2.8.0 是可选增强）；身份不成立时日志与响应只写
    「未知设备（来源 <ip>）」，绝不把请求体里的 ``from`` 当成身份展示。
    **能力授权在身份之后再加一道**：没有 screen/control 授权一律 403。
"""
from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from flixcli import model, secure_channel, server
from flixcli.cli import main as cli_main
from flixcli.config import Store, capability_detail
from flixcli.media_session import SessionManager

PEER = "d8c6383e-65a9-48d8-82b2-82afc57b0fde"
ME = "0f1e2d3c-4b5a-4697-8879-aabbccddeeff"
SECRET = "0123456789abcdef" * 4
NEW_SECRET = "fedcba9876543210" * 4


def _signed(body: bytes, path: str, *, secret: str = SECRET,
            fingerprint: str = PEER, method: str = "POST") -> dict[str, str]:
    return {**secure_channel.signature_headers(
                secret, method=method, path=path, body=body,
                fingerprint=fingerprint),
            "Content-Type": "application/json"}


def _public_key() -> str:
    return base64.urlsafe_b64encode(b"\x01" * 32).decode().rstrip("=")


class _Server:
    """一台临时接收器：真实 make_app + 临时库 + 临时端口（aiohttp TestServer）。"""

    def __init__(self, root: Path, *, secret: str | None = SECRET,
                 grants: tuple[str, ...] = (), with_media: bool = False,
                 peer_ip: str = "127.0.0.1"):
        self.store = Store(root / "db.sqlite")
        self.store.set_pref("saveDir", str(root / "downloads"))
        (root / "downloads").mkdir(exist_ok=True)
        self.store.upsert_device(PEER, alias="PHONE", ip=peer_ip, port=8891)
        self.store.add_pair(PEER, "1234")
        if secret:
            self.store.set_pair_secret(PEER, secret)
        for capability in grants:
            self.store.grant(PEER, capability)
        self.manager = None
        kwargs = {}
        if with_media:
            self.manager = SessionManager(
                ME, self.store.is_paired,
                lambda fp: peer_ip if fp == PEER else None)
            kwargs["media_manager"] = self.manager
        app = server.make_app(self.store, {"fingerprint": ME, "alias": "me"},
                              lambda *_: None, **kwargs)
        self.client = TestClient(TestServer(app))

    async def start(self):
        await self.client.start_server()
        return self

    async def close(self):
        await self.client.close()
        self.store.close()


class GrantStoreTests(unittest.TestCase):
    """持久化层：能力表、默认规则、老库迁移。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = Store(self.root / "db.sqlite")

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def test_pairing_only_grants_message(self):
        self.store.add_pair(PEER, "1234")
        self.assertEqual(self.store.grants(PEER), ["message"])
        for capability in ("exec", "screen", "control"):
            self.assertFalse(self.store.has_grant(PEER, capability),
                             f"配对不得隐式授予 {capability}")

    def test_unpaired_device_has_no_capability(self):
        self.assertFalse(self.store.has_grant(PEER, "message"))
        self.assertFalse(self.store.grant(PEER, "exec"),
                         "未配对设备不能授权")

    def test_grant_and_revoke_round_trip(self):
        self.store.add_pair(PEER, "1234")
        self.assertTrue(self.store.grant(PEER, "exec"))
        self.assertTrue(self.store.grant(PEER, "screen"))
        self.assertEqual(self.store.grants(PEER),
                         ["message", "exec", "screen"])
        self.assertTrue(self.store.revoke_grant(PEER, "exec"))
        self.assertFalse(self.store.has_grant(PEER, "exec"))
        self.assertTrue(self.store.has_grant(PEER, "screen"))
        self.assertTrue(self.store.has_grant(PEER, "message"))
        # message 是配对基线，不能撤销
        self.assertFalse(self.store.revoke_grant(PEER, "message"))

    def test_unknown_capability_is_rejected(self):
        self.store.add_pair(PEER, "1234")
        self.assertFalse(self.store.grant(PEER, "root"))
        self.assertFalse(self.store.has_grant(PEER, "root"))

    def test_capability_detail_is_diagnosable(self):
        detail = capability_detail("exec", PEER)
        self.assertIn("capability-not-granted: exec", detail)
        self.assertIn("设备 → 授权远程命令", detail)
        self.assertIn(f"flix trust {PEER} --allow exec", detail)

    def test_old_database_upgrade_grants_nothing(self):
        """旧库（没有 capability_grants / origin 列）升级后：默认全拒。"""
        legacy = self.root / "legacy.sqlite"
        con = sqlite3.connect(legacy)
        con.executescript(
            "CREATE TABLE pair_devices (fingerprint TEXT PRIMARY KEY,"
            " code TEXT NOT NULL, insert_or_update_time INTEGER NOT NULL DEFAULT 0);"
            "CREATE TABLE pair_secrets (fingerprint TEXT PRIMARY KEY,"
            " secret TEXT NOT NULL, created INTEGER NOT NULL DEFAULT 0);"
            f"INSERT INTO pair_devices VALUES ('{PEER}', '1234', 0);"
            f"INSERT INTO pair_secrets VALUES ('{PEER}', '{NEW_SECRET}', 0);")
        con.commit()
        con.close()
        store = Store(legacy)
        try:
            self.assertEqual(store.pair_secret(PEER), NEW_SECRET)
            self.assertEqual(store.pair_secret_origin(PEER), "http",
                             "旧行没有来源，按明文 HTTP 弱来源解释（事实如此）")
            self.assertEqual(store.grants(PEER), ["message"])
            for capability in ("exec", "screen", "control"):
                self.assertFalse(store.has_grant(PEER, capability),
                                 "升级不得隐式授予特权能力")
            stats = store.pair_secret_stats()
            self.assertEqual((stats["withSecret"], stats["weak"]), (1, 1))
        finally:
            store.close()


class ExecCapabilityHttpTests(unittest.IsolatedAsyncioTestCase):
    """rdShell / PTY：授权前 403，授予后 200，撤销后再次 403。"""

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.server = await _Server(self.root).start()

    async def asyncTearDown(self):
        await self.server.close()
        self._tmp.cleanup()

    def _intent(self, sid: str = "sid-1", command: str = "echo GRANTED") -> dict:
        return model.shell_intent(PEER, ME, sid, command, 10)

    async def test_rd_shell_denied_without_exec_grant(self):
        body = model.dumps(self._intent())
        response = await self.server.client.post(
            "/intent", data=body,
            headers=_signed(body, "/intent"))
        detail = await response.text()
        self.assertEqual(response.status, 403, detail)
        self.assertIn("capability-not-granted: exec", detail)
        self.assertEqual(self.server.store.shell_audit(), [],
                         "被授权层拒绝的命令不得执行、不得留审计行")

    async def test_rd_shell_allowed_after_grant(self):
        self.server.store.grant(PEER, "exec")
        body = model.dumps(self._intent(command="echo GRANTED"))
        response = await self.server.client.post(
            "/intent", data=body, headers=_signed(body, "/intent"))
        payload = await response.json()
        self.assertEqual(response.status, 200, payload)
        self.assertEqual(payload["exit"], 0)
        self.assertIn("GRANTED", payload["stdout"])
        self.assertEqual(len(self.server.store.shell_audit()), 1)

    async def test_rd_shell_denied_again_after_revoke(self):
        self.server.store.grant(PEER, "exec")
        body = model.dumps(self._intent(sid="sid-2"))
        first = await self.server.client.post(
            "/intent", data=body, headers=_signed(body, "/intent"))
        self.assertEqual(first.status, 200)

        self.server.store.revoke_grant(PEER, "exec")
        body2 = model.dumps(self._intent(sid="sid-3"))
        second = await self.server.client.post(
            "/intent", data=body2, headers=_signed(body2, "/intent"))
        detail = await second.text()
        self.assertEqual(second.status, 403, detail)
        self.assertIn("capability-not-granted: exec", detail)

    async def test_pty_denied_without_exec_grant(self):
        headers = _signed(b"", "/shell/pty", method="GET")
        response = await self.server.client.get(
            "/shell/pty", params={"from": PEER}, headers=headers)
        payload = await response.json()
        self.assertEqual(response.status, 403, payload)
        self.assertEqual(payload["error"], "capability-not-granted")
        self.assertIn("capability-not-granted: exec", payload["detail"])

    async def test_message_channel_is_not_locked_down(self):
        """message 是配对默认能力：气泡/文件/剪贴板不能因加固而回归。"""
        bubble = {"id": "b1", "from": PEER, "to": ME,
                  "type": model.BUBBLE_TEXT, "time": 1, "groupId": "",
                  "content": "hello"}
        body = model.dumps(bubble)
        response = await self.server.client.post(
            "/bubble", data=body, headers=_signed(body, "/bubble"))
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(len(self.server.store.bubbles()), 1)
        # 旧配对（无密钥）地址一致仍走旧快路径，日常发送不变。
        legacy_root = self.root / "legacy"
        legacy_root.mkdir()
        legacy = _Server(legacy_root, secret=None)
        await legacy.start()
        try:
            response = await legacy.client.post("/bubble", json=bubble)
            self.assertEqual(response.status, 200, await response.text())
        finally:
            await legacy.close()


class MediaCapabilityHttpTests(unittest.IsolatedAsyncioTestCase):
    """屏幕共享 / 远程控制：view→screen、control→control，且 request 必须验签。"""

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.server = await _Server(self.root, with_media=True).start()

    async def asyncTearDown(self):
        await self.server.close()
        self._tmp.cleanup()

    def _request_payload(self, capabilities=("view",)) -> tuple[dict, bytes]:
        payload = {"action": "request", "from": PEER,
                   "capabilities": list(capabilities),
                   "publicKey": _public_key()}
        return payload, model.dumps(payload)

    async def test_unsigned_request_still_needs_an_explicit_screen_grant(self):
        """v2.8.0：签名可选（官方客户端不签名），但能力授权这道门一步不松。

        旧断言是「无签名 -> 未知设备 403」。现在无签名的已配对 peer 在记录地址上
        能过 `_identify_peer`（配对 + 来源地址一致），却仍然拿不到屏幕共享：
        403 的 reason 从 ``unknown-source`` 变成 ``capability-not-granted: screen``。
        这不是放宽——真正的边界从「有没有签名」移到了「本机授权表」。
        """
        payload, _body = self._request_payload()
        response = await self.server.client.post(
            "/webrtc/v1/session", json=payload)
        detail = await response.text()
        self.assertEqual(response.status, 403, detail)
        body = json.loads(detail)
        self.assertEqual(body["error"], "capability-not-granted",
                         "无签名不再是拒绝理由，缺 screen 授权才是")
        self.assertIn("capability-not-granted: screen", body["detail"])

    async def test_request_denied_without_screen_grant(self):
        body = model.dumps(self._request_payload()[0])
        response = await self.server.client.post(
            "/webrtc/v1/session", data=body,
            headers=_signed(body, "/webrtc/v1/session"))
        payload = await response.json()
        self.assertEqual(response.status, 403, payload)
        self.assertEqual(payload["error"], "capability-not-granted")
        self.assertIn("capability-not-granted: screen", payload["detail"])

    async def test_request_allowed_after_screen_grant(self):
        self.server.store.grant(PEER, "screen")
        body = model.dumps(self._request_payload()[0])
        response = await self.server.client.post(
            "/webrtc/v1/session", data=body,
            headers=_signed(body, "/webrtc/v1/session"))
        payload = await response.json()
        self.assertEqual(response.status, 200, payload)
        self.assertEqual(payload["action"], "requested")

    async def test_legacy_pairing_cannot_use_the_media_face(self):
        """媒体面不做 legacy 降级：没有共享密钥的旧配对无法证明身份。

        「来源 IP 一致」在 DHCP 复用 / ARP 欺骗面前不是身份依据；这条通道
        （看屏幕 / 远程控制）必须 **签名身份 + 能力授权** 双满足。
        """
        legacy_root = self.root / "legacy-media"
        legacy_root.mkdir()
        legacy = await _Server(legacy_root, secret=None,
                               grants=("screen",), with_media=True).start()
        try:
            payload, _body = self._request_payload()
            response = await legacy.client.post("/webrtc/v1/session",
                                               json=payload)
            detail = await response.text()
            self.assertEqual(response.status, 403, detail)
            body = json.loads(detail)
            self.assertEqual(body["error"], "unknown-source")
            self.assertIn("unknown-peer-secret", body["detail"])
            self.assertNotIn(PEER, body["detail"])
        finally:
            await legacy.close()

    async def test_control_request_needs_control_grant(self):
        self.server.store.grant(PEER, "screen")
        body = model.dumps(self._request_payload(("view", "control"))[0])
        response = await self.server.client.post(
            "/webrtc/v1/session", data=body,
            headers=_signed(body, "/webrtc/v1/session"))
        payload = await response.json()
        self.assertEqual(response.status, 403, payload)
        self.assertIn("capability-not-granted: control", payload["detail"])

        self.server.store.grant(PEER, "control")
        body = model.dumps(self._request_payload(("view", "control"))[0])
        response = await self.server.client.post(
            "/webrtc/v1/session", data=body,
            headers=_signed(body, "/webrtc/v1/session"))
        self.assertEqual(response.status, 200, await response.text())

    async def test_unsigned_decision_from_the_recorded_address_is_identity_enough(self):
        """v2.8.0：decision 不再要求签名；漂移来源 / 未配对来源仍然 unknown-source。

        旧断言是「无签名 decision -> 403 unknown-source」。签名降级为可选后，身份
        来自「配对 + 记录地址 + 它确实是本会话的对端」，所以无签名 decision 在
        记录地址上被接受；而 (a) 记录地址漂移（特权通道拒绝）与 (b) 完全未配对
        的声称者仍然只能拿到 ``unknown-source``。
        """
        session = self.server.manager.request(PEER, ["view"])

        def _decision(sender: str = PEER) -> dict:
            return {"action": "decision", "from": sender,
                    "callId": session["callId"], "approve": True,
                    "capabilities": ["view"], "publicKey": _public_key(),
                    "expiresAt": int((time.time() + 600) * 1000)}

        # (1) 记录地址 + 已配对：无签名也认，decision 被接受。
        accepted = await self.server.client.post("/webrtc/v1/session",
                                                json=_decision())
        payload = await accepted.json()
        self.assertEqual(accepted.status, 200, payload)
        self.assertEqual(payload["action"], "approved")

        # (2) 未配对的声称者：身份不成立，只回「未知设备（来源 …）」。
        stranger = await self.server.client.post("/webrtc/v1/session",
                                                 json=_decision("ghost-fp"))
        detail = await stranger.text()
        self.assertEqual(stranger.status, 403, detail)
        self.assertEqual(json.loads(detail)["error"], "unknown-source")
        self.assertIn("未知设备（来源", json.loads(detail)["detail"])

    async def test_drifted_decision_is_unknown_source(self):
        """地址漂移的 decision 仍被拒：特权通道不因「无签名可选」而接受弱身份。"""
        session = self.server.manager.request(PEER, ["view"])
        # 记录地址挪到别处，制造漂移现场（真实来源仍是 127.0.0.1）。
        self.server.store.upsert_device(PEER, alias="PHONE",
                                        ip="10.10.200.54", port=8891)
        decision = {"action": "decision", "from": PEER,
                    "callId": session["callId"], "approve": True,
                    "capabilities": ["view"], "publicKey": _public_key(),
                    "expiresAt": int((time.time() + 600) * 1000)}
        response = await self.server.client.post("/webrtc/v1/session",
                                                json=decision)
        detail = await response.text()
        self.assertEqual(response.status, 403, detail)
        body = json.loads(detail)
        self.assertEqual(body["error"], "unknown-source")
        self.assertIn("address-drift-needs-repair", body["detail"])
        # 特权通道的拒绝不得改写记录地址
        self.assertEqual(
            self.server.store.con.execute(
                "SELECT ip FROM persistence_devices WHERE fingerprint=?",
                (PEER,)).fetchone()[0], "10.10.200.54")

    async def test_control_events_stop_after_revoke(self):
        """远程控制是持续能力：撤销授权必须立刻掐断正在进行的控制。"""
        self.server.store.grant(PEER, "screen")
        self.server.store.grant(PEER, "control")
        session = self.server.manager.request(
            PEER, ["view", "control"], incoming=True,
            peer_public_key=_public_key())
        self.server.manager.approve(session["callId"], ["view", "control"])
        # 会话进入 active 后 control 事件才允许被处理；此时撤销授权必须立刻生效。
        self.server.manager.require(session["callId"]).state = "active"
        self.server.store.revoke_grant(PEER, "control")
        from flixcli.media_session import SessionError
        with self.assertRaises(SessionError) as raised:
            self.server.manager.handle_control(
                session["callId"], {"type": "mouse", "seq": 0})
        self.assertEqual(raised.exception.kind, "capability-not-granted")


class PairSecretOriginHttpTests(unittest.IsolatedAsyncioTestCase):
    """密钥来源分级 + 明文信道不泄露：响应体永远不出现 64 hex 密钥。"""

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.server = await _Server(self.root, secret=None).start()

    async def asyncTearDown(self):
        await self.server.close()
        self._tmp.cleanup()

    async def _pair(self, *, extra_secret: str = "", accept: bool = True):
        intent = model.pair_intent("client-fp", ME,
                                   self.server.store.own_pair_key())
        if not accept:
            intent["extra"]["accept"] = False
        if extra_secret:
            intent["extra"][secure_channel.PAIR_EXTRA_SECRET] = extra_secret
        return await self.server.client.post("/intent",
                                            data=model.dumps(intent),
                                            headers={"Content-Type":
                                                     "application/json"})

    async def test_want_secret_path_never_echoes_a_key(self):
        response = await self._pair(extra_secret=NEW_SECRET)
        text = await response.text()
        self.assertEqual(response.status, 200)
        self.assertEqual(text, "{0: success}")
        self.assertNotRegex(text, r"[0-9a-f]{64}")
        self.assertEqual(self.server.store.pair_secret("client-fp"), NEW_SECRET)
        self.assertEqual(self.server.store.pair_secret_origin("client-fp"),
                         "http")

    async def test_rejected_pairing_never_echoes_a_key(self):
        response = await self._pair(extra_secret=NEW_SECRET, accept=False)
        text = await response.text()
        self.assertEqual(response.status, 200)
        self.assertNotRegex(text, r"[0-9a-f]{64}")

    async def test_qr_secret_is_strong_and_single_use(self):
        self.server.store.remember_qr_secret(NEW_SECRET)
        response = await self._pair(extra_secret=NEW_SECRET)
        self.assertEqual(response.status, 200)
        self.assertNotRegex(await response.text(), r"[0-9a-f]{64}")
        self.assertEqual(self.server.store.pair_secret_origin("client-fp"), "qr")
        self.assertFalse(self.server.store.consume_qr_secret(NEW_SECRET),
                         "二维码密钥必须一次性")


class TrustCliTests(unittest.TestCase):
    """`flix trust`：授权入口（Lead 真机验证要用它）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = self.root / "db.sqlite"
        self.store = Store(self.db)
        self.store.upsert_device(PEER, alias="PHONE", ip="192.168.1.9", port=8891)
        self.store.add_pair(PEER, "1234")

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def _run(self, argv: list[str]) -> tuple[int, dict]:
        out = io.StringIO()
        # 每个 CLI 调用自己开一个 Store 并 close（与真实 CLI 一致），断言用
        # 上面这个只读/预置用的连接 —— 同一 sqlite，WAL 下互不干扰。
        with mock.patch("flixcli.cli.Store", lambda: Store(self.db)), \
                contextlib.redirect_stdout(out):
            code = cli_main(argv)
        text = out.getvalue().strip()
        return code, (json.loads(text) if text else {})

    def test_allow_then_revoke(self):
        code, payload = self._run(["trust", PEER, "--allow", "exec,screen",
                                   "--json"])
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["granted"], ["exec", "screen"])
        self.assertEqual(self.store.grants(PEER),
                         ["message", "exec", "screen"])

        code, payload = self._run(["trust", PEER, "--revoke", "--allow",
                                   "exec", "--json"])
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["revoked"], ["exec"])
        self.assertFalse(self.store.has_grant(PEER, "exec"))

    def test_revoke_all_privileged_by_default(self):
        for capability in ("exec", "screen", "control"):
            self.store.grant(PEER, capability)
        code, payload = self._run(["trust", PEER, "--revoke", "--json"])
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["revoked"], ["exec", "screen", "control"])
        self.assertEqual(self.store.grants(PEER), ["message"])

    def test_list_shows_matrix(self):
        self.store.grant(PEER, "exec")
        code, rows = self._run(["trust", "--list", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["fingerprint"], PEER)
        self.assertEqual(rows[0]["grants"], ["message", "exec"])

    def test_unknown_device_is_an_error(self):
        code, payload = self._run(["trust", "not-a-device", "--allow",
                                   "exec", "--json"])
        self.assertEqual(code, 2, payload)
        self.assertEqual(payload["error"], "unknown-device")

    def test_bad_capability_is_an_error(self):
        code, payload = self._run(["trust", PEER, "--allow", "root", "--json"])
        self.assertEqual(code, 1, payload)
        self.assertEqual(payload["error"], "bad-capability")
        self.assertEqual(self.store.grants(PEER), ["message"])

    def test_resolve_by_ip(self):
        code, payload = self._run(["trust", "192.168.1.9", "--allow", "exec",
                                   "--json"])
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["fingerprint"], PEER)

    def test_qrcode_link_carries_a_strong_origin_secret(self):
        out = io.StringIO()
        with mock.patch("flixcli.cli.Store", lambda: Store(self.db)), \
                contextlib.redirect_stdout(out):
            code = cli_main(["qrcode", "--link", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue().strip())
        link = payload["link"]
        self.assertIn("rd_secret=", link)
        secret = link.split("rd_secret=", 1)[1].split("&", 1)[0]
        self.assertTrue(secure_channel.is_secret(secret), secret)
        self.assertEqual(payload["secretOrigin"], "qr")
        row = self.store.con.execute(
            "SELECT COUNT(*) FROM qr_pair_secrets WHERE secret=?",
            (secret,)).fetchone()
        self.assertEqual(row[0], 1, "二维码密钥必须先记在本机，配对回传时验明正身")


if __name__ == "__main__":
    unittest.main()
