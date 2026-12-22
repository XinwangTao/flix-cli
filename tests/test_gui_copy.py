"""Copying from the transcript: selection survives polls, and copy works.

The old renderer tore the transcript down on every 2.5 s poll, which killed
any selection mid-drag — Ctrl+A / Ctrl+C / right-click copy all seemed broken.
"""
from __future__ import annotations

import contextlib
import os
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    import PySide6  # noqa: F401
except ImportError:  # GUI 是可选依赖，基础环境（CI）里跳过
    raise unittest.SkipTest("PySide6 not installed")

from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

import flixcli.gui as gui  # noqa: E402

APP = QApplication.instance() or QApplication([])


@contextlib.contextmanager
def isolated_daemon():
    """Keep the host's real daemon out of the window, for one test only.

    The previous module-level assignment leaked past this file: pytest imports
    every test module during collection, so `test_gui_api_discover` ran against
    the stub (and its `timeout=` keyword) instead of the real classmethod.
    """
    with mock.patch.object(gui.LocalApi, "discover",
                           mock.Mock(return_value=None)), \
            mock.patch.object(gui.MainWindow, "start_local_daemon",
                              mock.Mock(return_value=None)), \
            mock.patch.object(gui.MainWindow, "_discovery_done",
                              mock.Mock(return_value=None)):
        yield


def live_windows() -> list:
    return [widget for widget in QApplication.allWidgets()
            if isinstance(widget, gui.MainWindow)]


def join_workers(window) -> None:
    """等本窗口的 API 线程真正退出（与 test_gui_remote 同一套收尾模式）。

    ``closeEvent`` 只给每个 worker 1500ms，而 Windows 上连一个没人监听的
    端口要先等完 connection-refused（实测 ~2.0s）：那一个 QThread 于是活到
    解释器退出时才被回收，Qt 直接 abort（"QThread: Destroyed while thread is
    still running"，exit 0xC0000409）。``run()`` 里没有事件循环，``quit()``
    不会让它提前结束，只能老实 wait。
    """
    for worker in window.live_threads():
        if worker.isRunning():
            worker.wait(10_000)


def settle_windows(windows=None) -> None:
    """关窗 → 排空排队信号 → 再把（信号里可能新起的）worker 等掉。

    关窗只是让 closeEvent 停表；排队中的 ``failed`` 信号要到 processEvents
    才投递，而 ``fail()`` 自己会再起一个 discovery worker。所以不能"关一次
    就 join 一次"，得循环到没有活着的 worker 为止。
    """
    for _ in range(3):
        windows = live_windows() if windows is None else windows
        for window in windows:
            if window.isVisible():
                window.close()
        QApplication.processEvents()
        pending = [worker for window in windows
                   for worker in window.live_threads() if worker.isRunning()]
        if not pending:
            return
        for window in windows:
            join_workers(window)


def tearDownModule() -> None:
    """模块收尾：别把活线程留给解释器退出阶段。"""
    settle_windows()
    for window in live_windows():
        window.deleteLater()
    QApplication.processEvents()

PEER = "fp-peer"
ME = "fp-me"
BUBBLES = [
    {"id": "b1", "from": PEER, "to": ME, "type": 0, "time": 1_700_000_000_000,
     "groupId": "", "content": "第一行\n第二行"},
    {"id": "b2", "from": ME, "to": PEER, "type": 0, "time": 1_700_000_060_000,
     "groupId": "", "content": "收到"},
]


def make_window() -> gui.MainWindow:
    window = gui.MainWindow(19999)  # nothing listening: refresh just fails
    window.timer.stop()
    window.offline_mode = True
    window._auto_start_tried = True
    window.self_id = ME
    window.payload = {"bubbles": BUBBLES, "devices": [{"fingerprint": PEER, "alias": "TABLET"}]}
    window.current = {"kind": "device", "key": PEER}
    window._timeline_signature = None
    window.show()          # offscreen, but selection needs a laid-out widget
    window.render_timeline()
    return window


def bubble_labels(window) -> list[QLabel]:
    return [w for w in window.timeline_widget.findChildren(QLabel)
            if w.objectName() == "bubbleText"]


def label_with(window, needle: str) -> QLabel:
    for label in bubble_labels(window):
        if needle in label.text():
            return label
    raise AssertionError(f"no bubble containing {needle!r}")


class CopyTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(isolated_daemon())
        self.window = make_window()

    def tearDown(self):
        # 关窗只等每个 worker 1500ms，Windows 上 connection-refused 要 ~2s，
        # 必须把它等真结束，否则 QThread 活到解释器退出阶段，Qt 直接 abort。
        settle_windows([self.window])
        self.window.deleteLater()
        APP.processEvents()

    def test_bubbles_are_selectable_by_keyboard(self):
        labels = bubble_labels(self.window)
        self.assertEqual(len(labels), 2)
        for label in labels:
            self.assertTrue(label.textInteractionFlags() & gui.Qt.TextSelectableByMouse)
            self.assertTrue(label.textInteractionFlags() & gui.Qt.TextSelectableByKeyboard)

    def test_selection_is_reported(self):
        label = label_with(self.window, "第一行")
        label.setSelection(0, 3)
        self.assertTrue(self.window.timeline_selection().startswith("第一行"))

    def test_render_is_skipped_when_nothing_changed(self):
        before = bubble_labels(self.window)
        self.window.render_timeline()
        after = bubble_labels(self.window)
        self.assertEqual([id(w) for w in before], [id(w) for w in after],
                         "identical frames must not rebuild the transcript")

    def test_live_selection_survives_an_append(self):
        label = label_with(self.window, "第一行")
        label.setSelection(0, 3)
        fresh = dict(BUBBLES[0], id="b3", time=1_700_000_120_000, content="新消息")
        self.window.payload = {"bubbles": [fresh] + BUBBLES,
                               "devices": self.window.payload["devices"]}
        before = [id(w) for w in bubble_labels(self.window)]
        self.window.render_timeline()
        after = [id(w) for w in bubble_labels(self.window)]
        self.assertEqual(after[:len(before)], before,
                         "an append must not remount the existing rows")
        self.assertEqual(len(after), len(before) + 1)
        self.assertTrue(self.window.timeline_selection().startswith("第一行"),
                        "the highlight must survive the append")

    def test_live_selection_defers_a_structural_rebuild(self):
        label = label_with(self.window, "第一行")
        label.setSelection(0, 3)
        changed = [dict(bubble) for bubble in BUBBLES]
        changed[0]["time"] = 1_700_000_999_000  # rewrites a mounted row
        self.window.payload = {"bubbles": changed,
                               "devices": self.window.payload["devices"]}
        before = [id(w) for w in bubble_labels(self.window)]
        self.window.render_timeline()
        self.assertEqual([id(w) for w in bubble_labels(self.window)], before,
                         "a rewrite while selecting would drop the highlight")

    def test_copy_all_writes_the_whole_conversation(self):
        self.window.copy_all_messages()
        text = QApplication.clipboard().text()
        self.assertIn("TABLET：第一行", text)
        self.assertIn("我：收到", text)

    def test_copy_all_uses_file_names(self):
        self.window.payload["bubbles"] = BUBBLES + [
            {"id": "b4", "from": PEER, "to": ME, "type": 3, "time": 1_700_000_180_000,
             "groupId": "", "content": {"name": "photo.png"}}]
        self.window.copy_all_messages()
        self.assertIn("[文件] photo.png", QApplication.clipboard().text())


if __name__ == "__main__":
    unittest.main()
