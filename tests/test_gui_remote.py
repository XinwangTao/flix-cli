"""远程会话视图：live 指标 + last_error 的人话显示（QT_QPA_PLATFORM=offscreen）。

v2.9 验收点：GUI 远程会话视图在 offscreen 下能显示 frames/bytes 与 last_error，
且机器码被翻成人话（排障时不要求用户知道 ``frame-timeout`` 是什么）。
"""
from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    import PySide6  # noqa: F401
except ImportError:  # GUI 是可选依赖，基础环境（CI）里跳过
    raise unittest.SkipTest("PySide6 not installed")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import flixcli.gui as gui  # noqa: E402

APP = QApplication.instance() or QApplication([])

# 窗口起来时会探测本机服务、自动拉起 daemon —— 单测里全部短路。
gui.LocalApi.discover = staticmethod(lambda port=0: None)
gui.MainWindow.start_local_daemon = lambda self: None
gui.MainWindow._discovery_done = lambda self, found: None
gui.MainWindow.load_snapshot = lambda self, call_id: None

ME = "fp-me"
PEER = "fp-peer"


def session(**overrides) -> dict:
    payload = {
        "callId": "c1", "initiator": ME, "receiver": PEER,
        "state": "active", "requested": ["view", "control"],
        "approved": ["view", "control"],
        "frames_sent": 120, "frames_received": 340,
        "bytes_sent": 2_048_000, "bytes_received": 5_242_880,
        "last_error": None, "started_at": 1_700_000_000_000,
        "ended_at": None, "live": True,
    }
    payload.update(overrides)
    return payload


def overview(sessions) -> dict:
    return {
        "self": {"id": ME, "alias": "me", "port": 8898},
        "devices": [{"fingerprint": PEER, "alias": "TABLET", "os": "win",
                     "ip": "10.0.0.2", "port": 8899}],
        "groups": [],
        "adb": {"devices": []},
        "media": {"sessions": sessions},
        "settings": {},
        "bubbles": [],
    }


def make_window(sessions) -> gui.MainWindow:
    window = gui.MainWindow(19998)
    window.timer.stop()
    window.offline_mode = False
    window._auto_start_tried = True
    window.resize(1000, 620)
    window.self_id = ME
    window.payload = overview(sessions)
    window.apply_overview(overview(sessions))
    window.show()
    return window


class MediaFormatTests(unittest.TestCase):
    """纯函数：人话文案与字节格式（不创建窗口）。"""

    def test_metrics_text_shows_frames_and_bytes(self):
        text = gui.media_metrics_text(session())
        self.assertIn("已发送 120 帧", text)
        self.assertIn("已接收 340 帧", text)
        self.assertIn("2.0 MB", text)
        self.assertIn("5.0 MB", text)

    def test_metrics_text_tolerates_missing_fields(self):
        self.assertIn("已发送 0 帧", gui.media_metrics_text({}))
        self.assertIn("0 B", gui.media_metrics_text({"bytes_sent": None}))

    def test_known_error_codes_are_humanised(self):
        self.assertIn("无帧超时", gui.media_error_text("frame-timeout"))
        self.assertIn("撤销", gui.media_error_text("capability-revoked"))
        self.assertIn("对端挂断", gui.media_error_text("peer-hangup"))
        self.assertEqual(gui.media_error_text(None), "无异常")
        self.assertEqual(gui.media_error_text(""), "无异常")

    def test_unknown_code_is_kept_for_diagnosis(self):
        self.assertIn("boom-42", gui.media_error_text("boom-42"))

    def test_size_text_units(self):
        self.assertEqual(gui.size_text(0), "0 B")
        self.assertEqual(gui.size_text(2048), "2.0 KB")
        self.assertEqual(gui.size_text("?"), "0 B")


class RemoteSessionViewTests(unittest.TestCase):
    def setUp(self):
        self.window = make_window([session()])

    def tearDown(self):
        self.window.close()

    def test_list_row_carries_live_metrics(self):
        row = self.window.remote_sessions.item(0).text()
        self.assertIn("已发送 120 帧", row)
        self.assertIn("已接收 340 帧", row)
        self.assertIn("无异常", row)

    def test_status_line_shows_metrics_and_error(self):
        self.window.remote_sessions.setCurrentRow(0)
        status = self.window.remote_status.text()
        self.assertIn("已发送 120 帧", status)
        self.assertIn("已接收 340 帧", status)
        self.assertIn("无异常", status)

    def test_failed_session_surfaces_human_error(self):
        self.window.apply_overview(overview([
            session(callId="c2", state="closed", live=False,
                    last_error="frame-timeout", ended_at=1_700_000_030_000)]))
        self.window.remote_sessions.setCurrentRow(0)
        status = self.window.remote_status.text()
        self.assertIn("无帧超时", status)
        self.assertIn("已自动断开", status)
        row = self.window.remote_sessions.item(0).text()
        self.assertIn("无帧超时", row)

    def test_capability_revoke_error_is_explained(self):
        self.window.apply_overview(overview([
            session(callId="c3", state="closed", live=False,
                    last_error="capability-revoked")]))
        self.window.remote_sessions.setCurrentRow(0)
        self.assertIn("撤销", self.window.remote_status.text())

    def test_settings_counts_only_live_sessions(self):
        self.window.apply_overview(overview([
            session(callId="c1"),
            session(callId="c2", state="closed", live=False,
                    last_error="peer-hangup")]))
        self.assertIn("活动媒体会话：1", self.window.settings_text.text())

    def test_selected_call_id_is_the_row_identity(self):
        self.window.remote_sessions.setCurrentRow(0)
        self.assertEqual(
            self.window.remote_sessions.currentItem().data(Qt.UserRole), "c1")


if __name__ == "__main__":
    unittest.main()
