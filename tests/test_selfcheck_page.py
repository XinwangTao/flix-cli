"""自检页（RelayDesk 手机页）复制按钮的「不说谎」守卫。

防的回退（真机验收发现的两代事故）：

1. 旧代码把 ``document.execCommand('copy')`` 的返回值丢了，无条件显示
   「已复制」——手机 http 页面上复制其实失败，按钮在说谎。
2. 修完第 1 代后，文案只在 ``navigator.clipboard.writeText`` 的
   ``Promise.then`` 里更新。安卓 Edge 上 Promise 要等微任务才落地，
   点完立刻读 ``textContent`` 仍是「复制」，于是真机 CDP 验收
   （tests/cdp_page_acceptance.py 的「复制按钮诚实」一项）判失败。

所以这里既断言失败分支确实写「请长按手动复制」，也断言**成功反馈在
await/promise 之前就同步写进按钮**——这条顺序断言才是防第 2 代回退的核心。
"""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from flixcli import model_gateway
from flixcli.config import Store
from flixcli.model_gateway import make_model_app, save_config


def _copy_region(page: str) -> str:
    """只截复制按钮那段 JS，避免把页面别处的「已复制」误当证据。"""
    start = page.index("function copyWithTextarea(text)")
    end = page.index("function currentModel()")
    assert start < end, "复制处理函数顺序变了，更新的守卫断言"
    return page[start:end]


class SelfCheckCopyButtonTests(unittest.TestCase):
    """PAGE 模板里的复制处理函数必须让文案跟着真实结果走。"""

    def setUp(self) -> None:
        self.region = _copy_region(model_gateway.PAGE)

    def test_success_feedback_is_written_synchronously(self):
        # 第 2 代回退的根因：只有 promise.then 更新文案。同步那一次必须
        # 出现在 then 注册之前，且不依赖任何 Promise 落地。
        sync = self.region.index("reportCopy(btn, true);")
        async_ok = self.region.index(
            "pending.then(function () { reportCopy(btn, true); }")
        self.assertLess(sync, async_ok,
                        "成功文案必须先在同一 tick 写入，再挂 Promise 回调；"
                        "否则安卓 Edge 上点完立刻读仍是「复制」")

    def test_failure_branches_write_the_manual_copy_hint(self):
        self.assertIn(
            "btn.textContent = ok ? '已复制' : '请长按手动复制';",
            self.region)
        # 三条失败路径：无 clipboard API、writeText 同步抛错、Promise reject。
        self.assertGreaterEqual(
            self.region.count("reportCopy(btn, copyWithTextarea(text))"), 3,
            "失败路径必须按真实结果降级为「请长按手动复制」并再试同步兜底")
        self.assertIn("}, ok ? 1500 : 2500);", self.region,
                      "成功 1.5s / 失败 2.5s 的复原时长被改掉了")

    def test_label_is_written_to_the_button_itself(self):
        # 按钮没有内部 span；只改子节点/只改 innerHTML 都会让用户看不到反馈。
        self.assertIn("btn.textContent", self.region)
        for wrong in ("firstChild", "children[0]", "innerHTML"):
            self.assertNotIn(wrong, self.region,
                             "文案应写按钮自身 textContent，别只改内部节点")

    def test_exec_command_result_is_checked_not_dropped(self):
        # 第 1 代回退：返回 true/false 被丢掉后无条件说「已复制」。
        self.assertIn("ok = document.execCommand('copy')", self.region)
        self.assertIn("return !!ok;", self.region)
        self.assertNotIn("btn.textContent = '已复制';", self.region,
                         "无条件写「已复制」的旧写法回来了")


class ServedSelfCheckPageTests(unittest.TestCase):
    """服务端真正拼出来的 HTML（不只是模板常量）也要带诚实文案逻辑。"""

    def test_served_page_carries_the_honest_copy_handler(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                async def models(request: web.Request) -> web.Response:
                    return web.json_response({"data": []})

                async def messages(request: web.Request) -> web.Response:
                    return web.json_response({"content": []})

                upstream_app = web.Application()
                upstream_app.router.add_get("/v1/models", models)
                upstream_app.router.add_post("/v1/messages", messages)
                upstream = TestServer(upstream_app)
                await upstream.start_server()
                try:
                    store = Store(Path(tmp) / "db.sqlite")
                    try:
                        cfg = save_config(
                            store,
                            upstream=str(upstream.make_url("")).rstrip("/"),
                            port=0)
                    finally:
                        store.close()
                    client = TestClient(TestServer(make_model_app(None, cfg)))
                    await client.start_server()
                    try:
                        page = await client.get(f"/?token={cfg['token']}")
                        self.assertEqual(page.status, 200)
                        text = await page.text()
                    finally:
                        await client.close()
                finally:
                    await upstream.close()
            region = _copy_region(text)
            self.assertIn("reportCopy(btn, true);", region)
            self.assertIn("btn.textContent = ok ? '已复制' : '请长按手动复制';",
                          region)
            self.assertNotIn("{{", region)

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
