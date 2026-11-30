"""v2.8.0 身份模型的安全不变量（本版安全底线，缺一不可）。

背景：用户明确要求「不要配对密钥，局域网内自动扫描就配对好，并且要和官方
Flix 通信」。官方客户端实测没有共享密钥 / 没有签名头 / 配对码也不校验，因此
``server._identify_peer`` 改成「配对即身份 + 密钥可选增强」，安全边界整体上移
到 ``capability_grants``（配对只给 message；exec / screen / control 必须本机
显式授予）。**放宽的是签名与地址漂移，不放宽能力授权。**

本文件把五条不变量钉死（任何一条变红都代表安全边界被悄悄改掉了）：

  a. 已配对 + 已授予 exec + **签名错误** -> 403 ``bad-signature``（坏签名不许降级）；
  b. 已配对 + **未授予** exec + 地址一致 -> 403 ``capability-not-granted``；
  c. 已配对 + 已授予 exec + **地址漂移** -> 403 ``address-drift-needs-repair``，
     且 ``persistence_devices.ip`` 未被改写（特权通道不自愈）；
  d. 已配对 + 未授予 screen -> ``/webrtc/v1/session`` request 403
     ``capability-not-granted``；授予后 200；
  e. 公网来源（``93.184.216.34``；不要用 203.0.113.x，Python 的 ipaddress 把它
     当 private）即使已配对 -> 基础通道也**不**自愈、拒绝。
"""
from __future__ import annotations

import base64
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from flixcli import model, secure_channel, server
from flixcli.config import Store
from flixcli.media_session import SessionManager

PEER = "d8c6383e-65a9-48d8-82b2-82afc57b0fde"
ME = "0f1e2d3c-4b5a-4697-8879-aabbccddeeff"
SECRET = "0123456789abcdef" * 4
WRONG_SECRET = "fedcba9876543210" * 4
STALE_IP = "192.168.137.1"          # 配对时记录的地址
# 模拟公网来源。**不能用 203.0.113.7（TEST-NET-3）**：Python 的
# ``ipaddress.IPv4Address.is_private`` 把 192.0.2.0/24、198.51.100.0/24、
# 203.0.113.0/24 这些文档网段也算 private（IANA special-purpose），而
# ``server._is_private_remote`` 正是用 is_private/is_link_local 判定的。
# 93.184.216.34 是 example.com 的公网地址，is_private=False。
PUBLIC_SOURCE = "93.184.216.34"


def _signed(body: bytes, path: str, *, secret: str = SECRET,
            fingerprint: str = PEER, method: str = "POST") -> dict[str, str]:
    return {**secure_channel.signature_headers(
                secret, method=method, path=path, body=body,
                fingerprint=fingerprint),
            "Content-Type": "application/json"}


def _public_key() -> str:
    return base64.urlsafe_b64encode(b"\x01" * 32).decode().rstrip("=")


def _recorded_ip(store: Store, fingerprint: str = PEER) -> str:
    row = store.con.execute(
        "SELECT COALESCE(ip,'') FROM persistence_devices WHERE fingerprint=?",
        (fingerprint,)).fetchone()
    return row[0] if row else ""


class _Receiver:
    """临时接收器：真实 make_app + 临时库 + aiohttp TestServer（临时端口）。"""

    def __init__(self, root: Path, *, peer_ip: str = "127.0.0.1",
                 secret: str | None = SECRET, grants: tuple[str, ...] = (),
                 with_media: bool = False):
        self.store = Store(root / "db.sqlite")
        (root / "downloads").mkdir(exist_ok=True)
        self.store.set_pref("saveDir", str(root / "downloads"))
        self.store.upsert_device(PEER, alias="PHONE", ip=peer_ip, port=8891)
        self.store.add_pair(PEER, "1234")
        for capability in grants:
            self.store.grant(PEER, capability)
        if secret:
            self.store.set_pair_secret(PEER, secret)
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

    def shell_intent(self, sid: str = "sid-a", command: str = "echo pwn") -> dict:
        return model.shell_intent(PEER, ME, sid, command, 5)


class _FakeRequest:
    """给 ``_identify_peer`` 用的最小请求桩：只为了把一个**公网**来源喂进去。

    aiohttp 的测试客户端只能从 127.0.0.1 发起连接，而公网来源正是本组不变量
    要验证的输入，所以这里直接对身份函数做单元级调用（走的是同一份真实代码，
    没有 mock 掉任何判定逻辑）。
    """

    def __init__(self, remote: str, *, method: str = "POST",
                 path: str = "/bubble", headers=None):
        self.remote = remote
        self.method = method
        self.path = path
        self.headers = headers if headers is not None else {}

    async def read(self) -> bytes:
        return b""


class IdentityInvariantTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        secure_channel.NONCES.clear()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.started: list[_Receiver] = []

    async def asyncTearDown(self):
        for receiver in self.started:
            await receiver.close()
        self.started.clear()
        secure_channel.NONCES.clear()
        self._tmp.cleanup()

    async def _start(self, name: str = "main", **kwargs) -> _Receiver:
        root = self.root / name
        root.mkdir(exist_ok=True)
        receiver = await _Receiver(root, **kwargs).start()
        self.started.append(receiver)
        return receiver

    # --- a. 坏签名不许降级 ------------------------------------------------
    async def test_a_bad_signature_is_refused_even_with_exec_granted(self):
        """已配对 + 已授予 exec + 签名错误 -> 403 bad-signature。

        v2.8.0 允许「没有签名」，但绝不允许「有签名却验不过就换弱路径」——
        否则攻击者发一个坏签名就能把请求降级到只看地址。
        """
        receiver = await self._start(grants=("exec",), secret=SECRET)
        body = model.dumps(receiver.shell_intent("sid-a", "echo should-not-run"))
        response = await receiver.client.post(
            "/intent", data=body,
            headers=_signed(body, "/intent", secret=WRONG_SECRET))
        detail = await response.text()
        self.assertEqual(response.status, 403, detail)
        self.assertIn(secure_channel.BAD_SIGNATURE, detail)
        self.assertEqual(receiver.store.shell_audit(), [],
                         "坏签名的命令不得执行、不得留审计行")

    # --- b. 能力授权才是门 -------------------------------------------------
    async def test_b_no_exec_grant_from_the_recorded_address_is_refused(self):
        """已配对 + 未授予 exec + 地址一致 -> 403 capability-not-granted。

        地址一致、甚至带合法签名都只是**身份**；exec 必须本机显式授予。
        """
        for index, secret in enumerate((None, SECRET)):
            with self.subTest(secret=secret):
                receiver = await self._start(
                    f"no-grant-{index}", secret=secret, grants=())
                body = model.dumps(receiver.shell_intent(
                    f"sid-b-{index}", "echo should-not-run"))
                headers = {"Content-Type": "application/json"}
                if secret:
                    headers = _signed(body, "/intent")
                response = await receiver.client.post("/intent", data=body,
                                                      headers=headers)
                detail = await response.text()
                self.assertEqual(response.status, 403, detail)
                self.assertIn("capability-not-granted: exec", detail)
                self.assertEqual(receiver.store.shell_audit(), [])

    # --- c. 特权通道：地址漂移不自愈、不写回 --------------------------------
    async def test_c_exec_granted_but_drifted_address_is_refused_and_never_rewritten(self):
        """已配对 + 已授予 exec + 地址漂移 -> 403 address-drift-needs-repair。

        特权通道（rdShell / PTY）不做基础通道那套「私有来源自愈」：记录地址一个
        字节都不能改，否则「知道 fingerprint + 换地址」就能拿到执行能力。
        """
        for index, secret in enumerate((None, SECRET)):
            with self.subTest(secret=secret):
                receiver = await self._start(
                    f"drift-{index}", secret=secret, grants=("exec",),
                    peer_ip=STALE_IP)
                body = model.dumps(receiver.shell_intent(
                    f"sid-c-{index}", "echo should-not-run"))
                # 无论 peer 有没有密钥，这里都**不发签名**：只能退回弱身份路径，
                # 而特权通道在地址漂移时必须拒绝。
                response = await receiver.client.post(
                    "/intent", data=body,
                    headers={"Content-Type": "application/json"})
                detail = await response.text()
                self.assertEqual(response.status, 403, detail)
                self.assertIn(server.ADDRESS_DRIFT_NEEDS_REPAIR, detail)
                self.assertEqual(_recorded_ip(receiver.store), STALE_IP,
                                 "特权通道的拒绝不得改写 persistence_devices.ip")
                self.assertEqual(receiver.store.shell_audit(), [])

    # --- d. screen 能力：request 未授予 403 / 授予后 200 --------------------
    async def test_d_screen_request_needs_the_screen_grant(self):
        """已配对 + 未授予 screen -> /webrtc/v1/session request 403；授予后 200。

        无签名也走到这里（官方客户端不签名），说明拒绝理由来自**能力表**而不是
        签名缺失。
        """
        receiver = await self._start(with_media=True, secret=SECRET, grants=())
        payload = {"action": "request", "from": PEER,
                   "capabilities": ["view"], "publicKey": _public_key()}
        denied = await receiver.client.post("/webrtc/v1/session", json=payload)
        detail = await denied.text()
        self.assertEqual(denied.status, 403, detail)
        self.assertIn("capability-not-granted: screen", detail)

        receiver.store.grant(PEER, "screen")
        allowed = await receiver.client.post("/webrtc/v1/session", json=payload)
        allowed_payload = await allowed.json()
        self.assertEqual(allowed.status, 200, allowed_payload)
        self.assertEqual(allowed_payload["action"], "requested")

    # --- e. 公网来源永不信任 -----------------------------------------------
    async def test_e_public_source_is_never_healed_even_when_paired(self):
        """公网来源即使已配对：基础通道也不自愈、拒绝，且地址不被改写。

        私有网段自愈是给局域网 / USB 回环用的；公网来源如果也能自愈，等于把
        「知道 fingerprint」升级成「从任何地方冒充」。
        """
        public_root = self.root / "public"
        public_root.mkdir(exist_ok=True)
        store = Store(public_root / "db.sqlite")
        try:
            store.upsert_device(PEER, alias="PHONE", ip=STALE_IP, port=8891)
            store.add_pair(PEER, "1234")
            ident = {"fingerprint": ME, "alias": "me"}
            for sensitive in (False, True):
                with self.subTest(sensitive=sensitive):
                    request = _FakeRequest(PUBLIC_SOURCE)
                    trusted, detail = await server._identify_peer(
                        store, request, PEER, ident=ident, sensitive=sensitive)
                    self.assertFalse(trusted, detail)
                    self.assertIn(server.ADDRESS_DRIFT_NEEDS_REPAIR, detail)
                    self.assertEqual(_recorded_ip(store), STALE_IP,
                                     "公网来源不得改写记录地址")
        finally:
            store.close()

    def test_e_private_range_classification(self):
        """``_is_private_remote`` 的边界：只放行 RFC1918 + 链路本地 + 回环。"""
        for private in ("127.0.0.1", "192.168.1.20", "10.10.200.54",
                        "172.16.5.4", "169.254.10.2"):
            self.assertTrue(server._is_private_remote(private), private)
        for public in (PUBLIC_SOURCE, "8.8.8.8", "1.1.1.1", "", "not-an-ip"):
            self.assertFalse(server._is_private_remote(public), public)


if __name__ == "__main__":
    unittest.main()
