"""v2.8.0：端口候选覆盖 8892 +「发现即自动配对」（指数退避 / 去重）。

实机前提（Lead 2026-11-26 在真机验证）：手机上官方 Flix
（com.ifreedomer.flix 2.0.7）监听的是 **8892**，`POST /ping_v2` 回 200 +
它自己的 deviceModal；旧候选 `(8891, 18991)` 永远连不到它 —— 这是互通失败
的直接原因。注意 ``WEB_PORT_DEFAULT`` 也是 8892（我们 web 页的约定端口），
两者数值相同、语义不同，web 端口默认值**不许**被改掉。

自动配对（发起侧）：发现未配对设备 → ``askPairDevice``（extra.auto=true）
→ 对端回 ``{0: success}`` → 用 ``/ping_v2`` 反证该地址确实自称该指纹 →
写库。失败按 1s/2s/4s/… 指数退避（上限 5 分钟），在途去重，成功后不再发起。
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import inspect
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from flixcli import DEVICE_PORT, PROBE_PORTS, WEB_PORT_DEFAULT  # noqa: E402
from flixcli import cli as cli_mod  # noqa: E402
from flixcli import daemon_runtime, discovery  # noqa: E402
from flixcli.channel import PeerError  # noqa: E402
from flixcli.config import Store  # noqa: E402
from flixcli.daemon_runtime import (AutoPairBackoff, auto_pair_once,  # noqa: E402
                                    probe_ports)
from flixcli.routing import ALT_DEVICE_PORTS, _probe_ports  # noqa: E402

PEER_FP = "5d1e5d32-4d0a-4c9b-9f2a-31c0b7a9e111"
PEER_IP = "192.168.1.50"


class _SandboxMixin:
    """每个测试一个临时 APPDATA + 临时数据库：不碰真实 %APPDATA%\\flixcli。"""

    def _open_sandbox(self) -> None:
        self._appdata = tempfile.TemporaryDirectory(
            prefix="flixcli-autopair-appdata-")
        self._tmp = tempfile.TemporaryDirectory(
            prefix="flixcli-autopair-db-")
        self._env = mock.patch.dict(os.environ,
                                    {"APPDATA": self._appdata.name})
        self._env.start()
        self.store = Store(Path(self._tmp.name) / "db.sqlite")

    def _close_sandbox(self) -> None:
        self.store.close()
        self._env.stop()
        self._tmp.cleanup()
        self._appdata.cleanup()


class FakeClock:
    """可推进的假时钟：退避测试不真的 sleep。"""

    def __init__(self, start: float = 1000.0):
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class ProbePortTests(unittest.TestCase):
    """端口候选：常量 + 每个调用点都以内含 8892 的同一个链为准。"""

    def test_constant_has_8892_last(self):
        # 8891 我们自己的首选 → 18991 备用 → 8892 官方 Android（放最后，
        # 日常不为官方端口多付一次探测延迟）。
        self.assertEqual(PROBE_PORTS, (DEVICE_PORT, 18991, 8892))
        self.assertEqual(PROBE_PORTS[0], DEVICE_PORT)
        self.assertEqual(PROBE_PORTS.index(18991), 1)
        self.assertEqual(PROBE_PORTS[-1], 8892)

    def test_web_port_default_is_untouched(self):
        # 8892 同时是我们 web 页的约定端口：探测候选加了它，但默认值不许改。
        self.assertEqual(WEB_PORT_DEFAULT, 8892)

    def test_scan_lan_default_probes_8892(self):
        default = inspect.signature(
            discovery.scan_lan).parameters["ports"].default
        self.assertEqual(tuple(default), PROBE_PORTS)
        self.assertIn(8892, default)

    def test_daemon_probe_ports(self):
        self.assertEqual(probe_ports(), PROBE_PORTS)
        self.assertEqual(probe_ports(18991), PROBE_PORTS)
        # 非标准实例端口（隔离实例/测试）补在最后，且不重复。
        self.assertEqual(probe_ports(18992), (*PROBE_PORTS, 18992))
        self.assertEqual(probe_ports(8892), PROBE_PORTS)

    def test_routing_candidates(self):
        self.assertIn(8892, ALT_DEVICE_PORTS)
        self.assertEqual(_probe_ports(DEVICE_PORT), [8891, 18991, 8892])
        # 请求端口显式给 8892 时排最前，不重复。
        self.assertEqual(_probe_ports(8892), [8892, 8891, 18991])

    def test_cli_candidates(self):
        self.assertEqual(cli_mod._device_port_chain(DEVICE_PORT),
                         [8891, 18991, 8892])
        self.assertEqual(cli_mod._device_port_chain(18991),
                         [18991, 8891, 8892])
        self.assertEqual(cli_mod._device_port_chain(18992),
                         [18992, 8891, 18991, 8892])
        # 既有契约不变：兄弟端口只在 8891/18991 之间回答。
        self.assertEqual(cli_mod._sibling_device_port(DEVICE_PORT), 18991)
        self.assertEqual(cli_mod._sibling_device_port(18991), DEVICE_PORT)
        self.assertIsNone(cli_mod._sibling_device_port(8892))

    def test_call_sites_use_the_shared_chain(self):
        # 防止下次又只改一处：daemon 扫描与 CLI shell 都必须走共同候选链。
        self.assertIn("probe_ports(device_port)",
                      inspect.getsource(daemon_runtime.run_daemon))
        self.assertIn("_device_port_chain(",
                      inspect.getsource(cli_mod.cmd_shell))


class BackoffTests(unittest.TestCase):
    """指数退避 1s/2s/4s/… 上限 300s + 在途去重 + 成功复位。"""

    def setUp(self):
        self.clock = FakeClock()
        self.backoff = AutoPairBackoff(clock=self.clock)

    def test_delay_doubles_capped_at_five_minutes(self):
        delays = [self.backoff.fail("fp") for _ in range(11)]
        self.assertEqual(delays,
                         [1, 2, 4, 8, 16, 32, 64, 128, 256, 300, 300])
        self.assertEqual(delays[-1], AutoPairBackoff.MAX_DELAY_S)
        self.assertEqual(self.backoff.attempts("fp"), 11)

    def test_should_attempt_respects_the_window(self):
        self.backoff.fail("fp")            # 下一次允许在 now + 1s
        self.assertFalse(self.backoff.should_attempt("fp"))
        self.clock.advance(0.5)
        self.assertFalse(self.backoff.should_attempt("fp"))
        self.clock.advance(0.5)
        self.assertTrue(self.backoff.should_attempt("fp"))
        # 别的指纹不受影响。
        self.assertTrue(self.backoff.should_attempt("other"))

    def test_inflight_dedupes_same_fingerprint(self):
        self.backoff.begin("fp")
        self.assertFalse(self.backoff.should_attempt("fp"))
        self.assertTrue(self.backoff.should_attempt("other"))
        self.backoff.release("fp")
        self.assertTrue(self.backoff.should_attempt("fp"))

    def test_success_resets_backoff(self):
        self.backoff.fail("fp")
        self.backoff.fail("fp")
        self.assertEqual(self.backoff.attempts("fp"), 2)
        self.backoff.succeed("fp")
        self.assertEqual(self.backoff.attempts("fp"), 0)
        self.assertTrue(self.backoff.should_attempt("fp"))


class AutoPairFlowTests(_SandboxMixin, unittest.IsolatedAsyncioTestCase):
    """发起侧状态机：发现未配对 → ask → 反证 → 写库；已配对永不重发。"""

    async def asyncSetUp(self):
        self._open_sandbox()
        self.ident = {"fingerprint": "me-fp", "alias": "me"}
        self.dev = {"fingerprint": PEER_FP, "alias": "PHONE", "ip": PEER_IP,
                    "port": 8892, "deviceModel": "Android",
                    "deviceType": "mobile", "os": "android"}

    async def asyncTearDown(self):
        self._close_sandbox()

    async def _run(self, outcome_pair=None, outcome_ping=None):
        """跑一次 auto_pair_once，返回 (outcome, pair_calls)；注入假网络。"""
        calls: list[tuple] = []

        async def fake_pair(ip, my_fp, peer_fp, code, port=DEVICE_PORT,
                            auto=False, **_kw):
            calls.append((ip, my_fp, peer_fp, code, port, auto))
            if isinstance(outcome_pair, Exception):
                raise outcome_pair
            return outcome_pair if outcome_pair is not None else (0, "{0: success}")

        async def fake_ping(ip, ident, port=DEVICE_PORT,
                            device_port=DEVICE_PORT, timeout=3.0, **_kw):
            if isinstance(outcome_ping, Exception):
                raise outcome_ping
            return (outcome_ping if outcome_ping is not None
                    else {"fingerprint": PEER_FP})

        outcome = await auto_pair_once(self.store, self.ident, self.dev,
                                       device_port=18999,
                                       pair=fake_pair, ping=fake_ping)
        return outcome, calls

    async def test_discovered_unpaired_device_is_auto_paired(self):
        outcome, calls = await self._run()
        self.assertEqual(outcome, "paired")
        self.assertTrue(self.store.is_paired(PEER_FP))
        self.assertEqual(len(calls), 1)
        ip, my_fp, peer_fp, code, port, auto = calls[0]
        self.assertEqual((ip, my_fp, peer_fp, port, auto),
                         (PEER_IP, "me-fp", PEER_FP, 8892, True))
        # 官方不校验 verifyCode，我们也不要求；给空串是明确决定。
        self.assertEqual(code, "")

    async def test_paired_device_is_never_asked_again(self):
        self.store.add_pair(PEER_FP, self.store.own_pair_key())
        outcome, calls = await self._run()
        self.assertEqual(outcome, "skip")
        self.assertEqual(calls, [], "已配对设备不得再发 askPairDevice")
        # 再跑一次也一样：状态机读取的是库，不是内存缓存。
        outcome2, calls2 = await self._run()
        self.assertEqual(outcome2, "skip")
        self.assertEqual(calls2, [])

    async def test_success_then_discovery_does_not_resend(self):
        clock = FakeClock()
        backoff = AutoPairBackoff(clock=clock)
        # 第一次：发现 → 发起 → 成功。
        self.assertTrue(backoff.should_attempt(PEER_FP))
        backoff.begin(PEER_FP)
        outcome, calls = await self._run()
        self.assertEqual(outcome, "paired")
        backoff.succeed(PEER_FP)
        # 第二次：同一设备再次被 announce/scan 命中，已配对 → 不再发起。
        if backoff.should_attempt(PEER_FP):
            backoff.begin(PEER_FP)
        outcome2, calls2 = await self._run()
        backoff.succeed(PEER_FP)
        self.assertEqual(outcome2, "skip")
        self.assertEqual(len(calls) + len(calls2), 1,
                         "配对成功后不得重发 askPairDevice")

    async def test_lan_switch_off_disables_initiation(self):
        self.store.set_auto_pair_lan(False)
        outcome, calls = await self._run()
        self.assertEqual(outcome, "disabled")
        self.assertEqual(calls, [])
        self.assertFalse(self.store.is_paired(PEER_FP))

    async def test_per_device_auto_connect_off_disables_initiation(self):
        self.store.set_auto_connect(False, PEER_FP)
        outcome, calls = await self._run()
        self.assertEqual(outcome, "disabled")
        self.assertEqual(calls, [])

    async def test_refused_peer_is_reported_not_raised(self):
        outcome, calls = await self._run(outcome_pair=(301, "pair Device Null"))
        self.assertEqual(outcome, "refused")
        self.assertEqual(len(calls), 1)
        self.assertFalse(self.store.is_paired(PEER_FP))

    async def test_unreachable_peer_is_reported_not_raised(self):
        outcome, calls = await self._run(
            outcome_pair=PeerError("timeout", "http://x/intent"))
        self.assertEqual(outcome, "unreachable")
        self.assertEqual(len(calls), 1)
        self.assertFalse(self.store.is_paired(PEER_FP))

    async def test_forged_fingerprint_is_not_paired(self):
        """对端回了成功，但 ping_v2 反证出别的指纹 → 绝不写库。"""
        outcome, calls = await self._run(
            outcome_ping={"fingerprint": "someone-else"})
        self.assertEqual(outcome, "mismatch")
        self.assertEqual(len(calls), 1)
        self.assertFalse(self.store.is_paired(PEER_FP))

    async def test_unverifiable_peer_is_not_paired(self):
        outcome, calls = await self._run(
            outcome_ping=PeerError("unreachable", "no answer"))
        self.assertEqual(outcome, "unverifiable")
        self.assertFalse(self.store.is_paired(PEER_FP))

    async def test_failure_backoff_grows_across_discoveries(self):
        """连续失败：每次发现只在退避窗口外才允许再发，延迟逐次翻倍。"""
        clock = FakeClock()
        backoff = AutoPairBackoff(clock=clock)
        sent = 0
        delays: list[float] = []

        async def attempt_once() -> None:
            nonlocal sent
            if not backoff.should_attempt(PEER_FP):
                return
            backoff.begin(PEER_FP)
            outcome, calls = await self._run(
                outcome_pair=(301, "not now"))
            sent += len(calls)
            if outcome == "paired":
                backoff.succeed(PEER_FP)
            else:
                delays.append(backoff.fail(PEER_FP))

        for _ in range(4):          # 同一秒内连续四次「发现」
            await attempt_once()
        self.assertEqual(sent, 1, "退避窗口内不得重发")
        self.assertEqual(delays, [1])
        for expected in (2, 4, 8):
            clock.advance(delays[-1])
            await attempt_once()
            self.assertEqual(delays[-1], expected)
        self.assertEqual(sent, 4, "每次退避窗口到期只发一次")
        self.assertFalse(self.store.is_paired(PEER_FP))


class _FakeDiscovery:
    """替代真实 Discovery：记录是否开监听、发了什么、有没有被关掉。

    现场事故（docs/interop-v2.9-baseline.md §6.1）里，`--no-announce` 只跳过了
    「发 announce」，`Discovery.start()` 照样打开 UDP 8891 —— 真实局域网的
    announce 于是进了 on_device，自动配对 + 剪贴板外发跟着发生。所以这里钉的就是
    「监听有没有被打开」以及「回调被调用时会不会改变状态」。
    """

    instances: list["_FakeDiscovery"] = []

    def __init__(self, on_device, multicast_if=None):
        self.on_device = on_device
        self.multicast_if = multicast_if
        self.iface = None
        self.started = False
        self.closed = False
        self.announces: list[tuple] = []
        _FakeDiscovery.instances.append(self)

    async def start(self) -> bool:
        self.started = True
        return True

    def announce(self, ident, times=1, port=None):
        self.announces.append(("multicast", times, port))

    def announce_unicast(self, ident, hosts):
        self.announces.append(("unicast", tuple(hosts)))

    async def close(self):
        self.closed = True


class NoAnnounceIsolationTests(_SandboxMixin, unittest.IsolatedAsyncioTestCase):
    """v2.9.0 P0-3：`--no-announce` = 不发 / 不收 / 不自动配对 / 不扫网段。

    入站服务不受影响（这里用假 serve_channel 表示它照常起来）。
    """

    async def asyncSetUp(self):
        self._open_sandbox()
        _FakeDiscovery.instances = []
        self.auto_pair_calls: list[str] = []
        self.channel_started = False
        self.scan_fn = "unset"

        async def fake_channel(store, ident, device_port, **kwargs):
            self.channel_started = True
            return object(), (lambda *a, **k: None)

        async def fake_api(store, ident, send_text, port, **kwargs):
            self.scan_fn = kwargs.get("scan_fn", "missing")
            return object(), (lambda *a, **k: None)

        async def fake_auto_pair_once(store, ident, dev, **kwargs):
            self.auto_pair_calls.append(dev.get("fingerprint", ""))
            return "paired"

        self._patches = [
            mock.patch.object(daemon_runtime, "Discovery", _FakeDiscovery),
            mock.patch.object(daemon_runtime, "serve_channel", fake_channel),
            mock.patch.object(daemon_runtime, "serve_desktop_api", fake_api),
            mock.patch.object(daemon_runtime, "auto_pair_once",
                              fake_auto_pair_once),
        ]
        for patch_ in self._patches:
            patch_.start()
        self.ident = {"fingerprint": "me-fp", "alias": "me"}

    async def asyncTearDown(self):
        for patch_ in self._patches:
            patch_.stop()
        self._close_sandbox()

    async def _run_daemon(self, **kwargs):
        self.stderr = io.StringIO()
        with contextlib.redirect_stderr(self.stderr):
            task = asyncio.ensure_future(
                daemon_runtime.run_daemon(self.store, self.ident, 28991, 28998,
                                          **kwargs))
            # announce 模式下 run_daemon 会 sleep 0.5s 再发第二轮公告，所以这里
            # 要等过那一段才能看到全部启动日志。
            await asyncio.sleep(0.9)
        return task

    def _presence_probe_enabled(self) -> bool:
        """stderr 里有没有那行「presence probe every 60s」（可观测事实）。"""
        return "presence probe every 60s" in self.stderr.getvalue()

    async def _stop(self, task):
        task.cancel()
        # run_daemon 会吞掉 CancelledError 再走清理（它自己 cancel 子任务），
        # 所以这里既接受「被取消」也接受「正常收尾」。
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)

    def _dev(self) -> dict:
        return {"fingerprint": "4c4ca286-1111-4222-8333-444455556666",
                "alias": "THEWANG", "ip": "192.168.237.7", "port": 8891,
                "deviceModel": "Windows", "os": "windows"}

    async def test_default_mode_still_does_everything_it_did(self):
        task = await self._run_daemon(announce=True, clip_sync=False)
        try:
            disc = _FakeDiscovery.instances[-1]
            self.assertTrue(disc.started, "默认模式必须开监听（旧行为不变）")
            self.assertTrue(disc.announces, "默认模式必须发 announce")
            self.assertIsNotNone(self.scan_fn, "默认模式要有主动扫网段入口")
            disc.on_device(self._dev())
            await asyncio.sleep(0.1)
            self.assertTrue(self.channel_started)
            self.assertEqual(self.auto_pair_calls,
                             [self._dev()["fingerprint"]],
                             "默认模式下发现即配对（旧行为不变）")
            self.assertTrue(self._presence_probe_enabled(),
                            "默认模式保留 presence 探测")
        finally:
            await self._stop(task)

    async def test_no_announce_never_listens_or_sends(self):
        task = await self._run_daemon(announce=False, clip_sync=False)
        try:
            disc = _FakeDiscovery.instances[-1]
            self.assertFalse(disc.started,
                             "--no-announce 不得打开监听 socket（§6.1 的入口）")
            self.assertEqual(disc.announces, [], "--no-announce 不得发任何公告")
            self.assertIsNone(self.scan_fn,
                              "--no-announce 不得保留主动扫网段入口")
            # 即使有人把 announce 硬塞进回调（伪造 announcer / 未来新来源），
            # 也不许改变本地状态。
            disc.on_device(self._dev())
            await asyncio.sleep(0.1)
            self.assertEqual(self.auto_pair_calls, [],
                             "--no-announce 不得自动配对")
            self.assertFalse(self.store.is_paired(self._dev()["fingerprint"]))
            self.assertEqual(self.store.devices(), [],
                             "--no-announce 不得把收到的 announce 写进设备表")
            self.assertFalse(self._presence_probe_enabled(),
                             "--no-announce 不得对已知设备发 ping_v2"
                             "（那是对端设备表的一次写操作）")
        finally:
            await self._stop(task)

    async def test_listen_announce_receives_but_never_initiates(self):
        task = await self._run_daemon(announce=False, clip_sync=False,
                                      listen_announce=True)
        try:
            disc = _FakeDiscovery.instances[-1]
            self.assertTrue(disc.started, "--listen-announce 要能收")
            self.assertEqual(disc.announces, [], "--listen-announce 仍然不发")
            self.assertIsNone(self.scan_fn, "--listen-announce 不扫网段")
            disc.on_device(self._dev())
            await asyncio.sleep(0.1)
            self.assertEqual(self.auto_pair_calls, [],
                             "--listen-announce 只记设备，不自动配对")
            self.assertFalse(self.store.is_paired(self._dev()["fingerprint"]))
            self.assertIn(self._dev()["fingerprint"],
                          [row["fingerprint"] for row in self.store.devices()],
                          "--listen-announce 应把收到的设备记下来")
        finally:
            await self._stop(task)


if __name__ == "__main__":
    unittest.main()
