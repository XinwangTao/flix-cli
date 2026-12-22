"""`flix self` 是独立 CLI 进程：本机 daemon 不能被误报成外国占用。"""
from __future__ import annotations

import contextlib
import unittest
from types import SimpleNamespace
from unittest import mock

from flixcli import cli


class _Store:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class SelfCommandTests(unittest.TestCase):
    def test_self_check_uses_running_daemon_pid_and_device_port(self):
        calls = []

        def fake_check_port(port, self_pids=None):
            calls.append((port, self_pids))
            return {"state": "in_use_self", "port": port, "owner_pid": 4321,
                    "owner_name": "python.exe", "degraded": False}

        store = _Store()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(cli, "Store",
                                                  return_value=store))
            stack.enter_context(mock.patch.object(
                cli, "load_or_create_identity",
                return_value={"fingerprint": "fp", "alias": "self"}))
            stack.enter_context(mock.patch.object(cli, "APP_DIR", "C:/state"))
            emit = stack.enter_context(mock.patch.object(cli, "emit"))
            stack.enter_context(mock.patch(
                "flixcli.routing.local_runtime_info",
                return_value=(18991, 4321)))
            stack.enter_context(mock.patch(
                "flixcli.bindcheck.check_port", side_effect=fake_check_port))
            rc = cli.cmd_self(SimpleNamespace(json=True))

        self.assertEqual(rc, 0)
        self.assertEqual(calls, [(18991, {4321})])
        self.assertTrue(store.closed)
        payload = emit.call_args.args[0]
        self.assertEqual(payload["devicePort"]["state"], "in_use_self")
        self.assertEqual(payload["devicePort"]["port"], 18991)


if __name__ == "__main__":
    unittest.main()
