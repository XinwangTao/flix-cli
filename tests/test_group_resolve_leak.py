"""群号解析面：未验签的调用不得拿到成员 fingerprint（红队 H，2026-11-30）。

`POST /group/v1/command {"action":"resolve","code":"1234"}` 没有验签，而 4 位群号
只有 10^4 种 —— 枚举一遍就知道哪些群存在，旧实现还会**连成员指纹一起返回**。
指纹是身份锚点：拿到它就能在别的入口冒充那台设备。

钉住三件事：
  1. 未验签调用：只回 groupName + memberCount，**没有** members 数组；
  2. 群成员签名调用：完整成员表 + 回显 you（群同步需要）；
  3. 不存在/空码：仍是官方约定的 404 `{"error":"找不到群组"}`。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from flixcli import secure_channel
from flixcli.config import Store
from flixcli.server import _group_resolve

MEMBER_A = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"
MEMBER_B = "bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb"
GROUP_ID = "group-1"
GROUP_CODE = "4321"
SECRET_A = "22" * 32
IDENT = {"fingerprint": "ffffffff-0000-4000-8000-000000000000"}


class GroupResolveLeakTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "db.sqlite")
        self.store.upsert_device(MEMBER_A, alias="phone-a", ip="10.0.0.11",
                                 port=18991, device_model="Android",
                                 os_name="android")
        self.store.add_pair(MEMBER_A, "0000")
        self.store.set_pair_secret(MEMBER_A, SECRET_A)
        self.store.create_group(GROUP_ID, "测试群")
        self.store.set_group_code(GROUP_ID, GROUP_CODE)
        for fp in (MEMBER_A, MEMBER_B):
            self.store.add_group_member(GROUP_ID, fp)
        self.store.con.commit()

        store = self.store

        async def handler(request: web.Request) -> web.Response:
            payload = await request.json()
            return await _group_resolve(store, request, payload.get("code"),
                                        ident=IDENT, device_port=18991)

        app = web.Application()
        app.router.add_post("/group/v1/command", handler)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.store.close()
        self._tmp.cleanup()

    async def test_unsigned_resolve_hides_member_fingerprints(self):
        resp = await self.client.post("/group/v1/command",
                                      json={"code": GROUP_CODE})
        self.assertEqual(resp.status, 200)
        raw = await resp.text()
        data = json.loads(raw)["data"]
        self.assertEqual(data["groupName"], "测试群")
        self.assertEqual(data["memberCount"], 2)
        self.assertNotIn("members", data, "未验签的调用不得拿到成员指纹")
        self.assertNotIn(MEMBER_A, raw)
        self.assertNotIn(MEMBER_B, raw)

    async def test_unknown_code_keeps_official_envelope(self):
        """v2.9.0 G3：群号不存在时**不再**回 404，而是官方逐字信封 200/{"groups":[]}。

        官方 2.4.0+127 实测（docs/interop-v2.9-baseline.md §2.1 #10）：群号不存在
        回 `200 {"groups":[]}`。旧实现回 `404 {"error":"找不到群组"}`，官方的
        「加入群组」流程把它当成「对方没有这个群」以外的状态，解析直接失败。
        成员指纹的收紧**不变**：命中时未验签调用依旧拿不到 members。
        """
        resp = await self.client.post("/group/v1/command",
                                      json={"code": "0000"})
        self.assertEqual(resp.status, 200)
        self.assertEqual(await resp.json(), {"groups": []})

    async def test_signed_member_still_gets_full_roster(self):
        payload = json.dumps({"code": GROUP_CODE}).encode()
        headers = secure_channel.signature_headers(
            SECRET_A, method="POST", path="/group/v1/command",
            body=payload, fingerprint=MEMBER_A)
        headers["Content-Type"] = "application/json"
        resp = await self.client.post("/group/v1/command", data=payload,
                                      headers=headers)
        self.assertEqual(resp.status, 200)
        data = (await resp.json())["data"]
        self.assertEqual(sorted(data["members"]), sorted([MEMBER_A, MEMBER_B]))
        self.assertEqual(data["you"], MEMBER_A)


if __name__ == "__main__":
    unittest.main()
