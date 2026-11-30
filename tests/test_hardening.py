"""Regression tests for the 2026-11 audit hardening.

Each test replays an attack that succeeded on v2.2.1 or pins a fix whose
absence was reproduced on a live daemon.
"""
from __future__ import annotations

import importlib.metadata
import json
import tempfile
import unittest
import uuid
from pathlib import Path

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from flixcli import __version__, default_iface_ip, is_virtual_ip
from flixcli.config import Store
from flixcli.model import (ACTION_ASK_PAIR, ACTION_CLIPBOARD, ACTION_SHELL,
                           BUBBLE_TEXT)
from flixcli.pairgate import PairGate
from flixcli.server import ADDRESS_DRIFT_NEEDS_REPAIR, make_app
from flixcli.webapp import make_web_app

ME = {"fingerprint": "self-fp", "alias": "me", "deviceModel": "Windows"}
PEER = "peer-fp"


def _store(root: Path) -> Store:
    store = Store(root / "db.sqlite")
    store.set_pref("saveDir", str(root / "downloads"))
    return store


def _recorded_ip(store: Store, fingerprint: str) -> str:
    row = store.con.execute(
        "SELECT COALESCE(ip,'') FROM persistence_devices WHERE fingerprint=?",
        (fingerprint,)).fetchone()
    return row[0] if row else ""


class PairingHardeningTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = _store(self.root)
        # 固定本机配对码，"0000" 一定是错码。
        self.store.set_pref("device_pair_key", "4321")
        # v2.8.0：默认开关全开（入站局域网零交互配对生效）。需要人工门禁的
        # 用例在各自用例里显式关开关；直配用例见 test_auto_connect.py。
        self.gate = PairGate(timeout=1.0)
        self.client = TestClient(TestServer(make_app(
            self.store, ME, lambda *_: None, pair_gate=self.gate)))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.store.close()
        self._tmp.cleanup()

    async def test_ask_without_correct_code_waits_for_operator(self):
        """v2.8.0 契约：局域网私有网段零交互配对（官方不校验配对码），
        安全边界改由 capability_grants 承担。

        旧断言：错码 + 来源 127.0.0.1 → 挂起等操作员**拒绝**。
        新断言：来源是私有网段（TestClient 从 127.0.0.1 发起）+ verifyDevice
        命中本机 → 直接配对回 ``{0: success}``，pair_gate 根本不会被打开，
        不存在「等操作员」这一步。残余风险：同网段任意主机可自称任意指纹
        完成配对；因此同时钉住安全底线——配对只授予 message。

        （用例名沿用旧契约；断言已按 v2.8.0 改写。）
        """
        r = await self.client.post("/intent", json={
            "action": ACTION_ASK_PAIR, "deviceId": "attacker",
            "extra": {"verifyDevice": ME["fingerprint"], "verifyCode": "0000"}})
        self.assertEqual(r.status, 200)
        self.assertEqual(await r.text(), "{0: success}")
        self.assertTrue(self.store.is_paired("attacker"))
        self.assertEqual(self.gate.pending(), [],
                         "局域网直配不得在 pair_gate 留下待批准项")
        self.assertFalse(self.gate.approve("attacker", False),
                         "没有挂起项可批准：证明流程完全绕过了人工门禁")
        self.assertEqual(self.store.grants("attacker"), ["message"])
        for capability in ("exec", "screen", "control"):
            self.assertFalse(self.store.has_grant("attacker", capability),
                             f"配对不得顺带授予 {capability}")

    async def test_ask_without_code_pairs_after_operator_approval(self):
        """v2.8.0 契约：局域网私有网段零交互配对（官方不校验配对码），
        安全边界改由 capability_grants 承担。

        旧断言：错码 → 操作员在 pair_gate 批准后才配对。
        新断言：私有网段直配，**不需要也不经过**操作员批准；pair_gate 没有
        任何可批准项（approve 返回 False），配对已在请求返回时落库。
        风险边界同 test_ask_without_correct_code_waits_for_operator：只给
        message。

        （用例名沿用旧契约；断言已按 v2.8.0 改写。）
        """
        r = await self.client.post("/intent", json={
            "action": ACTION_ASK_PAIR, "deviceId": "attacker",
            "extra": {"verifyDevice": ME["fingerprint"], "verifyCode": "0000"}})
        self.assertIn("0: success", await r.text())
        self.assertTrue(self.store.is_paired("attacker"),
                        "直配必须在响应返回时已完成，不依赖迟到的批准")
        self.assertFalse(self.gate.approve("attacker", True),
                         "pair_gate 不应存在可批准的挂起项")
        self.assertEqual(self.store.grants("attacker"), ["message"])

    async def test_ask_with_own_code_pairs_and_records_source(self):
        r = await self.client.post("/intent", json={
            "action": ACTION_ASK_PAIR, "deviceId": "attacker",
            "extra": {"verifyDevice": ME["fingerprint"],
                      "verifyCode": self.store.own_pair_key()}})
        self.assertIn("0: success", await r.text())
        self.assertTrue(self.store.is_paired("attacker"))
        row = self.store.con.execute(
            "SELECT ip FROM persistence_devices WHERE fingerprint='attacker'"
        ).fetchone()
        self.assertEqual(row[0], "127.0.0.1")

    async def test_confirm_from_unknown_source_is_rejected(self):
        r = await self.client.post("/intent", json={
            "action": "confirmPairDevice", "deviceId": "stranger",
            "extra": {"verifyDevice": "stranger", "verifyCode": "1234",
                      "accept": "true"}})
        self.assertIn("302", await r.text())
        self.assertFalse(self.store.is_paired("stranger"))

    async def test_confirm_from_known_source_is_accepted(self):
        self.store.upsert_device("stranger", ip="127.0.0.1")
        r = await self.client.post("/intent", json={
            "action": "confirmPairDevice", "deviceId": "stranger",
            "extra": {"verifyDevice": "stranger", "verifyCode": "1234",
                      "accept": "true"}})
        self.assertIn("0: success", await r.text())
        self.assertTrue(self.store.is_paired("stranger"))


class MessageHardeningTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = _store(self.root)
        self.client = TestClient(TestServer(make_app(
            self.store, ME, lambda *_: None)))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.store.close()
        self._tmp.cleanup()

    def _bubble(self, sender: str) -> dict:
        return {"id": str(uuid.uuid4()), "from": sender, "to": ME["fingerprint"],
                "type": BUBBLE_TEXT, "time": 1, "groupId": "",
                "content": "hello"}

    async def test_unpaired_bubble_is_rejected(self):
        r = await self.client.post("/bubble", json=self._bubble("stranger"))
        self.assertEqual(r.status, 403)
        self.assertEqual(self.store.bubbles(), [])

    async def test_paired_but_wrong_source_is_rejected(self):
        """v2.8.0 契约：局域网私有网段零交互配对（官方不校验配对码），
        安全边界改由 capability_grants 承担。

        地址漂移不再一刀切拒绝，而是按通道分级：
          * **特权通道**（rdShell/PTY/webrtc，sensitive=True）漂移一律
            403 ``address-drift-needs-repair``，且**绝不写回**记录地址——否则
            「知道 fingerprint + 换个来源地址」就能拿到执行能力；
          * **基础通道**（bubble/file/clipboard/group）在私有网段漂移时
            **自愈并放行**。这是 v2.8.0 有意的取舍：官方客户端没有密钥，不自愈
            就永远连不上。残余风险：同网段主机可冒充某已配对设备发消息/传文件
            （消息级冒充），敏感能力仍由授权表挡住。
        """
        self.store.add_pair(PEER, "1234")
        self.store.upsert_device(PEER, ip="10.9.9.9")
        self.store.grant(PEER, "exec")

        # 1) 特权通道：已配对 + 已授予 exec，但来源地址漂移 -> 403 且地址不改写。
        shell = {"action": ACTION_SHELL, "deviceId": PEER,
                 "extra": {"id": "x1", "command": "echo SHOULD-NOT-RUN"}}
        r = await self.client.post("/intent", json=shell)
        detail = await r.text()
        self.assertEqual(r.status, 403, detail)
        self.assertIn(ADDRESS_DRIFT_NEEDS_REPAIR, detail)
        self.assertEqual(_recorded_ip(self.store, PEER), "10.9.9.9",
                         "特权通道拒绝时不得把记录地址改到来源地址")
        self.assertEqual(self.store.shell_audit(), [],
                         "被拒的特权请求不得执行、不得留审计行")

        # 2) 基础通道：同一漂移来源的 bubble 自愈并放行（有意放开，风险见
        #    docstring）。
        r = await self.client.post("/bubble", json=self._bubble(PEER))
        self.assertEqual(r.status, 200)
        self.assertEqual(len(self.store.bubbles()), 1)
        self.assertEqual(_recorded_ip(self.store, PEER), "127.0.0.1",
                         "基础通道在私有网段漂移时应写回新地址")

    async def test_paired_from_known_source_is_accepted(self):
        self.store.add_pair(PEER, "1234")
        self.store.upsert_device(PEER, ip="127.0.0.1")
        r = await self.client.post("/bubble", json=self._bubble(PEER))
        self.assertEqual(r.status, 200)
        self.assertEqual(len(self.store.bubbles()), 1)

    async def test_clipboard_from_unpaired_is_rejected(self):
        clipped: list[str] = []

        async def setter(text: str) -> None:
            clipped.append(text)

        self.client.server.app  # keep reference; rebuild with a setter
        app = make_app(self.store, ME, lambda *_: None,
                       clipboard_setter=setter)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            r = await client.post("/intent", json={
                "action": ACTION_CLIPBOARD, "deviceId": "stranger",
                "extra": {"text": json.dumps({"text": "evil"})}})
            self.assertEqual(r.status, 403)
            self.assertEqual(clipped, [])
        finally:
            await client.close()

    async def test_rd_shell_requires_paired_and_matching_source(self):
        self.store.add_pair(PEER, "1234")
        self.store.upsert_device(PEER, ip="10.9.9.9")
        # 配对 + 地址一致还不够：rdShell 还需要本机显式授予 exec。
        self.store.grant(PEER, "exec")
        payload = {"action": ACTION_SHELL, "deviceId": PEER,
                   "extra": {"id": "x1", "command": "echo HARDENED"}}
        r = await self.client.post("/intent", json=payload)
        self.assertEqual(r.status, 403)

        self.store.con.execute(
            "UPDATE persistence_devices SET ip='127.0.0.1' WHERE fingerprint=?",
            (PEER,))
        self.store.con.commit()
        r = await self.client.post("/intent", json=payload)
        self.assertEqual(r.status, 200)
        self.assertIn("HARDENED", await r.text())


class WebHardeningTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = _store(self.root)
        app, _push = make_web_app(
            self.store, ME, lambda *_: None,
            lambda: str(self.root / "downloads"), 8891)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.store.close()
        self._tmp.cleanup()

    async def test_upload_filename_cannot_escape_save_dir(self):
        # Raw multipart body: aiohttp's client percent-encodes slashes, so the
        # real daemon (and curl-style clients) is what reaches the handler.
        boundary = "----flixtest"
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; '
            'filename="../../evil.txt"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode() + b"evil" + f"\r\n--{boundary}--\r\n".encode()
        r = await self.client.post(
            f"/upload?pin={self.store.own_web_pin()}", data=body,
            headers={"Content-Type":
                     f"multipart/form-data; boundary={boundary}"})
        # Either reject it or flatten to the basename — never escape.
        self.assertIn(r.status, (200, 400))
        self.assertFalse((self.root / "evil.txt").exists())
        self.assertFalse((self.root.parent / "evil.txt").exists())
        if r.status == 200:
            self.assertTrue(
                (self.root / "downloads" / "evil.txt").exists(),
                "sanitized file must stay inside saveDir")

    async def test_upload_normal_name_still_works(self):
        form = FormData()
        form.add_field("file", b"ok", filename="ok.txt",
                       content_type="application/octet-stream")
        r = await self.client.post(
            f"/upload?pin={self.store.own_web_pin()}", data=form)
        self.assertEqual(r.status, 200)
        self.assertTrue((self.root / "downloads" / "ok.txt").exists())

    async def test_pin_probing_is_throttled_on_get_route(self):
        for _ in range(10):
            r = await self.client.get("/0000", allow_redirects=False)
            self.assertEqual(r.status, 302)
        pin = self.store.own_web_pin()
        r = await self.client.get(f"/{pin}", allow_redirects=False)
        # Throttled even with the right PIN: the counter is per source.
        self.assertEqual(r.status, 302)


class InterfaceAndVersionTests(unittest.TestCase):
    def test_version_comes_from_package_metadata(self):
        self.assertEqual(__version__, importlib.metadata.version("flixcli"))

    def test_virtual_ranges_are_never_lan_interfaces(self):
        for ip in ("198.18.0.1", "100.64.0.1", "169.254.1.1", "127.0.0.1"):
            self.assertTrue(is_virtual_ip(ip), ip)

    def test_vmware_and_hyperv_adapters_are_not_lan_interfaces(self):
        import flixcli

        names = {15: "VMware Network Adapter VMnet1 VMware Virtual Ethernet",
                 24: "vEthernet (Default Switch) Hyper-V Virtual Ethernet",
                 4: "WLAN Intel(R) Wi-Fi 6E AX211",
                 18: "以太网 Realtek PCIe GbE Family Controller"}
        orig_names, orig_rows = flixcli._win_adapter_names, flixcli._win_ipv4_rows
        flixcli._win_adapter_names = lambda: names
        flixcli._win_ipv4_rows = lambda: [
            ("192.168.73.1", "255.255.255.0", 15),
            ("172.18.80.1", "255.255.240.0", 24),
            ("192.168.237.7", "255.255.254.0", 4),
            ("192.168.50.1", "255.255.255.0", 18),
        ]
        flixcli._ADAPTER_CACHE = (0.0, {})
        try:
            excluded = dict(flixcli.virtual_interfaces())
            self.assertIn("192.168.73.1", excluded)
            self.assertIn("172.18.80.1", excluded)
            self.assertNotIn("192.168.237.7", excluded)
            self.assertNotIn("192.168.50.1", excluded)
        finally:
            flixcli._win_adapter_names = orig_names
            flixcli._win_ipv4_rows = orig_rows
            flixcli._ADAPTER_CACHE = (0.0, {})

    def test_interface_choice_sticks_instead_of_chasing_the_route(self):
        import flixcli

        orig_names, orig_rows = flixcli._win_adapter_names, flixcli._win_ipv4_rows
        orig_routed, orig_gw, orig_last = (flixcli._routed_ip,
                                           flixcli._gateway_ifindexes,
                                           flixcli._last_iface)
        orig_override = flixcli._local_ip_override
        names = {4: "WLAN Intel(R) Wi-Fi 6E AX211",
                 15: "VMware Network Adapter VMnet1 VMware Virtual"}
        flixcli._win_adapter_names = lambda: names
        flixcli._win_ipv4_rows = lambda: [
            ("192.168.73.1", "255.255.255.0", 15),
            ("192.168.237.7", "255.255.254.0", 4),
        ]
        flixcli._gateway_ifindexes = lambda: {4}
        flixcli._local_ip_override = ""
        flixcli._ADAPTER_CACHE = (0.0, {})
        flixcli._last_iface = ""
        try:
            flixcli._routed_ip = lambda: "192.168.237.7"
            self.assertEqual(flixcli.default_iface_ip(), "192.168.237.7")
            # Wi-Fi blinks and the OS now routes through VMware: the announce
            # must not move onto a link no phone shares.
            flixcli._routed_ip = lambda: "192.168.73.1"
            self.assertEqual(flixcli.default_iface_ip(), "192.168.237.7")
        finally:
            flixcli._win_adapter_names = orig_names
            flixcli._win_ipv4_rows = orig_rows
            flixcli._routed_ip = orig_routed
            flixcli._gateway_ifindexes = orig_gw
            flixcli._last_iface = orig_last
            flixcli._local_ip_override = orig_override
            flixcli._ADAPTER_CACHE = (0.0, {})

    def test_tun_is_skipped_even_with_a_slash_30_mask(self):
        import flixcli

        def fake_table():
            return [("198.18.0.1", "255.255.255.252"),
                    ("10.37.73.198", "255.255.255.0")]

        orig_table, orig_routed = flixcli._win_ipv4_table, flixcli._routed_ip
        orig_gw = flixcli._gateway_ifindexes
        flixcli._win_ipv4_table = fake_table
        flixcli._routed_ip = lambda: "198.18.0.1"
        flixcli._gateway_ifindexes = lambda: set()
        try:
            self.assertEqual(default_iface_ip(), "10.37.73.198")
        finally:
            (flixcli._win_ipv4_table, flixcli._routed_ip,
             flixcli._gateway_ifindexes) = orig_table, orig_routed, orig_gw


if __name__ == "__main__":
    unittest.main()
