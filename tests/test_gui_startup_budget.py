"""启动 / 停止 / 关窗路径上的等待必须有上限。

前两条路都在 GUI 线程上跑，早先都没有上限：

- `MainWindow.start_local_daemon` 先同步 `LocalApi.discover` 30 次（每轮还带
  自己的预算），再进 `_stop_stale_daemons`；
- `_stop_stale_daemons` 对 6 个候选端口各发一次 `/api/overview`，用的是
  `_request` 默认的 30 秒超时 —— 端口只 accept 不回复时就是 6×30 秒。

第三条路是关窗：`closeEvent` 对每个 worker `quit()` + `wait(1500)`，可
`ApiThread.run()` 里是一次阻塞 HTTP，`quit()` 无效、1.5 秒也不够。等完线程
仍在跑，窗口一析构就 abort（0xC0000409，日志只有
"QThread: Destroyed while thread is still running"）。这里锁住三件事：关窗
有界、跑着的 worker 被托管到 finished、关窗后到达的失败信号不再起线程。

不启动 GUI 窗口外的任何东西、不启动 daemon、不碰 8891：生命周期动作
（discover / overviews / Popen / os.kill）都换成能记录参数的假实现，断言
「问了几次、每次最多等多久」以及「判定逻辑没有变」。真实 socket 预算由
`tests/test_gui_api_discover.py` 用回环假端口覆盖。
"""
from __future__ import annotations

import os
import time
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    import PySide6  # noqa: F401
except ImportError:  # GUI 是可选依赖，基础环境（CI）里跳过
    raise unittest.SkipTest("PySide6 not installed")

from PySide6.QtWidgets import QApplication  # noqa: E402

import flixcli.gui as gui  # noqa: E402

APP = QApplication.instance() or QApplication([])


class StubWindow(SimpleNamespace):
    """`start_local_daemon` / `_stop_stale_daemons` 只用到这几个成员。

    真的 `MainWindow` 会拉起 QTimer、工作线程和 overview 轮询，这些用例要测的
    只是「等待有没有上限」，没有理由把整个窗口搬进来。
    """

    def __init__(self, api_port: int = 18998):
        super().__init__()
        self.api_port = api_port
        self.retry_calls = 0
        self.retry_results = []
        self.retry_failures = []
        self.offline_detail = mock.Mock()
        self.start_daemon_button = mock.Mock()
        self.port_free = True
        self.pid_on_port = None
        # 用例只验证「有上限」这件事，没必要真等产品默认的 3 秒。
        self.ATTACH_WAIT = 0.35
        self.ATTACH_PROBE_TIMEOUT = gui.MainWindow.ATTACH_PROBE_TIMEOUT
        self.ATTACH_PROBE_BUDGET = gui.MainWindow.ATTACH_PROBE_BUDGET

    def retry_connection(self) -> None:
        self.retry_calls += 1

    # `retry_connection` 现在把网络活派给 worker，回到主线程走这两个槽；桩窗口
    # 只需要「能接信号」。
    def _retry_done(self, result) -> None:
        self.retry_results.append(result)

    def _retry_failed(self, detail) -> None:
        self.retry_failures.append(detail)

    def _port_free(self, port: int) -> bool:
        # 8891 是官方 Flix 的端口，这里绝不去 bind：判定结果是参数。
        return self.port_free

    def _pid_on_port(self, port: int):
        return self.pid_on_port


class StartLocalDaemonTests(unittest.TestCase):
    """`start_local_daemon` 的等待窗口与探测上限。"""

    def test_probes_carry_a_bound_and_the_wait_window_is_capped(self):
        window = StubWindow()
        window._stop_stale_daemons = mock.Mock(return_value=False)
        calls: list[tuple[int, dict]] = []

        def fake_discover(first_port=8898, **kwargs):
            calls.append((first_port, kwargs))
            return None

        with mock.patch.object(gui.LocalApi, "discover", staticmethod(fake_discover)):
            began = time.monotonic()
            gui.MainWindow.start_local_daemon(window)
            elapsed = time.monotonic() - began

        self.assertTrue(calls, "根本没探测")
        for _first, kwargs in calls:
            self.assertIn("timeout", kwargs,
                          "探测没带上限，等于把默认 30 秒超时又请回来")
            self.assertLessEqual(kwargs["timeout"], 1.0)
            self.assertIn("budget", kwargs)
            self.assertLessEqual(kwargs["budget"], 2.0)
            # 闸门可以短，身份核对不行：daemon 首次 overview 要跑端口探测
            # （desktop_api `_PORT_DEADLINE_S = 6.0`），拿闸门的窗口去等它就会
            # 把活着的 daemon 判成离线。
            self.assertIn("identity", kwargs)
            self.assertGreaterEqual(kwargs["identity"], 6.0,
                                    "身份核对窗口比 daemon 的端口探测还短")
        self.assertLess(elapsed, gui.MainWindow.ATTACH_WAIT + 1.0,
                        f"等待窗口没有上限，花了 {elapsed:.2f}s")
        self.assertEqual(window.retry_calls, 1, "窗口内没发现 daemon 就应该尝试附着一次")
        window._stop_stale_daemons.assert_called_once()

    def test_attach_accepts_a_daemon_whose_first_overview_is_slow(self):
        """刚起来的 daemon 首次 overview 要 2 秒，也必须在等待窗口内被认出来。

        用真回环假服务跑（不 mock discover）：overview 慢 2 秒、闸门 /api/self
        立刻回。身份窗口若和闸门一样短，这里就会判成「没有 daemon」，于是多走
        一遍停旧 daemon + 重连，界面白冻好几秒。
        """
        from test_gui_api_discover import FakePort, overview

        slow = FakePort("json", overview(), overview_delay=2.0)
        self.addCleanup(slow.close)
        window = StubWindow(api_port=slow.port)
        window._stop_stale_daemons = mock.Mock(return_value=False)
        discover_calls: list[dict] = []
        # 先抓住原绑定方法再替换，否则 spy 里的调用会调回自己（无限递归）。
        real_discover = gui.LocalApi.discover

        def spy(first_port=8898, **kwargs):
            discover_calls.append(kwargs)
            return real_discover(first_port, **kwargs)

        with mock.patch.object(gui.LocalApi, "CANDIDATE_PORTS", ()), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FLIX_API_PORT", None)
            gui.LocalApi.reset_discovery_cache()
            self.addCleanup(gui.LocalApi.reset_discovery_cache)
            with mock.patch.object(gui.LocalApi, "discover",
                                   staticmethod(spy)):
                began = time.monotonic()
                gui.MainWindow.start_local_daemon(window)
                elapsed = time.monotonic() - began

        self.assertTrue(discover_calls)
        self.assertEqual(window.retry_calls, 1,
                         "慢 overview 的真 daemon 没被认出，掉进了停旧 daemon 那条路")
        window._stop_stale_daemons.assert_not_called()
        self.assertLess(elapsed, gui.MainWindow.ATTACH_WAIT + 3.0,
                        f"认出 daemon 花了 {elapsed:.2f}s")

    def test_retry_connection_does_not_block_the_gui_thread(self):
        """重连的两次网络等待都不许发生在 GUI 线程上。

        以前一次 discover（最坏 9.5s）+ 一次 overview（默认 30s）同步跑在
        主线程：慢端口就是半分钟白窗口。现在主线程只派发，慢 overview 在
        worker 里，回来才贴结果 —— 而且 overview 仍带身份上限。
        """
        window = StubWindow(api_port=18998)
        found = gui.LocalApi(18998)
        seen: list[float] = []

        def slow_get(path, timeout=30):
            seen.append(timeout)
            time.sleep(0.5)
            return {"self": {"port": 8891}, "devices": []}

        found.get = slow_get
        worker_box = {}
        real_thread = gui.ApiThread
        # worker 体是 MainWindow 的 staticmethod：桩窗口要能按属性取到它。
        window._probe_local_service = gui.MainWindow._probe_local_service

        def fake_thread(fn):
            worker = real_thread(fn)
            worker_box["worker"] = worker
            return worker

        with mock.patch.object(gui.LocalApi, "discover",
                               new=mock.Mock(return_value=found)) as discover, \
                mock.patch.object(gui, "ApiThread", fake_thread):
            began = time.monotonic()
            gui.MainWindow.retry_connection(window)
            elapsed = time.monotonic() - began
            self.assertLess(elapsed, 0.2,
                            f"retry 没有异步，主线程等了 {elapsed:.2f}s")
            worker = worker_box.get("worker")
            self.assertIsNotNone(worker, "没有派发 worker")
            self.assertTrue(worker.wait(5000), "worker 没跑完")
            self.assertTrue(seen, "worker 没读 overview")
            kwargs = discover.call_args.kwargs
        self.assertLessEqual(seen[0], gui.LocalApi.IDENTITY_TIMEOUT,
                             f"overview 用了 {seen[0]}s，会把界面冻住")
        self.assertLessEqual(kwargs.get("budget", 0), gui.LocalApi.PROBE_BUDGET,
                             "retry 用了比默认更大的扫描预算")
        self.assertGreaterEqual(kwargs.get("identity", 0),
                                gui.LocalApi.IDENTITY_TIMEOUT,
                                "身份核对窗口比 daemon 的端口探测还短")
        gui._forget_worker(worker)

    def test_retry_after_close_starts_no_worker(self):
        """关窗后按钮/QTimer 迟到的一次重连不许再起线程。"""
        window = StubWindow(api_port=18998)
        window._closing = True
        with mock.patch.object(gui, "ApiThread") as worker_cls:
            gui.MainWindow.retry_connection(window)
        worker_cls.assert_not_called()

    def test_late_retry_result_does_not_restart_or_talk_to_daemon(self):
        """关窗后才到的重连结果：不停 daemon、不改界面。"""
        window = StubWindow(api_port=18998)
        window._closing = True
        window._heal_device_port = mock.Mock(return_value=False)
        window.statusBar = mock.Mock()
        window.refresh = mock.Mock()
        window.offline_detail = mock.Mock()
        window.start_daemon_button = mock.Mock()
        found = gui.LocalApi(18998)
        gui.MainWindow._retry_done(window, {"found": found,
                                            "overview": {"self": {"port": 18991}}})
        window._heal_device_port.assert_not_called()
        window.statusBar.assert_not_called()
        window.refresh.assert_not_called()
        gui.MainWindow._retry_failed(window, "boom")
        window.offline_detail.setText.assert_not_called()

    def test_wait_window_default_is_small(self):
        """产品承诺：等一个新 daemon 绑定端口是秒级，不是几十秒。"""
        self.assertTrue(0 < gui.MainWindow.ATTACH_WAIT <= 5.0,
                        f"ATTACH_WAIT={gui.MainWindow.ATTACH_WAIT!r}")

    def test_successful_probe_attaches_instead_of_spawning(self):
        window = StubWindow()
        found = gui.LocalApi(18998)
        window._stop_stale_daemons = mock.Mock(return_value=False)
        with mock.patch.object(gui.LocalApi, "discover",
                               staticmethod(lambda first_port=8898, **_: found)), \
                mock.patch("subprocess.Popen") as popen:
            gui.MainWindow.start_local_daemon(window)
        self.assertEqual(window.retry_calls, 1)
        popen.assert_not_called()
        window._stop_stale_daemons.assert_not_called()

    def test_force_start_skips_the_wait_and_spawns_once(self):
        window = StubWindow()
        with mock.patch.object(gui.LocalApi, "discover") as discover, \
                mock.patch.object(gui, "QTimer") as qtimer, \
                mock.patch("subprocess.Popen") as popen, \
                mock.patch("builtins.open", mock.mock_open()), \
                mock.patch("flixcli.config.APP_DIR", self._tmp_dir()):
            gui.MainWindow.start_local_daemon(window, force=True)

        discover.assert_not_called()
        popen.assert_called_once()
        argv = popen.call_args.args[0]
        self.assertIn("serve", argv)
        self.assertIn("--device-port", argv)
        self.assertIn("8891", argv)
        self.assertIn("--api-port", argv)
        self.assertIn("18998", argv)
        qtimer.singleShot.assert_called_once()
        window.start_daemon_button.setEnabled.assert_called_once_with(False)

    def _tmp_dir(self):
        import tempfile
        from pathlib import Path
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name)


class StopStaleDaemonsTests(unittest.TestCase):
    """`_stop_stale_daemons` 的探测上限与判定不变。"""

    def _window(self) -> StubWindow:
        return StubWindow()

    def test_overviews_are_read_in_one_bounded_batch(self):
        window = self._window()
        seen: list[dict] = []

        def fake_overviews(ports, **kwargs):
            seen.append({"ports": tuple(ports), **kwargs})
            return {}

        with mock.patch.object(gui.LocalApi, "overviews",
                               staticmethod(fake_overviews)):
            self.assertTrue(gui.MainWindow._stop_stale_daemons(window))

        self.assertEqual(len(seen), 1, "还在逐个端口串行问答")
        self.assertEqual(seen[0]["ports"], tuple(gui.LocalApi.CANDIDATE_PORTS))
        timeout = seen[0].get("timeout")
        self.assertIsNotNone(timeout, "没给上限就等于默认 30 秒")
        self.assertLessEqual(timeout, gui.LocalApi.IDENTITY_TIMEOUT)

    def test_current_build_daemon_is_never_killed(self):
        window = self._window()
        payload = {"version": gui.APP_VERSION, "build": gui.APP_BUILD,
                   "self": {"pid": 4321}}
        with mock.patch.object(gui.LocalApi, "overviews",
                               staticmethod(lambda ports, **_: {8898: payload})), \
                mock.patch.object(gui.LocalApi, "CANDIDATE_PORTS", (8898,)), \
                mock.patch.object(gui.LocalApi, "get",
                                  side_effect=gui.ApiError("offline")), \
                mock.patch("os.kill") as kill:
            self.assertFalse(gui.MainWindow._stop_stale_daemons(window))
        kill.assert_not_called()

    def test_only_the_foreign_daemon_pid_is_stopped(self):
        window = self._window()
        payload = {"version": "0.0.1", "build": "old-build",
                   "self": {"pid": 4321}}
        with mock.patch.object(gui.LocalApi, "overviews",
                               staticmethod(lambda ports, **_: {8898: payload})), \
                mock.patch.object(gui.LocalApi, "CANDIDATE_PORTS", (8898,)), \
                mock.patch.object(gui.LocalApi, "get",
                                  side_effect=gui.ApiError("offline")), \
                mock.patch("os.kill") as kill:
            self.assertTrue(gui.MainWindow._stop_stale_daemons(window))
        kill.assert_called_once()
        self.assertEqual(kill.call_args.args[0], 4321)

    def test_daemon_without_pid_field_falls_back_to_port_owner(self):
        window = self._window()
        window.pid_on_port = 777
        payload = {"version": "0.0.1", "build": "old-build"}
        with mock.patch.object(gui.LocalApi, "overviews",
                               staticmethod(lambda ports, **_: {8898: payload})), \
                mock.patch.object(gui.LocalApi, "CANDIDATE_PORTS", (8898,)), \
                mock.patch.object(gui.LocalApi, "get",
                                  side_effect=gui.ApiError("offline")), \
                mock.patch("os.kill") as kill:
            self.assertTrue(gui.MainWindow._stop_stale_daemons(window))
        self.assertEqual(kill.call_args.args[0], 777)

    def test_silent_port_is_not_stopped(self):
        """没答 overview 的端口不动手：判不出身份就不许停进程。"""
        window = self._window()
        with mock.patch.object(gui.LocalApi, "overviews",
                               staticmethod(lambda ports, **_: {})), \
                mock.patch.object(gui.LocalApi, "CANDIDATE_PORTS", (8898,)), \
                mock.patch.object(gui.LocalApi, "get",
                                  side_effect=gui.ApiError("offline")), \
                mock.patch("os.kill") as kill:
            self.assertTrue(gui.MainWindow._stop_stale_daemons(window))
        kill.assert_not_called()


class OverviewsCollectorTests(unittest.TestCase):
    """`LocalApi.overviews` 是新加的并发收集器，自身也要有上限。"""

    def test_probes_ports_concurrently(self):
        state = {"active": 0, "peak": 0}

        def fake_get(self_api, path, timeout=30):
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            time.sleep(0.15)
            state["active"] -= 1
            return {"self": {"pid": 1}, "devices": [], "version": "x", "build": "y"}

        with mock.patch.object(gui.LocalApi, "get", fake_get):
            found = gui.LocalApi.overviews((1, 2, 3, 4), timeout=1.0)

        self.assertEqual(set(found), {1, 2, 3, 4})
        self.assertGreaterEqual(state["peak"], 2, "overviews 还是串行的")

    def test_calls_carry_the_given_bound(self):
        seen: list[float] = []

        def fake_get(self_api, path, timeout=30):
            seen.append(timeout)
            return {"self": {"pid": 1}, "devices": []}

        with mock.patch.object(gui.LocalApi, "get", fake_get):
            gui.LocalApi.overviews((8898,), timeout=0.4)

        self.assertEqual(seen, [0.4])

    def test_default_bound_is_the_identity_timeout(self):
        seen: list[float] = []
        with mock.patch.object(gui.LocalApi, "get",
                               lambda self_api, path, timeout=30:
                               seen.append(timeout) or {"self": {"pid": 1}}):
            gui.LocalApi.overviews((8898,))
        self.assertEqual(seen, [gui.LocalApi.IDENTITY_TIMEOUT])
        self.assertGreater(gui.LocalApi.IDENTITY_TIMEOUT, 6.0)


class SlowWorker:
    """一个真 QThread，但 `run()` 里睡够指定时长（模拟阻塞 HTTP）。"""

    def __init__(self, seconds: float = 3.0, *, fail: bool = True):
        self.seconds = seconds
        self.worker = None
        self._fail = fail

    def __enter__(self):
        seconds, fail = self.seconds, self._fail

        def body():
            time.sleep(seconds)
            if fail:
                raise gui.ApiError("slow request failed")
            return {}

        self.worker = gui.ApiThread(body)
        return self.worker

    def __exit__(self, *exc_info):
        # 用例结束前必须把线程收干净，否则下一个用例会继承一个还在跑的
        # QThread —— 这正是本文件要防的东西。
        if self.worker is not None:
            if not self.worker.wait(8000):
                self.worker.terminate()
                self.worker.wait(3000)
        gui._forget_worker(self.worker)
        return False


class CloseEventLifecycleTests(unittest.TestCase):
    """关窗不许销毁还在跑的 QThread，也不许让排队信号再起探测。"""

    def setUp(self):
        # 关窗用例只关心生命周期。三件事必须在动手之前就挡掉，否则一次排队
        # 信号就能把这个用例变成「真去连 daemon、真起进程」的现场测试：
        # - `get` 直接失败（不连本机任何服务）；
        # - `discover` 恒为 None（不扫候选端口）；
        # - `Popen` / `_port_free` 换成假的（绝不 spawn daemon、绝不 bind 8891）。
        for patcher in (
                mock.patch.object(gui.LocalApi, "get",
                                  side_effect=gui.ApiError("offline")),
                mock.patch.object(gui.LocalApi, "discover",
                                  staticmethod(lambda *a, **k: None)),
                mock.patch("subprocess.Popen"),
                mock.patch.object(gui.MainWindow, "_port_free",
                                  staticmethod(lambda port: False))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(gui.LocalApi.reset_discovery_cache)
        self.addCleanup(self._drain_lingering)
        self.window = None

    @staticmethod
    def _drain_lingering() -> None:
        """用例结束时不让仍在跑的 QThread 跨用例存活。"""
        for worker in list(gui._LINGERING_WORKERS):
            if not worker.wait(8000):
                worker.terminate()
                worker.wait(3000)
            gui._forget_worker(worker)

    def tearDown(self):
        window = self.window
        if window is not None:
            try:
                window.timer.stop()
                window._closing = True
                window.deleteLater()
            except RuntimeError:
                pass
        APP.processEvents()

    def make_window(self):
        window = gui.MainWindow(19999)
        window.timer.stop()
        window._closing = False
        self.window = window
        return window

    def test_close_is_bounded_even_with_a_thread_slower_than_the_old_wait(self):
        """线程比旧的 wait(1500) 还慢得多时，关窗也不能跟着等。

        老实现 `wait(1500)` 会把关窗冻住 1.5 秒，然后留下一个 running 线程：
        既卡又崩。这里线程要 4 秒，关窗必须在几百毫秒内结束。
        """
        window = self.make_window()
        with SlowWorker(4.0) as slow:
            window._discovery_worker = slow
            slow.start()
            time.sleep(0.05)  # 让 run() 真的进到阻塞点
            began = time.monotonic()
            window.close()
            elapsed = time.monotonic() - began
            self.assertLess(elapsed, 1.0, f"关窗被慢线程拖了 {elapsed:.2f}s")
            self.assertTrue(slow.isRunning(), "用例前提：关窗时线程还在跑")
            # 关键不变量：还在跑的 QThread 必须仍被持有。
            self.assertIn(slow, gui._LINGERING_WORKERS,
                          "running QThread 没被托管，析构时就会 0xC0000409")
            self.assertGreater(gui.MainWindow.CLOSE_WAIT_MS, 0)
            self.assertLess(gui.MainWindow.CLOSE_WAIT_MS, 1500,
                            "又把 1.5 秒的全量等待请回来了")

    def test_held_worker_is_released_once_it_finishes(self):
        """托管只是「先别销毁」，线程自己结束后要自动摘掉，不能越攒越多。"""
        window = self.make_window()
        with SlowWorker(0.6) as slow:
            window._discovery_worker = slow
            slow.start()
            time.sleep(0.05)
            window.close()
            self.assertIn(slow, gui._LINGERING_WORKERS)
            self.assertTrue(slow.wait(5000), "线程没有在预期时间内结束")
            deadline = time.monotonic() + 2.0
            while slow in gui._LINGERING_WORKERS and time.monotonic() < deadline:
                APP.processEvents()
                time.sleep(0.01)
            self.assertNotIn(slow, gui._LINGERING_WORKERS,
                             "finished 之后还挂在登记表里（内存泄漏）")

    def test_late_failure_after_close_does_not_start_discovery(self):
        """关窗后排队到达的 failed 信号不许再起一次 discover。"""
        window = self.make_window()
        window._closing = True
        with mock.patch.object(gui, "ApiThread", autospec=True) as worker_cls:
            window.fail("late failure")
        worker_cls.assert_not_called()

    def test_close_marks_the_window_and_blocks_restart_paths(self):
        """`_closing` 是唯一闸门：refresh/discovery/自动拉起都要看它。"""
        window = self.make_window()
        with SlowWorker(1.2) as slow:
            window._discovery_worker = slow
            slow.start()
            time.sleep(0.05)
            window.close()
            self.assertTrue(window._closing, "关窗没有立起闸门")
            window.offline_mode = False
            with mock.patch.object(gui, "ApiThread", autospec=True) as worker_cls:
                window.refresh()
                window._discovery_done(None)
                window.start_local_daemon()
            worker_cls.assert_not_called()
            self.assertFalse(getattr(window, "_auto_start_tried", False),
                             "关窗后还在走「自动拉起 daemon」那条路")

    def test_close_guard_covers_every_queued_slot(self):
        """排队到达的槽一个都不能漏：漏掉的会弹模态框或 SIGTERM daemon。

        不是 use-after-free（窗口没设 WA_DeleteOnClose，os._exit 之前不会销毁
        控件），而是关窗瞬间还能弹出「是否配对」对话框、还能去停一个 daemon、
        还能把状态栏/更新横幅改一遍。
        """
        window = self.make_window()
        window._closing = True
        payload = {"self": {"id": "me", "port": 18991}, "devices": [],
                   "groups": [], "pendingPairs": [{"id": "p1"}],
                   "settings": {"saveDir": "D:/dl"}}
        with mock.patch.object(gui.MainWindow, "_heal_device_port") as heal, \
                mock.patch.object(gui.MainWindow,
                                  "maybe_prompt_pair_requests") as prompt, \
                mock.patch.object(gui.MainWindow, "populate_sidebar") as sidebar, \
                mock.patch.object(gui.MainWindow, "refresh") as refresh, \
                mock.patch.object(window, "statusBar") as status, \
                mock.patch.object(window, "update_now_button", mock.Mock()) as now_btn, \
                mock.patch.object(window, "update_banner", mock.Mock()) as banner:
            window.apply_overview(payload)
            window.action_done({"ok": True}, lambda _r: None)
            window.fail_update_prefetch("boom")
            window.apply_update_check({"status": "update-available",
                                       "latest": "9.9.9"})
            window._scan_done({"found": [{"id": 1}]})
        heal.assert_not_called()
        prompt.assert_not_called()
        sidebar.assert_not_called()
        refresh.assert_not_called()
        status.assert_not_called()
        now_btn.show.assert_not_called()
        banner.show.assert_not_called()

    def test_live_threads_covers_every_api_thread_attribute(self):
        """`live_threads()` 必须是窗口上全部 ApiThread 的超集。

        漏掉一个就等于关窗/退出时没人收它 —— `_model_copy_thread` 就是这样
        被漏掉的（它的兄弟 `_model_stats_thread` 在表里）。所以既按属性名扫一遍，
        也把已知的那几个显式按到位。
        """
        window = self.make_window()
        # 正确的实现要认得这三个槽；不进 live_threads 的线程在退出时会漏收。
        for name in ("_model_copy_thread", "_model_stats_thread", "_retry_worker"):
            setattr(window, name, gui.ApiThread(lambda: None))
            self.assertIn(getattr(window, name), window.live_threads(),
                          f"{name} 是 ApiThread，但 live_threads() 不收它")
        for name, value in list(vars(window).items()):
            if name.startswith("__"):
                continue
            if isinstance(value, gui.ApiThread):
                self.assertIn(value, window.live_threads(),
                              f"{name} 是 ApiThread，但 live_threads() 不收它")

    def test_close_collects_or_holds_every_live_thread(self):
        """关窗时窗口上所有 ApiThread 都要「收到」或「托管」，一个都不许丢。"""
        window = self.make_window()
        with SlowWorker(4.0) as slow:
            window._model_copy_thread = slow
            slow.start()
            time.sleep(0.05)
            window.close()
            self.assertTrue(window._closing)
            self.assertIn(slow, gui._LINGERING_WORKERS,
                          "关窗没有收下 model copy 的线程")

    def test_shutdown_join_uses_one_shared_deadline(self):
        """退出收尾总时长要落在预算内，不能「每个线程各等 2 秒」串起来。"""
        with SlowWorker(3.0, fail=False) as a:
            with SlowWorker(3.0, fail=False) as b:
                with SlowWorker(3.0, fail=False) as c:
                    workers = [a, b, c]
                    for worker in workers:
                        worker.start()
                    time.sleep(0.05)
                    began = time.monotonic()
                    gui._join_threads_bounded(workers, budget=0.4)
                    elapsed = time.monotonic() - began
                    self.assertLess(elapsed, 1.2,
                                    f"三个线程串行各等一次，花了 {elapsed:.2f}s")
                    for worker in workers:
                        self.assertIn(worker, gui._LINGERING_WORKERS,
                                      "没退出的线程必须被持有")


class PortStateThirdStateTests(unittest.TestCase):
    """端口徽标的第三态：与占用态共用同一个徽标，但文案/提示必须区分。

    语义断言放在 `tests/test_gui_port_badge.py`；这里只守「三态切换之后不残留
    上一种状态」这条跨态不变量（同一个控件复用，最容易留下旧 tooltip）。
    """

    def setUp(self):
        for patcher in (
                mock.patch.object(gui.LocalApi, "get",
                                  side_effect=gui.ApiError("offline")),
                mock.patch.object(gui.LocalApi, "discover",
                                  staticmethod(lambda *a, **k: None))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.window = gui.MainWindow(19999)
        self.window.timer.stop()
        self.window.offline_mode = False
        self.addCleanup(self._close)

    def _close(self):
        try:
            self.window._closing = True
            self.window.timer.stop()
            self.window.deleteLater()
        except RuntimeError:
            pass
        APP.processEvents()

    def overview(self, device: dict) -> dict:
        return {"self": {"id": "me", "port": 8891}, "devices": [], "groups": [],
                "settings": {}, "ports": {"device": device}}

    def test_tooltip_does_not_leak_between_states(self):
        generated = self.window.port_badge
        self.window.apply_overview(self.overview(
            {"state": "in_use_foreign", "port": 8891, "degraded": True,
             "owner_name": "flix.exe", "owner_pid": 42}))
        self.assertIn("占用者", generated.toolTip())
        self.window.apply_overview(self.overview(
            {"state": "ok", "port": 8891, "degraded": False,
             "probe_error": "TimeoutError: netstat"}))
        self.assertNotIn("占用者", generated.toolTip(),
                         "第三态沿用了占用态的工具提示")
        self.assertIn("诊断", generated.text())
        self.window.apply_overview(self.overview(
            {"state": "ok", "port": 8891, "degraded": False}))
        self.assertEqual(generated.toolTip(), "")
        self.assertTrue(generated.isHidden())


if __name__ == "__main__":
    unittest.main()
