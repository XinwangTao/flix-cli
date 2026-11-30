"""Web PIN 面的加固回归（红队第二轮 finding F 的收口）。

修复前的实测事实（v2.7.1，红队 PoC `.tmp/rt2-web.py`）:

- 4 位 PIN = 10^4 种；``GET /ws?pin=`` 每个请求新建连接且**完全没进失败计数**，
  所以 4.9 秒试完 10000 个，复原真实 PIN；
- PIN 在 URL path 里（``GET /<pin>``），会进浏览器历史、代理/访问日志；
- ``/upload`` 只认 URL 里的 pin；各入口限流口径不一致（有的 10 次/300s，有的没有）。

本文件把修复后的**性质**钉住，别为了绿色放宽断言：

1. 连接码 6 位，老库的 4 位码在启动时升级；
2. 验码成功只发 HttpOnly 会话 cookie，页面/URL 里不再出现连接码；
3. 所有入口共用同一份服务端失败计数：单 IP 连续 5 次失败锁 5 分钟，
   换新连接仍然锁；全局 20 次/分钟预算防分布式；
4. ``/ws``、``/upload``、``/devices``、``/group*`` 未鉴权一律 401/302，上传超限 413；
5. 旧 4 位链接仍能进一次，但页面提示改用新方式。
"""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

import aiohttp
from aiohttp import FormData, WSMsgType
from aiohttp.test_utils import TestClient, TestServer

from flixcli.config import Store
from flixcli.webapp import (GLOBAL_FAIL_LIMIT, GLOBAL_WINDOW_S, GROUP_LIST,
                            GROUP_PAGE, INDEX, IP_FAIL_LIMIT, IP_LOCKOUT_S,
                            JSON_BODY_MAX_BYTES, MAX_UPLOAD_BYTES, PAGE,
                            PIN_LENGTH, SESSION_COOKIE, AuthThrottle,
                            make_web_app)

ME = {"fingerprint": "self-fp", "alias": "me", "deviceModel": "Windows"}

# 测试里把上传上限缩到 4 KiB：要证明「超限 413」，不必真传 512 MiB。
UPLOAD_CAP = 4096

# 页面归属的判据：INDEX 的副标题、PAGE 的群聊入口。别用「输入连接码」——
# PAGE 的旧链接提示条里也有这四个字。
INDEX_MARKER = "6 位数字，见电脑端启动日志"
PAGE_MARKER = "群聊视图"


def _store(root: Path) -> Store:
    store = Store(root / "db.sqlite")
    store.set_pref("saveDir", str(root / "downloads"))
    return store


def _make_client(store: Store, root: Path, *,
                 max_upload_bytes: int = UPLOAD_CAP, **kwargs):
    app, _push = make_web_app(
        store, ME, lambda *_: None, lambda: str(root / "downloads"), 8891,
        max_upload_bytes=max_upload_bytes, **kwargs)
    return app, TestClient(TestServer(app))


def _wrong_codes(correct: str, n: int) -> list[str]:
    """n 个不等于 correct 的 6 位数字码（确定性，避免随机 flaky）。"""
    out: list[str] = []
    i = 0
    while len(out) < n:
        cand = f"{i:06d}"
        if cand != correct:
            out.append(cand)
        i += 1
    return out


class WebPinHardeningTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = _store(self.root)
        self.app, self.client = _make_client(self.store, self.root)
        await self.client.start_server()
        # make_web_app 在构造时会把 prefs 里的 4 位码升级成 6 位，所以这里是 6 位。
        self.pin = self.store.own_web_pin()

    async def asyncTearDown(self):
        await self.client.close()
        self.store.close()
        self._tmp.cleanup()

    # -- 1. 连接码强度与老库迁移 -----------------------------------------
    async def test_pin_is_six_digits(self):
        self.assertEqual(len(self.pin), PIN_LENGTH)
        self.assertTrue(self.pin.isdigit(), self.pin)

    async def test_legacy_four_digit_pref_is_upgraded_to_six(self):
        store = Store(self.root / "legacy-pref.sqlite")
        store.set_pref("web_pin", "1234")
        _app, client = _make_client(store, self.root)
        await client.start_server()
        try:
            self.assertNotEqual(store.own_web_pin(), "1234",
                                "老库的 4 位码必须在启动时升级")
            self.assertEqual(len(store.own_web_pin()), PIN_LENGTH)
        finally:
            await client.close()
            store.close()

    # -- 2. 验码 → 会话 cookie，连接码不再进 URL --------------------------
    async def test_validate_code_issues_httponly_session_cookie(self):
        r = await self.client.post("/validate-code", json={"code": self.pin})
        self.assertEqual(r.status, 200)
        self.assertTrue((await r.json())["ok"])
        raw = "; ".join(r.headers.getall("Set-Cookie", []))
        self.assertIn(SESSION_COOKIE, raw)
        self.assertIn("HttpOnly", raw)
        self.assertIn("SameSite=Lax", raw)
        # 带 cookie 访问 / 给的是发送页；没 cookie 给的是登录页。
        page = await self.client.get("/")
        self.assertEqual(page.status, 200)
        text = await page.text()
        self.assertIn(PAGE_MARKER, text)
        self.assertNotIn(INDEX_MARKER, text)

    async def test_wrong_six_digit_code_is_rejected(self):
        wrong = _wrong_codes(self.pin, 1)[0]
        r = await self.client.post("/validate-code", json={"code": wrong})
        self.assertEqual(r.status, 401)
        r2 = await self.client.post("/validate-code", json={"code": "12"})
        self.assertEqual(r2.status, 401)

    async def test_pin_never_appears_in_pages_or_link_urls(self):
        # 静态：模板里既没有连接码，也没有「把码拼进 URL」的旧代码。
        for tpl in (INDEX, PAGE, GROUP_LIST, GROUP_PAGE):
            self.assertNotIn(self.pin, tpl)
            self.assertNotIn("pin=", tpl)
            self.assertNotIn("?pin", tpl)
        self.assertNotIn("'/'+code", INDEX)                    # 旧登录跳转
        self.assertNotIn("location.pathname.slice(1)", PAGE)   # 旧页面把 path 当 PIN
        # 运行时：登录后拿到的页面同样不带码。
        await self.client.post("/validate-code", json={"code": self.pin})
        page = await (await self.client.get("/")).text()
        self.assertNotIn(self.pin, page)
        self.assertNotIn("pin=", page)
        group = await (await self.client.get("/group")).text()
        self.assertNotIn(self.pin, group)

    # -- 3. 单 IP 锁定 + 换连接不可绕过 ----------------------------------
    async def test_five_failures_lock_source_even_on_new_connection(self):
        for code in _wrong_codes(self.pin, IP_FAIL_LIMIT):
            r = await self.client.post("/validate-code", json={"code": code})
            self.assertEqual(r.status, 401, code)
        locked = await self.client.post("/validate-code", json={"code": self.pin})
        self.assertEqual(locked.status, 429, "第 5 次失败后必须锁定来源")
        self.assertIn("Retry-After", locked.headers)
        # 换一条全新的 TCP 连接 / ClientSession：状态在服务端按 IP 记，仍 429。
        url = self.client.make_url("/validate-code")
        async with aiohttp.ClientSession() as fresh:
            again = await fresh.post(url, json={"code": self.pin})
            self.assertEqual(again.status, 429,
                             "换连接不能绕过限流（v2.7.1 的洞）")

    async def test_login_page_stays_available_while_locked(self):
        for code in _wrong_codes(self.pin, IP_FAIL_LIMIT):
            await self.client.post("/validate-code", json={"code": code})
        r = await self.client.get("/")
        self.assertEqual(r.status, 200)
        self.assertIn(INDEX_MARKER, await r.text())

    async def test_non_pin_paths_do_not_consume_the_failure_budget(self):
        # 浏览器/扫描器会随手请求 /favicon.ico、/robots.txt 之类；那不算「猜连接码」，
        # 记进失败计数会把同一 IP 后面的真人锁死（把安全做成可用性事故）。
        for _ in range(10):
            r = await self.client.get("/favicon.ico", allow_redirects=False)
            self.assertIn(r.status, (204, 302))
        r = await self.client.post("/validate-code", json={"code": self.pin})
        self.assertEqual(r.status, 200, "乱打非连接码路径不应锁死真人")

    async def test_global_budget_blocks_after_distributed_failures(self):
        throttle: AuthThrottle = self.app["throttle"]
        self.assertFalse(throttle.locked("127.0.0.1"))
        # 模拟分布式：20 个不同来源各失败一次（单 IP 都没到 5 次）。
        for i in range(GLOBAL_FAIL_LIMIT):
            throttle.record_failure(f"10.9.0.{i}")
        r = await self.client.post("/validate-code", json={"code": self.pin})
        self.assertEqual(r.status, 429, "全局预算耗尽后正确码也必须等")
        r2 = await self.client.get("/devices")
        self.assertEqual(r2.status, 429)

    # -- 4. /ws 共用失败计数（红队就是从这里的 4.9 秒爆破）----------------
    async def test_ws_shares_the_failure_count_and_cannot_be_bruteforced(self):
        for code in _wrong_codes(self.pin, IP_FAIL_LIMIT):
            r = await self.client.get("/ws", params={"pin": code})
            self.assertEqual(r.status, 401, code)
        # 5 次额度用完，连正确码都 429——否则就是给爆破者的试金石。
        r = await self.client.get("/ws", params={"pin": self.pin})
        self.assertEqual(r.status, 429)
        # /validate-code 与 /ws 是同一份计数：入口之间不再各自为政。
        r2 = await self.client.post("/validate-code", json={"code": self.pin})
        self.assertEqual(r2.status, 429)

    async def test_ws_accepts_legacy_pin_query_and_session(self):
        ws = await self.client.ws_connect("/ws", params={"pin": self.pin})
        self.assertFalse(ws.closed)
        await ws.close()

    async def test_session_expiry_closes_ws_and_demands_code(self):
        store = Store(self.root / "ttl.sqlite")
        # TTL 给 1 秒而不是 0.2 秒：Windows 上事件循环偶尔会卡一两百毫秒，
        # 太短会让「验码 → 连 ws」之间就先过期，测试变成 flaky。
        _app, client = _make_client(store, self.root, session_ttl_s=1.0)
        await client.start_server()
        try:
            pin = store.own_web_pin()
            r = await client.post("/validate-code", json={"code": pin})
            self.assertEqual(r.status, 200)
            ws = await client.ws_connect("/ws")
            await asyncio.sleep(1.6)
            msg = await ws.receive(timeout=3)
            self.assertIn(msg.type, (WSMsgType.CLOSE, WSMsgType.CLOSED,
                                     WSMsgType.CLOSING))
            self.assertTrue(ws.closed)
            page = await (await client.get("/")).text()
            self.assertIn(INDEX_MARKER, page, "会话过期后应回到验码页")
        finally:
            await client.close()
            store.close()

    async def test_pin_rotation_invalidates_existing_session(self):
        await self.client.post("/validate-code", json={"code": self.pin})
        self.assertIn(PAGE_MARKER, await (await self.client.get("/")).text())
        rotated = "654321" if self.pin != "654321" else "123456"
        self.store.set_pref("web_pin", rotated)   # 运维/重启轮换路径
        page = await (await self.client.get("/")).text()
        self.assertIn(INDEX_MARKER, page, "轮换后旧 cookie 必须立即失效")
        r = await self.client.post("/validate-code", json={"code": rotated})
        self.assertEqual(r.status, 200)

    # -- 5. 旧 4 位链接兼容：能进一次，但提示改用新方式 -------------------
    async def test_legacy_four_digit_link_enters_with_migration_banner(self):
        store = Store(self.root / "legacy-link.sqlite")
        store.set_pref("web_pin", "1234")
        _app, client = _make_client(store, self.root)
        await client.start_server()
        try:
            r = await client.get("/1234", allow_redirects=False)
            self.assertEqual(r.status, 302)
            self.assertEqual(r.headers["Location"], "/?legacy=1")
            self.assertNotIn("1234", r.headers["Location"],
                             "跳转目标里不能再出现连接码")
            page = await client.get("/")
            self.assertEqual(page.status, 200)
            self.assertIn("旧链接", await page.text())
            self.assertEqual(len(store.own_web_pin()), PIN_LENGTH)
        finally:
            await client.close()
            store.close()

    # -- 6. 数据面/上传面鉴权 + 上传上限 ---------------------------------
    async def test_devices_and_group_require_auth(self):
        # 3 个未授权探测（<5 次，别把自己锁了），都必须 401。
        for path in ("/devices", "/group/json", "/group/g-1/data"):
            r = await self.client.get(path, allow_redirects=False)
            self.assertEqual(r.status, 401, path)
        # 登录后这些入口可用（不再依赖 URL 里的 pin）。
        await self.client.post("/validate-code", json={"code": self.pin})
        self.assertEqual((await self.client.get("/devices")).status, 200)
        self.assertEqual(await (await self.client.get("/devices")).json(),
                         {"devices": []})
        self.assertEqual(await (await self.client.get("/group/json")).json(),
                         {"groups": []})
        self.assertEqual((await self.client.get("/group")).status, 200)

    async def test_page_and_send_require_auth(self):
        r = await self.client.get("/group", allow_redirects=False)
        self.assertEqual(r.status, 302, "群聊页未鉴权要回登录页")
        r = await self.client.post("/send", json={"to": "", "text": "hi"})
        self.assertEqual(r.status, 401)

    async def test_json_endpoints_refuse_oversized_bodies(self):
        # /upload 需要 512 MiB 上限，但 /validate-code、/send 只看几十字节。
        # 不设小上限的话，一个 512 MB 的 JSON body 就能占住内存（自己引入的 DoS）。
        store = Store(self.root / "json-cap.sqlite")
        _app, client = _make_client(store, self.root,
                                    max_upload_bytes=MAX_UPLOAD_BYTES)
        await client.start_server()
        try:
            pin = store.own_web_pin()
            big = b"x" * (JSON_BODY_MAX_BYTES + 1)
            r = await client.post("/validate-code", data=big,
                                  headers={"Content-Type": "application/json"})
            self.assertEqual(r.status, 413)
            r = await client.post("/validate-code", json={"code": pin})
            self.assertEqual(r.status, 200, "小请求体不受影响")
        finally:
            await client.close()
            store.close()

    async def test_legacy_query_pin_still_works_for_old_clients(self):
        r = await self.client.get("/devices", params={"pin": self.pin})
        self.assertEqual(r.status, 200)

    async def test_upload_requires_auth_then_enforces_size_cap(self):
        form = FormData()
        form.add_field("file", b"x", filename="x.txt",
                       content_type="application/octet-stream")
        r = await self.client.post("/upload", data=form)
        self.assertEqual(r.status, 401, "未鉴权的上传必须拒绝")
        await self.client.post("/validate-code", json={"code": self.pin})
        form = FormData()
        form.add_field("file", b"ok", filename="ok.txt",
                       content_type="application/octet-stream")
        r = await self.client.post("/upload", data=form)
        self.assertEqual(r.status, 200)
        self.assertTrue((self.root / "downloads" / "ok.txt").exists())
        # 超限：413，且不落盘。
        big = FormData()
        big.add_field("file", b"x" * (UPLOAD_CAP * 2), filename="big.bin",
                      content_type="application/octet-stream")
        r = await self.client.post("/upload", data=big)
        self.assertEqual(r.status, 413)
        self.assertFalse((self.root / "downloads" / "big.bin").exists())


class AuthThrottleTests(unittest.TestCase):
    """限流器的纯单元测试：用假时钟证明窗口语义，不 sleep。"""

    def test_ip_locks_after_five_failures_and_unlocks_after_window(self):
        now = [1000.0]
        th = AuthThrottle(clock=lambda: now[0])
        for _ in range(IP_FAIL_LIMIT - 1):
            th.record_failure("1.2.3.4")
        self.assertFalse(th.locked("1.2.3.4"))
        th.record_failure("1.2.3.4")
        self.assertTrue(th.locked("1.2.3.4"))
        now[0] += IP_LOCKOUT_S + 1
        self.assertFalse(th.locked("1.2.3.4"))

    def test_lock_is_per_source(self):
        th = AuthThrottle(clock=lambda: 1000.0)
        for _ in range(IP_FAIL_LIMIT):
            th.record_failure("1.2.3.4")
        self.assertTrue(th.locked("1.2.3.4"))
        self.assertFalse(th.locked("5.6.7.8"))

    def test_success_clears_only_that_sources_counter(self):
        th = AuthThrottle(clock=lambda: 1000.0)
        for _ in range(IP_FAIL_LIMIT - 1):
            th.record_failure("1.2.3.4")
        th.reset("1.2.3.4")
        for _ in range(IP_FAIL_LIMIT - 1):
            th.record_failure("1.2.3.4")
        self.assertFalse(th.locked("1.2.3.4"))

    def test_global_window_expires(self):
        now = [500.0]
        th = AuthThrottle(clock=lambda: now[0])
        for i in range(GLOBAL_FAIL_LIMIT):
            th.record_failure(f"10.0.0.{i}")
        self.assertTrue(th.global_locked())
        now[0] += GLOBAL_WINDOW_S + 1
        self.assertFalse(th.global_locked())


class WebPinBudgetMathTests(unittest.TestCase):
    def test_online_guessing_is_infeasible_after_hardening(self):
        # 修复前：10^4 种、无有效限流 → 红队 4.9 秒试完。
        # 修复后：10^6 种、全局 20 次/分钟 → 不间断也 > 34 天。
        combos = 10 ** PIN_LENGTH
        self.assertEqual(combos, 1_000_000)
        minutes = combos / GLOBAL_FAIL_LIMIT
        days = minutes / 60 / 24
        self.assertGreater(days, 30)
        # 旧的 4 位空间即使在全局预算下也只要 ~8 小时——这条断言说明为什么必须升
        # 到 6 位，而不是只加限流。
        legacy_days = (10 ** 4) / GLOBAL_FAIL_LIMIT / 60 / 24
        self.assertLess(legacy_days, 1)

    def test_default_upload_cap_is_explicit_512mb(self):
        self.assertEqual(MAX_UPLOAD_BYTES, 512 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
