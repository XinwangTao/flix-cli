"""启动探测的等待预算：`LocalApi.discover` 不许把空白页拖成分钟级。

背景：`discover` 原本逐端口串行探测，每次都是 `_request` 的 30 秒超时。
端口被「只 accept 不回复」的进程占着（防火墙丢包、假死守护、占着端口的
旧代理都长这样）时，一次启动要等 6×30 秒，用户看到的就是空白窗口。

这里用真实 loopback socket 造出三类端口，测的是可观察行为而不是实现：

- 静默端口：accept 之后既不回复也不关闭 —— 只有短超时能救；
- 死端口：没人监听，立刻 ECONNREFUSED；
- flixcli 端口：`/api/overview` 返回带 version/build 的 JSON。

要守三件事：总耗时被预算卡住、成功端口能被选中（且顺序可预期）、并发探测
不留线程。这里不启动 GUI，也不碰真 daemon。
"""
from __future__ import annotations

import json
import os
import socket
import threading
import time
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    import PySide6  # noqa: F401
except ImportError:  # GUI 是可选依赖，基础环境（CI）里跳过
    raise unittest.SkipTest("PySide6 not installed")

import flixcli.gui as gui  # noqa: E402


def overview(**overrides) -> dict:
    """一份能通过 version/build 校验的 /api/overview。"""
    payload = {
        "self": {"id": "fp-test", "alias": "test", "port": 8891, "pid": 4242},
        "devices": [],
        "groups": [],
        "version": gui.APP_VERSION,
        "build": gui.APP_BUILD,
    }
    payload.update(overrides)
    return payload


class FakePort:
    """一个真监听的假服务，按 mode 决定「静默」还是「回 JSON」。

    `overview_delay` 让 `/api/overview` 慢回：真 daemon 首次 overview 要跑一次
    端口占用探测（desktop_api `_PORT_DEADLINE_S = 6.0`），比探测窗口慢是常态，
    不是故障。`only_self` 模拟官方 Flix 桌面端（答 /api/self、没有 overview）。
    """

    def __init__(self, mode: str = "silent", payload: dict | None = None,
                 *, overview_delay: float = 0.0, only_self: bool = False):
        self.mode = mode
        self.payload = payload if payload is not None else overview()
        self.overview_delay = overview_delay
        self.only_self = only_self
        self._stop = threading.Event()
        self._conns: list[socket.socket] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self.port = int(self._sock.getsockname()[1])
        self._thread = threading.Thread(
            target=self._serve, name=f"fake-port-{self.port}", daemon=True)
        self._thread.start()

    # -- 服务端 ---------------------------------------------------------
    def _serve(self) -> None:
        self._sock.settimeout(0.05)
        while not self._stop.is_set():
            try:
                conn, _addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            if self.mode == "silent":
                # 关键：收下连接，既不发响应也不关闭。客户端只能靠自己的
                # 超时脱身 —— 30 秒默认值就是这么把启动卡死的。
                self._conns.append(conn)
                continue
            try:
                self._answer(conn)
            except OSError:
                pass
            finally:
                conn.close()

    def _answer(self, conn: socket.socket) -> None:
        conn.settimeout(0.5)
        with conn:
            raw = conn.recv(65536)
            path = request_path(raw)
            if self.only_self and not path.startswith("/api/self"):
                # 官方 Flix 桌面端没有 /api/overview：身份核对必须在这里停下。
                conn.sendall(b"HTTP/1.1 404 Not Found\r\n"
                             b"Content-Length: 0\r\n"
                             b"Connection: close\r\n\r\n")
                return
            if self.overview_delay and path.startswith("/api/overview"):
                time.sleep(self.overview_delay)
            body = json.dumps(self.payload).encode("utf-8")
            conn.sendall(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                b"Connection: close\r\n\r\n" + body)

    # -- 生命周期 -------------------------------------------------------
    def close(self) -> None:
        self._stop.set()
        for conn in self._conns:
            try:
                conn.close()
            except OSError:
                pass
        self._conns.clear()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2)


def request_path(raw: bytes) -> str:
    """HTTP 请求行里的路径；畸形请求当作「不是 /api/self」。"""
    try:
        return raw.split(b" ")[1].decode("latin-1")
    except (IndexError, UnicodeDecodeError):
        return ""


def closed_port() -> int:
    """拿一个「没人监听」的端口号。"""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])
    finally:
        probe.close()


class DiscoverBudgetTests(unittest.TestCase):
    def setUp(self):
        # 本机可能有 daemon 在跑，环境里也可能设了 FLIX_API_PORT：两者都会让
        # 「探测所有候选端口」这件事变得不可控，所以先摘干净。
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("FLIX_API_PORT", None)
        gui.LocalApi.reset_discovery_cache()
        self.addCleanup(gui.LocalApi.reset_discovery_cache)
        self._servers: list[FakePort] = []
        self._baseline_threads = set(threading.enumerate())

    def tearDown(self):
        for server in self._servers:
            server.close()

    # -- helpers ---------------------------------------------------------
    def server(self, mode: str = "silent", payload: dict | None = None,
               **kwargs) -> FakePort:
        fake = FakePort(mode, payload, **kwargs)
        self._servers.append(fake)
        return fake

    def patch_ports(self, ports) -> None:
        patcher = mock.patch.object(gui.LocalApi, "CANDIDATE_PORTS", tuple(ports))
        patcher.start()
        self.addCleanup(patcher.stop)

    def discover_threads(self) -> list[threading.Thread]:
        return [t for t in threading.enumerate()
                if t.name.startswith("flix-discover")]

    # -- 预算：默认值必须小，整轮必须被卡住 ------------------------------
    def test_default_budget_is_small(self):
        """默认预算就是产品承诺：单端口要短，整轮要更短。"""
        self.assertTrue(0 < gui.LocalApi.PROBE_TIMEOUT <= 2.0,
                        f"PROBE_TIMEOUT={gui.LocalApi.PROBE_TIMEOUT!r}")
        self.assertTrue(0 < gui.LocalApi.PROBE_BUDGET <= 3.0,
                        f"PROBE_BUDGET={gui.LocalApi.PROBE_BUDGET!r}")

    def test_silent_ports_do_not_block_startup(self):
        """两个「只 accept 不回复」的端口也不能把启动拖过预算。

        用默认预算跑：串行 30 秒超时的实现在这里会等 60 秒，先红后绿。
        """
        silent_a = self.server()
        silent_b = self.server()
        self.patch_ports((silent_a.port, silent_b.port))
        began = time.monotonic()
        found = gui.LocalApi.discover(silent_a.port)
        elapsed = time.monotonic() - began
        self.assertIsNone(found)
        self.assertLess(elapsed, gui.LocalApi.PROBE_BUDGET + 1.5,
                        f"discover 等了 {elapsed:.2f}s")

    def test_budget_is_enforced_for_many_silent_ports(self):
        """端口再多，整轮也只花预算这么多 —— 预算管的是墙钟时间。"""
        silent = [self.server() for _ in range(4)]
        self.patch_ports(tuple(s.port for s in silent))
        began = time.monotonic()
        found = gui.LocalApi.discover(silent[0].port,
                                      timeout=0.25, budget=0.6)
        elapsed = time.monotonic() - began
        self.assertIsNone(found)
        self.assertLess(elapsed, 1.6, f"discover 等了 {elapsed:.2f}s")

    def test_dead_ports_are_bounded_by_the_budget(self):
        """没人监听的端口也受预算约束。

        注意：Windows 上某些防火墙/网络策略会把 loopback 的 SYN 直接丢掉而
        不是回 RST，于是「死端口」不会秒失败，而是等满超时——旧实现就是在这
        种机器上把「没有 daemon」拖到 6×30 秒的。
        """
        ports = tuple(closed_port() for _ in range(4))
        self.patch_ports(ports)
        began = time.monotonic()
        self.assertIsNone(gui.LocalApi.discover(ports[0]))
        elapsed = time.monotonic() - began
        self.assertLess(elapsed, gui.LocalApi.PROBE_BUDGET + 0.6,
                        f"死端口探测等了 {elapsed:.2f}s")

    # -- 集成：真 daemon 首次 overview 可能比探测窗口慢 ------------------
    def test_identity_budget_covers_the_daemon_port_check(self):
        """身份核对的上限必须大于 daemon 自己的端口探测 deadline（6 秒）。

        `/api/overview` 是唯一带 version/build 的身份来源，但它首次被请求时要
        先跑一次「设备通道端口被谁占着」（desktop_api `_PORT_DEADLINE_S = 6.0`）。
        用探测窗口（1.5 秒）等它，会把**活着的** daemon 判成离线 —— 用户看到
        的是升级后窗口一直空着。
        """
        self.assertGreater(gui.LocalApi.IDENTITY_TIMEOUT, 6.0)

    def test_slow_overview_daemon_is_accepted(self):
        """overview 比探测窗口慢的真 daemon 也必须连上。"""
        slow = self.server("json", overview(), overview_delay=2.0)
        self.patch_ports((slow.port,))
        began = time.monotonic()
        found = gui.LocalApi.discover(slow.port)
        elapsed = time.monotonic() - began
        self.assertIsNotNone(found, "慢 overview 的真 daemon 被判成离线")
        self.assertEqual(found.base, f"http://127.0.0.1:{slow.port}")
        self.assertLess(elapsed, gui.LocalApi.IDENTITY_TIMEOUT + 1.0,
                        f"等慢 overview 花了 {elapsed:.2f}s")

    def test_self_only_service_is_rejected_quickly(self):
        """官方 Flix 桌面端答 /api/self 但没有 /api/overview：要立刻否掉。"""
        official = self.server("json", overview(), only_self=True)
        self.patch_ports((official.port,))
        began = time.monotonic()
        self.assertIsNone(gui.LocalApi.discover(official.port))
        self.assertLess(time.monotonic() - began, 1.0)

    def test_accepted_call_keeps_the_wall_clock_bound_the_contract_promises(self):
        """`discover` 承诺的整轮上限 = 闸门预算 + 身份窗口，不能无界。

        慢 overview 必须被接受，所以整轮不可能只有 PROBE_BUDGET；但它也不能
        超过 budget + IDENTITY_TIMEOUT —— 那是调用方（GUI 线程）真正被冻住的
        时长上限。
        """
        slow = self.server("json", overview(), overview_delay=2.0)
        self.patch_ports((slow.port,))
        began = time.monotonic()
        found = gui.LocalApi.discover(slow.port)
        elapsed = time.monotonic() - began
        self.assertIsNotNone(found)
        self.assertEqual(gui.LocalApi.discover_ceiling(),
                         gui.LocalApi.PROBE_BUDGET + gui.LocalApi.IDENTITY_TIMEOUT)
        self.assertLess(elapsed, gui.LocalApi.discover_ceiling(),
                        f"整轮 {elapsed:.2f}s 超了承诺上限")

    def test_slow_first_port_cannot_hide_a_live_later_port_forever(self):
        """更靠前的慢端口最多占用自己的探测窗口，不能让整轮无界等待。"""
        slow = self.server()          # 静默：闸门就失败，一个窗口出局
        live = self.server("json", overview())
        self.patch_ports((slow.port, live.port))
        began = time.monotonic()
        found = gui.LocalApi.discover(slow.port, timeout=0.3, budget=0.6)
        elapsed = time.monotonic() - began
        self.assertIsNotNone(found)
        self.assertEqual(found.base, f"http://127.0.0.1:{live.port}")
        self.assertLess(elapsed, 1.5, f"被慢端口拖了 {elapsed:.2f}s")

    # -- 选择：谁能用、谁优先 ---------------------------------------------
    def test_successful_port_returns_api_client(self):
        """慢端口 + 死端口夹着真服务，也必须拿回真服务的客户端。"""
        silent = self.server()
        api = self.server("json", overview())
        dead = closed_port()
        self.patch_ports((silent.port, api.port))
        began = time.monotonic()
        found = gui.LocalApi.discover(dead, timeout=0.3, budget=1.0)
        elapsed = time.monotonic() - began
        self.assertIsNotNone(found)
        self.assertEqual(found.base, f"http://127.0.0.1:{api.port}")
        self.assertLess(elapsed, 2.0, f"成功端口等了 {elapsed:.2f}s")

    def test_preference_order_is_the_candidate_order(self):
        """两个都能用：按候选顺序取，不按谁先回答。"""
        first = self.server("json", overview())
        second = self.server("json", overview())
        self.patch_ports((first.port, second.port))
        found = gui.LocalApi.discover(first.port, timeout=0.3, budget=1.0)
        self.assertIsNotNone(found)
        self.assertEqual(found.base, f"http://127.0.0.1:{first.port}")

    def test_env_port_is_preferred_over_first_port(self):
        """FLIX_API_PORT 指定了端口就先试它（用户显式选择的端口不该被绕过）。"""
        env_api = self.server("json", overview())
        other = self.server("json", overview())
        self.patch_ports((other.port,))
        os.environ["FLIX_API_PORT"] = str(env_api.port)
        found = gui.LocalApi.discover(closed_port(), timeout=0.3, budget=1.0)
        self.assertIsNotNone(found)
        self.assertEqual(found.base, f"http://127.0.0.1:{env_api.port}")

    def test_foreign_overview_is_not_accepted(self):
        """答了 /api/overview 但 build 不对：不是我们要的 daemon，不能要。"""
        wrong = self.server("json", overview(build="other-build"))
        right = self.server("json", overview())
        self.patch_ports((wrong.port, right.port))
        found = gui.LocalApi.discover(wrong.port, timeout=0.3, budget=1.0)
        self.assertIsNotNone(found)
        self.assertEqual(found.base, f"http://127.0.0.1:{right.port}")

    def test_only_foreign_overviews_means_no_api(self):
        wrong = self.server("json", overview(version="0.0.1", build="other-build"))
        self.patch_ports((wrong.port,))
        self.assertIsNone(gui.LocalApi.discover(wrong.port,
                                              timeout=0.3, budget=1.0))

    # -- 缓存：连过的端口不该每轮再扫一遍 --------------------------------
    def test_successful_port_is_cached_for_the_next_call(self):
        """缓存/显式端口命中时立刻返回，不等静默端口走完探测窗口。

        注意缓存只是**排序提示**（见「缓存不许盖过显式端口」两条）：它排在被
        显式指定的端口之后，所以这里调用方传的就是同一个活端口 —— 早先那种
        「缓存短路、连显式端口都不看」的行为已经按需求去掉了。
        """
        silent = self.server()
        api = self.server("json", overview())
        self.patch_ports((silent.port, api.port))
        first = gui.LocalApi.discover(api.port, timeout=0.3, budget=1.0)
        self.assertIsNotNone(first)
        self.assertEqual(gui.LocalApi._last_good_port, api.port)
        began = time.monotonic()
        again = gui.LocalApi.discover(api.port, timeout=0.3, budget=1.0)
        elapsed = time.monotonic() - began
        self.assertIsNotNone(again)
        self.assertEqual(again.base, first.base)
        self.assertLess(elapsed, 0.2,
                        f"命中还等了静默端口 {elapsed:.2f}s")

    def test_stale_cache_falls_back_to_a_fresh_sweep(self):
        """缓存的端口没了（daemon 重启换了端口）就要重扫，不能返回死客户端。"""
        api = self.server("json", overview())
        self.patch_ports((api.port,))
        self.assertIsNotNone(gui.LocalApi.discover(api.port,
                                                  timeout=0.3, budget=1.0))
        self.assertEqual(gui.LocalApi._last_good_port, api.port)
        api.close()
        self._servers.remove(api)
        self.assertIsNone(gui.LocalApi.discover(closed_port(),
                                               timeout=0.3, budget=1.0))
        self.assertIsNone(gui.LocalApi._last_good_port)

    def test_cache_stage_is_inside_the_budget(self):
        """缓存所在的那一段等待必须和整轮共用一个预算，不能各算各的。

        老实现先单独核对缓存端口（min(1.5, 2.5)），再给整轮一个满预算：一个
        卡住的缓存端口就能把一次启动拖成两段之和。
        """
        cached = self.server()  # 静默：连得上、永远不回复
        self.patch_ports((cached.port,))
        gui.LocalApi._last_good_port = cached.port
        began = time.monotonic()
        self.assertIsNone(gui.LocalApi.discover(closed_port()))
        elapsed = time.monotonic() - began
        self.assertLess(elapsed, gui.LocalApi.PROBE_BUDGET + 0.5,
                        f"缓存阶段没有计入总预算，等了 {elapsed:.2f}s")

    def test_cache_does_not_override_the_caller_port(self):
        """调用方显式给了一个能用的端口，缓存里那个不许把它顶掉。"""
        cached_api = self.server("json", overview())
        other = self.server("json", overview())
        self.patch_ports((cached_api.port, other.port))
        self.assertIsNotNone(gui.LocalApi.discover(cached_api.port,
                                                  timeout=0.3, budget=1.0))
        self.assertEqual(gui.LocalApi._last_good_port, cached_api.port)
        found = gui.LocalApi.discover(other.port, timeout=0.3, budget=1.0)
        self.assertIsNotNone(found)
        self.assertEqual(found.base, f"http://127.0.0.1:{other.port}",
                         "缓存盖过了调用方端口")

    def test_cache_does_not_override_the_env_port(self):
        """FLIX_API_PORT 是用户显式选择，缓存不许抢先返回另一个端口。"""
        cached_api = self.server("json", overview())
        env_api = self.server("json", overview())
        self.patch_ports((cached_api.port, env_api.port))
        self.assertIsNotNone(gui.LocalApi.discover(cached_api.port,
                                                  timeout=0.3, budget=1.0))
        self.assertEqual(gui.LocalApi._last_good_port, cached_api.port)
        os.environ["FLIX_API_PORT"] = str(env_api.port)
        found = gui.LocalApi.discover(closed_port(), timeout=0.3, budget=1.0)
        self.assertIsNotNone(found)
        self.assertEqual(found.base, f"http://127.0.0.1:{env_api.port}",
                         "缓存盖过了 FLIX_API_PORT")

    # -- 清理：并发探测的线程不许攒下来 ----------------------------------
    def test_probe_threads_are_cleaned_up(self):
        """探测线程要么自己超时退出，要么被回收；多次探测不许越积越多。"""
        silent = [self.server() for _ in range(3)]
        self.patch_ports(tuple(s.port for s in silent))
        for _ in range(3):
            self.assertIsNone(gui.LocalApi.discover(silent[0].port,
                                                   timeout=0.2, budget=0.4))
            deadline = time.monotonic() + 2.0
            while self.discover_threads() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(self.discover_threads(), [],
                             "探测线程没有退出，会随每次探测累积")
        self.assertEqual(set(threading.enumerate()) - self._baseline_threads
                         - {t for t in threading.enumerate()
                            if t.name.startswith("fake-port-")},
                         set())


if __name__ == "__main__":
    unittest.main()
