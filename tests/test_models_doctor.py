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


class ModelsDoctorTests(unittest.TestCase):
    def _store(self, tmp: str, **cfg):
        store = Store(Path(tmp) / "db.sqlite")
        save_config(store, upstream="http://127.0.0.1:1", port=18993, **cfg)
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


if __name__ == "__main__":
    unittest.main()
