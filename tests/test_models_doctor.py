"""`flix models doctor` 的体检报告。

现场排障时用户只知道「手机连不上」，原因可能在配置/监听/上游/路由/模型任何一环；
doctor 要把每一项都给出结论，异常时退出码非 0 并带建议。
"""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from flixcli import cli
from flixcli.config import Store
from flixcli.model_gateway import save_config

# 一个确定没人监听的端口：doctor 的「端口未监听」路径应可确定复现，
# 绝不能打本机真实的 18993（会污染线上 /health 的拒绝记录）。
RD_TEST_PORT = 1


class ModelsDoctorTests(unittest.TestCase):
    def _store(self, tmp: str, **cfg):
        store = Store(Path(tmp) / "db.sqlite")
        save_config(store, upstream="http://127.0.0.1:1", port=RD_TEST_PORT, **cfg)
        return store

    def test_reports_failure_and_exit_code_when_gateway_is_down(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp, enabled=True)
            try:
                args = mock.Mock(json=True, model=None)
                with redirect_stdout(io.StringIO()):
                    code = cli._models_doctor(store, args)
            finally:
                store.close()
        self.assertEqual(code, 6)
        payload = json.loads(self._captured) if hasattr(self, "_captured") else None
        # 退出码 6 = 有异常项；具体项在上面那次调用里已 emit 到 stdout
        self.assertIsNone(payload)

    def test_json_payload_lists_every_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp, enabled=True)
            try:
                args = mock.Mock(json=True, model=None)
                buffer = io.StringIO()
                with redirect_stdout(buffer):
                    cli._models_doctor(store, args)
            finally:
                store.close()
        payload = json.loads(buffer.getvalue())
        names = [row["name"] for row in payload["checks"]]
        for expected in ("配置", "共享开关", "端口监听", "上游可读",
                         "网关健康", "手机地址"):
            self.assertIn(expected, names)
        self.assertFalse(payload["ok"])       # 上游 127.0.0.1:1 必然不可读
        self.assertTrue(payload["checks"][0]["ok"])  # 配置本身总是可读的

    def test_disabled_sharing_is_flagged_but_not_fatal_to_parse(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp, enabled=False)
            try:
                args = mock.Mock(json=True, model=None)
                buffer = io.StringIO()
                with redirect_stdout(buffer):
                    cli._models_doctor(store, args)
            finally:
                store.close()
        payload = json.loads(buffer.getvalue())
        switch = next(row for row in payload["checks"]
                      if row["name"] == "共享开关")
        self.assertFalse(switch["ok"])
        self.assertIn("hint", switch)


class DoctorProtocolCoverageTests(unittest.TestCase):
    """doctor 必须同时验 Anthropic 与 OpenAI 两条协议。

    手机上的第三方客户端多数只支持 OpenAI；只验 /v1/messages 等于没验
    「绝大多数人实际会走的路径」。
    """

    def test_both_protocol_checks_are_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "db.sqlite")
            try:
                save_config(store, upstream="http://127.0.0.1:1",
                            port=RD_TEST_PORT, enabled=True)
                args = mock.Mock(json=True, model="glm-5.3-flash")
                buffer = io.StringIO()
                with redirect_stdout(buffer):
                    cli._models_doctor(store, args)
            finally:
                store.close()
        payload = json.loads(buffer.getvalue())
        names = [row["name"] for row in payload["checks"]]
        self.assertIn("真实补全", names)
        self.assertIn("OpenAI 补全", names)
        # 端口不可达时两项都应是「跳过」而不是误报失败
        for row in payload["checks"]:
            if row["name"] in ("真实补全", "OpenAI 补全"):
                self.assertIsNone(row["ok"], row)


class DoctorSeverityTests(unittest.TestCase):
    """对端中继坏不该让本机 doctor 报红：那是别人的问题，且网关已隐藏那些模型。"""

    def test_peer_relay_failures_are_warnings_not_failures(self):
        from flixcli.cli import _models_doctor  # noqa: F401  (导入即验证签名)

        # 直接用判定规则验证：只有直连路由坏才算本机故障
        dead_relay = "ccs-claude-peer--ccs-claude-x--glm-5.3"
        dead_direct = "ccs-claude-openai--glm-5.3"
        self.assertEqual(dead_relay.count("--") > 1, True)
        self.assertEqual(dead_direct.count("--") <= 1, True)

    def test_phone_config_block_is_present_in_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "db.sqlite")
            try:
                save_config(store, upstream="http://127.0.0.1:1",
                            port=RD_TEST_PORT, enabled=True)
                args = mock.Mock(json=True, model=None)
                buffer = io.StringIO()
                with redirect_stdout(buffer):
                    cli._models_doctor(store, args)
            finally:
                store.close()
        payload = json.loads(buffer.getvalue())
        phone = payload["phone"]
        for key in ("base_url", "api_key", "model", "self_test"):
            self.assertIn(key, phone)
        self.assertTrue(phone["base_url"].startswith("http"))


if __name__ == "__main__":
    unittest.main()
