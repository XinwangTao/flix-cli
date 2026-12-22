"""远程会话视图：live 指标 + last_error 的人话显示（QT_QPA_PLATFORM=offscreen）。

v2.9 验收点：GUI 远程会话视图在 offscreen 下能显示 frames/bytes 与 last_error，
且机器码被翻成人话（排障时不要求用户知道 ``frame-timeout`` 是什么）。
"""
from __future__ import annotations

import os
import threading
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
#
# 但**不能**在 import 期直接赋值：pytest 先把同批模块全部 import 完再跑用例，
# 模块级 `gui.LocalApi.discover = staticmethod(...)` 会把生产实现从类上真的
# 删掉，同批任何调用 `discover(...)` 的用例于是 TypeError。所以改成
# setUpModule 装、tearDownModule 原样还回去（见 _stub / _ORIGINALS）。
_ORIGINALS: dict = {}
_MISSING = object()


def _stub(obj, name, replacement) -> None:
    """装上 stub，并记住原属性，收尾时逐字节还原。"""
    _ORIGINALS[(obj, name)] = obj.__dict__.get(name, _MISSING)
    setattr(obj, name, replacement)


def join_workers(window) -> None:
    """等本窗口的 API 线程真正退出。

    ``closeEvent`` 只给 worker 1500ms，而 Windows 上连一个没人监听的端口
    要先等完 connection-refused（实测 ~2.0s）：最后一个 QThread 于是在解释器
    退出时才被回收，Qt 直接 abort（"QThread: Destroyed while thread is still
    running"，exit 0xC0000409）。``run()`` 里没有事件循环，``quit()`` 不会让
    它提前结束，只能老实 wait。
    """
    for worker in window.live_threads():
        if worker.isRunning():
            worker.wait(10_000)


def setUpModule() -> None:
    _stub(gui.LocalApi, "discover",
          staticmethod(lambda first_port=8898, **_: None))
    _stub(gui.MainWindow, "start_local_daemon", lambda self, *a, **k: None)
    _stub(gui.MainWindow, "_discovery_done", lambda self, found: None)
    _stub(gui.MainWindow, "load_snapshot", lambda self, call_id: None)


def _settle_windows() -> None:
    """关窗 → 排空排队信号 → 再把（信号里可能新起的）worker 等掉。

    关窗只是让 closeEvent 停表；排队中的 ``failed`` 信号要到 processEvents
    才投递，而 ``fail()`` 自己会再起一个 discovery worker。所以不能"关一次
    就 join 一次"，得循环到没有活着的 worker 为止。
    """
    for _ in range(3):
        for widget in QApplication.allWidgets():
            if isinstance(widget, gui.MainWindow):
                widget.close()
        QApplication.processEvents()
        pending = [worker
                   for widget in QApplication.allWidgets()
                   if isinstance(widget, gui.MainWindow)
                   for worker in widget.live_threads() if worker.isRunning()]
        if not pending:
            return
        for worker in pending:
            worker.wait(10_000)


def tearDownModule() -> None:
    """先收干净窗口，再把 stub 换回生产实现（别把污染留给同批后面的文件）。"""
    _settle_windows()
    for widget in QApplication.allWidgets():
        if isinstance(widget, gui.MainWindow):
            widget.deleteLater()
    QApplication.processEvents()
    for (obj, name), original in _ORIGINALS.items():
        if original is _MISSING:
            delattr(obj, name)
        else:
            setattr(obj, name, original)
    _ORIGINALS.clear()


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
        join_workers(self.window)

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


class WorkerJoinTests(unittest.TestCase):
    """关窗时 worker 必须等它真的结束，否则解释器退出阶段 Qt 会 abort。"""

    def test_join_waits_for_a_running_worker(self):
        window = make_window([session()])
        join_workers(window)  # 构造时 refresh() 起的那个先收掉再替换
        gate = threading.Event()
        window.worker = gui.ApiThread(lambda: gate.wait(10))
        window.worker.start()
        threading.Timer(0.2, gate.set).start()
        join_workers(window)
        self.assertFalse(window.worker.isRunning())
        window.close()
        window.deleteLater()


if __name__ == "__main__":
    unittest.main()
