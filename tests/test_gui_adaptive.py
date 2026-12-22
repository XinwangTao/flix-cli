"""Adaptive layout, material gating and motion preference.

Three things the upstream sheet cannot express on its own: the sidebar has to
follow the window width, labels must ellipsize at whatever width they really
get instead of a build-time guess, and Windows accessibility switches must be
able to suspend the translucent material.
"""
from __future__ import annotations

import contextlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    import PySide6  # noqa: F401
except ImportError:  # 基础环境没有 GUI 依赖时跳过
    raise unittest.SkipTest("PySide6 not installed")

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from flixcli import gui

APP = QApplication.instance() or QApplication([])


@contextlib.contextmanager
def isolated_daemon():
    """Replace the host's daemon/discovery hooks for one test only.

    Assigning these on the module at import time used to leak into every other
    GUI test: pytest imports all test modules during collection, so the stub
    stayed installed and `test_gui_api_discover` (which drives the real
    `LocalApi.discover`) got a lambda that rejects its keyword arguments.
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
        for worker in pending:
            worker.wait(10_000)


def tearDownModule() -> None:
    """模块收尾：别把活线程留给解释器退出阶段。"""
    settle_windows()
    for window in live_windows():
        window.deleteLater()
    QApplication.processEvents()


def snapshot():
    image = QImage(1600, 1000, QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.darkGreen)
    return image, QPoint(0, 0)


class AdaptiveTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(isolated_daemon())
        self._tmp = tempfile.TemporaryDirectory()
        self._patch = mock.patch.object(
            gui, "PREFS_FILE", Path(self._tmp.name) / "prefs.json")
        self._patch.start()
        self.window = gui.MainWindow(19998, snapshot=snapshot())
        self.window.timer.stop()
        self.window.offline_mode = True
        self.window.show()

    def tearDown(self):
        settle_windows([self.window])
        self.window.deleteLater()
        APP.processEvents()
        self._patch.stop()
        self._tmp.cleanup()

    def test_sidebar_narrows_at_the_breakpoint(self):
        self.window.resize(1100, 760)
        APP.processEvents()
        self.assertEqual(self.window.sidebar_panel.width(), gui.MainWindow.SIDEBAR_NARROW)
        self.window.resize(1280, 840)
        APP.processEvents()
        self.assertEqual(self.window.sidebar_panel.width(), gui.MainWindow.SIDEBAR_WIDE)

    def test_elided_label_follows_its_real_width(self):
        label = gui.ElidedLabel("珠海飞达电子有限公司二号厂房装配线")
        label.show()
        APP.processEvents()
        label.resize(72, 20)
        APP.processEvents()
        self.assertTrue(label.text().endswith("…"), label.text())
        label.resize(480, 20)
        APP.processEvents()
        self.assertEqual(label.text(), label.fullText())

    def test_high_contrast_suspends_glass(self):
        self.window.set_glass(True)
        self.assertTrue(self.window._glass_visible())
        with mock.patch.object(gui, "system_contrast_enabled", return_value=True):
            self.assertFalse(self.window._glass_visible())
            self.window._restyle()
            self.assertFalse(self.window.glass_check.isChecked())
            self.assertFalse(self.window.glass_check.isEnabled())
            self.assertTrue(self.window.glass, "the preference itself is kept")
        self.window._restyle()
        self.assertTrue(self.window._glass_visible())

    def test_motion_preference_skips_the_page_fade(self):
        self.window.set_animations(False)
        self.window.set_mode("settings")
        APP.processEvents()
        self.assertEqual(self.window.workspace_stack.currentIndex(), 4)
        self.assertIsNone(self.window.workspace_stack.currentWidget().graphicsEffect())
        self.assertFalse(self.window.motion_check.isChecked())


class GlassSheetTests(unittest.TestCase):
    def test_glass_only_touches_the_functional_layer(self):
        clear = gui.styles_for("dark")
        glass = gui.styles_for("dark", glass=True)
        self.assertIn("QWidget#glassRoot { background: transparent; }", clear)
        self.assertIn("QFrame#rail { background: rgba(", glass)
        self.assertIn("QFrame#sidebar { background: rgba(", glass)
        self.assertIn("QStatusBar { background: rgba(", glass)
        self.assertNotIn("QWidget#page { background: rgba(", glass)


if __name__ == "__main__":
    unittest.main()
