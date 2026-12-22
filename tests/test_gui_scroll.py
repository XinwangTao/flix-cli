"""Transcript scroll policy.

Opening a conversation lands on the newest message; scrolling up must stay
where the reader put it (new messages only raise the "new messages" pill).
"""
from __future__ import annotations

import contextlib
import inspect
import os
import time
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    import PySide6  # noqa: F401
except ImportError:  # GUI 是可选依赖，基础环境（CI）里跳过
    raise unittest.SkipTest("PySide6 not installed")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import flixcli.gui as gui  # noqa: E402

APP = QApplication.instance() or QApplication([])


@contextlib.contextmanager
def isolated_daemon():
    """Isolate the window from any daemon on the host, for one test only.

    Discovery would find it and asynchronously replace the fake payload in the
    middle of an assertion. Installed at import time this stub outlived the
    module (pytest imports every test module during collection), so the real
    `LocalApi.discover` unit tests got a lambda without their keywords.
    """
    with mock.patch.object(gui.LocalApi, "discover",
                           mock.Mock(return_value=None)), \
            mock.patch.object(gui.MainWindow, "start_local_daemon",
                              mock.Mock(return_value=None)), \
            mock.patch.object(gui.MainWindow, "_discovery_done",
                              mock.Mock(return_value=None)):
        yield


def _hooked_attributes():
    return ((gui.LocalApi, "discover"),
            (gui.MainWindow, "start_local_daemon"),
            (gui.MainWindow, "_discovery_done"))


_REAL_HOOKS: dict[tuple, object] = {}


def setUpModule():
    """Snapshot the real hooks as *descriptors*, before anything can stub them."""
    for owner, name in _hooked_attributes():
        _REAL_HOOKS[(owner, name)] = owner.__dict__.get(name)


def tearDownModule():
    """Put every hook back exactly as it was declared, whatever a test did.

    The per-test context manager already restores on its own; this is the
    safety net for a test that dies mid-`setUp` (then no context exits) and it
    deliberately re-uses the raw `__dict__` entry: assigning the *unwrapped*
    function would demote `classmethod` to an instance method, so the next
    module's `discover(port, timeout=...)` would get `cls` as `port`.
    """
    for (owner, name), original in _REAL_HOOKS.items():
        if original is not None:
            setattr(owner, name, original)


def join_workers(window) -> None:
    """Join the workers this test owns before Qt tears its wrappers down.

    A QThread wrapper destroyed while `run()` is still alive is SIGABRT
    ("QThread: Destroyed while thread is still running"), so close-then-join,
    bounded so a wedged worker cannot hang the suite forever.
    """
    for worker in window.live_threads():
        try:
            if worker.isRunning():
                worker.quit()
                worker.wait(5000)
        except RuntimeError:  # already deleted by Qt
            pass

ME = "fp-me"
PEER = "fp-peer"
OTHER = "fp-other"


def bubbles_for(peer: str, count: int = 40) -> list[dict]:
    return [
        {"id": f"{peer}-{i}", "from": peer if i % 2 else ME, "to": peer,
         "type": 0, "time": 1_700_000_000_000 + i * 60_000, "groupId": "",
         "content": f"{i:02d} " + "这是一条用来撑满时间线的测试消息。" * 3}
        for i in range(count)
    ]


def settle(window, ms: int = 150) -> None:
    """Compute geometry, then wait until the scroll state stops moving.

    A fixed qWait() was load-sensitive: on a busy 8 GB host the anchor timers
    sometimes had not fired yet, turning a green suite red at random.
    """
    layout = window.timeline_widget.layout()
    if layout is not None:
        layout.activate()
    bar = window.timeline.verticalScrollBar()
    deadline = time.monotonic() + max(ms / 1000.0, 1.0)
    hard_stop = deadline + 2.0
    last = None
    stable = 0
    while time.monotonic() < hard_stop:
        QTest.qWait(50)
        current = (bar.value(), bar.maximum(), bool(window._follow_tail),
                   len(window._timeline_rows))
        if current == last:
            stable += 1
            if stable >= 3 and time.monotonic() >= deadline:
                return
        else:
            stable = 0
            last = current
        if stable >= 3:
            return


def make_window() -> gui.MainWindow:
    window = gui.MainWindow(19999)  # nothing listening: refresh just fails
    window.timer.stop()
    window.offline_mode = True
    window._auto_start_tried = True
    window.resize(1000, 620)
    window.self_id = ME
    window.payload = {
        "bubbles": bubbles_for(PEER) + bubbles_for(OTHER),
        "devices": [{"fingerprint": PEER, "alias": "TABLET"},
                    {"fingerprint": OTHER, "alias": "PHONE"}],
        "groups": [],
    }
    window.current = {"kind": "device", "key": PEER}
    window._timeline_signature = None
    window.show()
    window.render_current()   # puts the chat page on the stack, then renders
    settle(window, 200)
    return window


class ScrollPolicyTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(isolated_daemon())
        self.window = make_window()
        self.bar = self.window.timeline.verticalScrollBar()

    def tearDown(self):
        self.window.close()
        join_workers(self.window)

    def assert_at_tail(self):
        self.assertGreater(self.bar.maximum(), 0)
        self.assertEqual(self.bar.value(), self.bar.maximum())

    def test_open_conversation_lands_on_newest(self):
        self.assert_at_tail()

    def test_switching_conversation_lands_on_newest(self):
        self.bar.setValue(0)
        QTest.qWait(30)
        self.window.current = {"kind": "device", "key": OTHER}
        self.window.render_current()
        settle(self.window)
        self.assert_at_tail()

    def test_scroll_up_is_not_yanked_by_new_message(self):
        self.bar.setValue(0)
        QTest.qWait(30)
        before = self.bar.value()
        self.window.payload["bubbles"].append(
            {"id": "new-1", "from": PEER, "to": ME, "type": 0,
             "time": 1_700_000_900_000, "groupId": "", "content": "新消息"})
        self.window.render_timeline()
        settle(self.window)
        self.assertEqual(self.bar.value(), before)
        self.assertLess(self.bar.value(), self.bar.maximum())
        self.assertTrue(
            self.window.new_msg_btn.isVisible(),
            f"value={self.bar.value()} max={self.bar.maximum()} "
            f"follow={self.window._follow_tail} user={self.window._user_scrolled} "
            f"text={self.window.new_msg_btn.text()!r}")
        self.assertIn("新消息", self.window.new_msg_btn.text())

    def test_reclick_open_conversation_returns_to_newest(self):
        self.bar.setValue(0)
        QTest.qWait(30)

        class Item:
            def data(self, _role):
                return {"kind": "device", "key": PEER}

        self.window._on_entity_clicked(Item())
        settle(self.window)
        self.assert_at_tail()
        self.assertFalse(self.window.new_msg_btn.isVisible())

    def test_clicking_the_sidebar_row_returns_to_newest(self):
        self.window.populate_sidebar()
        QTest.qWait(30)
        item = next(self.window.entity_list.item(i)
                    for i in range(self.window.entity_list.count())
                    if (self.window.entity_list.item(i).data(Qt.UserRole) or
                        {}).get("key") == PEER)
        rect = self.window.entity_list.visualItemRect(item)

        QTest.mouseClick(self.window.entity_list.viewport(), Qt.LeftButton,
                         pos=rect.center())
        settle(self.window)
        self.assert_at_tail()

        self.bar.setValue(0)
        QTest.qWait(30)
        QTest.mouseClick(self.window.entity_list.viewport(), Qt.LeftButton,
                         pos=rect.center())
        settle(self.window)
        self.assert_at_tail()


    def test_append_keeps_the_reader_anchored(self):
        self.bar.setValue(self.bar.maximum() // 2)
        QTest.qWait(30)
        anchor_key, anchor_offset = self.window._scroll_anchor()
        widget = self.window._timeline_rows[anchor_key]
        self.assertEqual(
            widget.y() - self.bar.value(), anchor_offset,
            f"anchor={anchor_key} y={widget.y()} value={self.bar.value()} "
            f"max={self.bar.maximum()} follow={self.window._follow_tail} "
            f"user={self.window._user_scrolled}")

        self.window.payload["bubbles"].insert(0, {
            "id": "new-tail", "from": PEER, "to": ME, "type": 0,
            "time": 1_700_000_900_000, "groupId": "", "content": "新消息"})
        self.window.render_timeline()
        settle(self.window, 450)

        widget = self.window._timeline_rows[anchor_key]
        self.assertEqual(
            widget.y() - self.bar.value(), anchor_offset,
            f"anchor={anchor_key} y={widget.y()} value={self.bar.value()} "
            f"max={self.bar.maximum()} follow={self.window._follow_tail} "
            f"user={self.window._user_scrolled}")

    def test_status_change_remounts_only_the_changed_row(self):
        files = []
        for i in range(6):
            files.append({
                "id": f"f{i}", "from": PEER if i % 2 else ME, "to": PEER,
                "type": 3, "time": 1_700_000_000_000 + i * 60_000,
                "groupId": "",
                "content": {"name": f"file-{i}.bin", "size": 1024,
                            "state": 1, "progress": 0.1},
            })
        self.window.payload = {"bubbles": list(reversed(files)),
                               "devices": [{"fingerprint": PEER, "alias": "TABLET"}]}
        self.window._timeline_signature = None
        self.window.render_timeline()
        settle(self.window)
        before = {key: id(row) for key, row in self.window._timeline_rows.items()}
        self.assertIn("msg:f3", before,
                      f"rows={sorted(before)} sel={self.window.timeline_selection()!r} "
                      f"rebuild={self.window._timeline_rebuilding}")

        files[3]["content"]["progress"] = 0.7
        self.window.payload = {"bubbles": list(reversed(files)),
                               "devices": self.window.payload["devices"]}
        self.window.render_timeline()
        settle(self.window, 450)
        after = {key: id(row) for key, row in self.window._timeline_rows.items()}
        self.assertIn("msg:f3", after,
                      f"after={sorted(after)} sel={self.window.timeline_selection()!r}")

        self.assertNotEqual(after["msg:f3"], before["msg:f3"])
        for key in before:
            if key != "msg:f3":
                self.assertEqual(after[key], before[key], key)


    def test_capped_history_drops_only_the_oldest_row(self):
        base = 1_700_000_000_000
        bubbles = [{"id": f"m{i}", "from": PEER if i % 2 else ME, "to": PEER,
                    "type": 0, "time": base + (100 - i) * 60_000, "groupId": "",
                    "content": f"消息 {i}"} for i in range(100)]  # newest first
        devices = [{"fingerprint": PEER, "alias": "TABLET"}]
        self.window.payload = {"bubbles": bubbles, "devices": devices}
        self.window._timeline_signature = None
        self.window.render_timeline()
        settle(self.window)
        before = {key: id(row) for key, row in self.window._timeline_rows.items()}

        self.bar.setValue(self.bar.maximum() // 2)
        QTest.qWait(30)
        anchor_key, anchor_offset = self.window._scroll_anchor()

        newest = {"id": "m100", "from": PEER, "to": ME, "type": 0,
                  "time": base + 1_000_000, "groupId": "", "content": "最新消息"}
        self.window.payload = {"bubbles": [newest] + bubbles[:-1],
                               "devices": devices}
        self.window.render_timeline()
        settle(self.window, 450)
        after = {key: id(row) for key, row in self.window._timeline_rows.items()}

        self.assertNotIn("msg:m99", after)
        self.assertIn("msg:m100", after)
        for key in before:
            if key != "msg:m99":
                self.assertEqual(after[key], before[key],
                                 f"{key} must keep its widget")
        widget = self.window._timeline_rows[anchor_key]
        self.assertEqual(
            widget.y() - self.bar.value(), anchor_offset,
            f"anchor={anchor_key} y={widget.y()} value={self.bar.value()} "
            f"max={self.bar.maximum()} follow={self.window._follow_tail} "
            f"user={self.window._user_scrolled}")


class IsolationHygieneTests(unittest.TestCase):
    """The stub must not outlive a test: collection order is not a contract."""

    def test_stub_restores_the_real_discovery_descriptor(self):
        original = _REAL_HOOKS[(gui.LocalApi, "discover")]
        with isolated_daemon():
            self.assertIsNot(gui.LocalApi.__dict__["discover"], original)
        self.assertIs(gui.LocalApi.__dict__["discover"], original)
        self.assertIsInstance(gui.LocalApi.__dict__["discover"], classmethod)
        self.assertTrue(inspect.ismethod(gui.LocalApi.discover))
        params = inspect.signature(gui.LocalApi.discover).parameters
        for name in ("first_port", "timeout", "budget", "identity"):
            self.assertIn(name, params,
                          f"real discover lost {name!r}: {params}")

    def test_stub_restores_the_daemon_hooks(self):
        with isolated_daemon():
            self.assertIsNot(gui.MainWindow.__dict__["start_local_daemon"],
                             _REAL_HOOKS[(gui.MainWindow, "start_local_daemon")])
        for owner, name in ((gui.MainWindow, "start_local_daemon"),
                            (gui.MainWindow, "_discovery_done")):
            self.assertIs(owner.__dict__.get(name),
                          _REAL_HOOKS[(owner, name)], name)


if __name__ == "__main__":
    unittest.main()
