"""Auto-connect: discovery -> pairing with no operator in the loop.

v2.8.0 契约（用户决策 + 官方互通）：局域网私有网段内的 ``askPairDevice``
在 ``verifyDevice`` 匹配本机指纹时**零交互直接配对**并回 ``{0: success}``，
官方 Flix 客户端实测不校验配对码、没有签名头，所以配对码与 /ping_v2 反证
都不再是配对的必要条件。**配对即身份，安全边界改由 capability_grants 承担**：
配对只自动授予 ``message``，``exec``/``screen``/``control`` 必须本机显式授予；
特权路由（rdShell/PTY）地址漂移仍 403。本文件保留旧用例名，断言已全部按新
契约改写（用例名见各 docstring 说明）。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from flixcli import model
from flixcli.config import Store
from flixcli.pairgate import PairGate
from flixcli.server import make_app


def _ask(auto=True, code="0000"):
    return model.pair_intent("peer-fp", "me-fp", code, auto=auto)


class PrefTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "db.sqlite")

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def test_default_is_on(self):
        self.assertTrue(self.store.auto_connect_enabled())
        self.assertTrue(self.store.auto_connect_enabled("any-fp"))

    def test_global_off(self):
        self.store.set_auto_connect(False)
        self.assertFalse(self.store.auto_connect_enabled())
        self.assertFalse(self.store.auto_connect_enabled("any-fp"))

    def test_per_device_override(self):
        self.store.set_auto_connect(False)
        self.store.set_auto_connect(True, "trusted-fp")
        self.assertTrue(self.store.auto_connect_enabled("trusted-fp"))
        self.assertFalse(self.store.auto_connect_enabled("other-fp"))
        self.store.set_auto_connect(False, "trusted-fp")
        self.assertFalse(self.store.auto_connect_enabled("trusted-fp"))


class AutoPairServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "db.sqlite")
        # 固定本机配对码，"0000" 一定是错码（避免随机码恰好等于 0000 的 1/10000
        # 偶发绿/红）。
        self.store.set_pref("device_pair_key", "4321")
        self.ident = {"fingerprint": "me-fp", "alias": "me"}
        self.store.upsert_device("peer-fp", alias="PEER", port=18991,
                                 version=1, ip="127.0.0.1", os_name="windows")
        self.store.con.commit()
        # fast_timeout 调小：走「人工批准」路径的用例只验证 301+gate 打开，
        # 不需要真等 6 秒。
        self.gate = PairGate(timeout=1.0, fast_timeout=0.1)
        self.app = make_app(self.store, self.ident, lambda *_: None,
                            pair_gate=self.gate, device_port=18991)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.store.close()
        self._tmp.cleanup()

    async def test_wrong_code_pairs_when_identity_answers(self):
        """v2.8.0 契约：局域网私有网段零交互配对（官方不校验配对码），
        安全边界改由 capability_grants 承担。

        旧契约：错码 + /ping_v2 反证身份 → 先回 301，后台验完再配对。
        新契约：verifyDevice 命中本机 + 来源是私有网段（TestClient 从
        127.0.0.1 发起）→ 直接写库并回 ``{0: success}``；不要求配对码、不打开
        pair_gate，也**不再调用 /ping_v2 反证身份**（配对即身份，指纹是对方
        自报的）。残余风险：同网段任意主机可自称任意 fingerprint 完成配对，
        所以安全底线只剩能力授权——配对只给 message。
        """
        pings: list[object] = []

        async def fake_ping(*args, **kwargs):
            pings.append((args, kwargs))
            return {"fingerprint": "peer-fp"}

        with mock.patch("flixcli.channel.ping_v2", fake_ping):
            resp = await self.client.post("/intent", json=_ask())
            body = await resp.text()
        self.assertEqual(resp.status, 200)
        self.assertEqual(body, "{0: success}")
        self.assertTrue(self.store.is_paired("peer-fp"))
        self.assertEqual(self.gate.pending(), [],
                         "局域网直配不走 pair_gate，不该留下待批准项")
        self.assertEqual(pings, [],
                         "v2.8.0 直配不使用 ping_v2 反证（指纹是自报的）")
        self._assert_only_message_granted("peer-fp")

    async def test_forged_fingerprint_is_not_paired(self):
        """v2.8.0 契约：局域网私有网段零交互配对（官方不校验配对码），
        安全边界改由 capability_grants 承担。

        本用例伪造的是 **deviceId（发送方自称别的设备的指纹）**，不是
        verifyDevice。旧契约：/ping_v2 反证出「那个地址上的不是它」→ 不配对。
        新契约：/ping_v2 不参与配对决策，「配对即身份」，所以自称会配对成功
        ——这是 v2.8.0 有意的取舍（同网段可冒充身份，安全靠能力授权兜底）。
        仍然硬的边界是 verifyDevice ≠ 本机指纹：必须 302 且不写库，本用例
        一并钉住。

        （用例名沿用旧契约；断言已按 v2.8.0 改写，见上。）
        """
        async def fake_ping(*args, **kwargs):
            return {"fingerprint": "someone-else"}

        with mock.patch("flixcli.channel.ping_v2", fake_ping):
            resp = await self.client.post("/intent", json=_ask())
        self.assertEqual(await resp.text(), "{0: success}")
        self.assertTrue(self.store.is_paired("peer-fp"),
                        "配对即身份：deviceId 自称谁就按谁配对（有意取舍）")
        self._assert_only_message_granted("peer-fp")

        # verifyDevice 不是本机：这才是「伪造指纹不配对」的硬边界。
        mismatch = model.pair_intent("other-fp", "not-me", "0000", auto=True)
        resp = await self.client.post("/intent", json=mismatch)
        self.assertIn("302", await resp.text())
        self.assertFalse(self.store.is_paired("other-fp"))

    async def test_official_ask_without_the_auto_flag_is_auto_paired_on_lan(self):
        """v2.8.0 契约：局域网私有网段零交互配对（官方不校验配对码），
        安全边界改由 capability_grants 承担。

        官方客户端不带 extra.auto，且只知道自己那一侧的配对码，永远填不对
        我们的四位码。旧契约靠后台 ping_v2 反证后再配（先 301）；新契约直接
        配对并回 ``{0: success}``，请求方无需等待、无需人工批准。
        """
        async def fake_ping(*args, **kwargs):
            return {"fingerprint": "peer-fp"}

        with mock.patch("flixcli.channel.ping_v2", fake_ping):
            resp = await self.client.post("/intent", json=_ask(auto=False))
            body = await resp.text()
        self.assertEqual(resp.status, 200)
        self.assertEqual(body, "{0: success}")
        self.assertTrue(self.store.is_paired("peer-fp"))
        self.assertEqual(self.gate.pending(), [],
                         "直配之后不该再弹人工批准")
        self._assert_only_message_granted("peer-fp")

    async def test_official_ask_prompts_when_lan_auto_pair_is_off(self):
        """v2.8.0 契约：局域网零交互配对可被 autoPairLan 总开关关掉。

        开关关闭后回到「配对码 / 人工批准」路径：回 ``{301: pair Device Null}``
        并把请求挂进 pair_gate 等操作员，未批准前绝不写库。可关性本身就是
        安全契约的一部分（旧契约的 301 语义保留）。
        """
        self.store.set_auto_pair_lan(False)

        async def fake_ping(*args, **kwargs):
            return {"fingerprint": "peer-fp"}

        with mock.patch("flixcli.channel.ping_v2", fake_ping):
            resp = await self.client.post("/intent", json=_ask(auto=False))
            body = await resp.text()
        self.assertEqual(resp.status, 200)
        self.assertIn("301", body)
        for _ in range(50):
            await self._tick()
            if self.gate.pending():
                break
        self.assertEqual([p["fingerprint"] for p in self.gate.pending()],
                         ["peer-fp"])
        self.assertFalse(self.store.is_paired("peer-fp"))

    async def test_switch_off_keeps_the_gate(self):
        """v2.8.0 契约：autoConnect 关掉时，入站局域网直配同样停用。

        与 autoPairLan 一样，autoConnect 是可关性开关：关掉后不再直配，请求
        落到 pair_gate 等操作员，未批准不写库（旧契约的 301 语义保留）。
        """
        self.store.set_auto_connect(False)

        async def fake_ping(*args, **kwargs):
            return {"fingerprint": "peer-fp"}

        with mock.patch("flixcli.channel.ping_v2", fake_ping):
            resp = await self.client.post("/intent", json=_ask(auto=False))
            body = await resp.text()
        self.assertEqual(resp.status, 200)
        self.assertIn("301", body)
        self.assertFalse(self.store.is_paired("peer-fp"))
        for _ in range(50):
            await self._tick()
            if self.gate.pending():
                break
        self.assertEqual([p["fingerprint"] for p in self.gate.pending()],
                         ["peer-fp"])

    async def test_correct_code_pairs_without_ping(self):
        self.store.set_auto_connect(False)
        key = self.store.own_pair_key()
        resp = await self.client.post("/intent", json=_ask(code=key))
        self.assertEqual(await resp.text(), "{0: success}")
        self.assertTrue(self.store.is_paired("peer-fp"))

    def _assert_only_message_granted(self, fingerprint: str) -> None:
        """v2.8.0 安全底线：配对只自动授予 message，特权能力必须本机显式授予。"""
        self.assertEqual(self.store.grants(fingerprint), ["message"])
        for capability in ("exec", "screen", "control"):
            self.assertFalse(self.store.has_grant(fingerprint, capability),
                             f"配对不得顺带授予 {capability}")

    async def _tick(self):
        import asyncio
        await asyncio.sleep(0.01)


if __name__ == "__main__":
    unittest.main()
