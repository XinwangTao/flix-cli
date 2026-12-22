"""bindcheck 的四态覆盖：全部 mock，绝不真的去跑 netstat。

本机 8891 归官方客户端或正在运行的 RelayDesk 实例所有，18991/18992/18993/
18998 是用户正在用的实例；所以占位端口只用 28xxx，并且
``procutil.capture_text`` 一律 mock——真跑 netstat 会让用例依赖机器状态，
也可能在 CI 上把测试卡住（正是 procutil 要解决的病）。
"""
from __future__ import annotations

import errno
import os
import socket
import sys
import unittest
from unittest import mock

from flixcli import bindcheck

_HEADER = (
    "\r\nActive Connections\r\n\r\n"
    "  Proto  Local Address          Foreign Address        State           PID\r\n"
)


def netstat_lines(*rows: str) -> str:
    return _HEADER + "".join(r + "\r\n" for r in rows)


def netstat_tcp(port: int, pid: int, *, state: str = "LISTENING") -> str:
    return netstat_lines(
        f"  TCP    0.0.0.0:{port}          0.0.0.0:0              "
        f"{state}       {pid}")


def netstat_tcp_at(local: str, port: int, pid: int, *,
                   state: str = "LISTENING") -> str:
    """任意本地地址上的 TCP 行（``local`` 形如 ``127.0.0.1`` 或 ``[::1]``）。"""
    return netstat_lines(
        f"  TCP    {local}:{port}          0.0.0.0:0              "
        f"{state}       {pid}")


class BindCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self._held: list[socket.socket] = []

    def tearDown(self) -> None:
        mock.patch.stopall()
        for sock in self._held:
            sock.close()

    # -- helpers ---------------------------------------------------------
    def _hold_tcp_port(self) -> int:
        """真的占住一个 28xxx 的 TCP 端口（不碰 8891 与用户实例端口）。"""
        for port in range(28100, 28400):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.bind(("0.0.0.0", port))
                sock.listen(1)
            except OSError:
                sock.close()
                continue
            self._held.append(sock)
            return port
        self.skipTest("no free 28100-28399 port")

    def _hold_loopback_port(self) -> int:
        """只在 ``127.0.0.1`` 上真监听一个 28xxx 端口。

        Windows 上这种「具体地址独占监听」并不会让 ``0.0.0.0:port`` 的 bind
        失败（实测通过），所以它是 wildcard 假绿的现场。
        """
        for port in range(28100, 28400):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.bind(("127.0.0.1", port))
                sock.listen(1)
            except OSError:
                sock.close()
                continue
            self._held.append(sock)
            return port
        self.skipTest("no free loopback 28100-28399 port")

    def _bind_succeeds(self) -> mock.Mock:
        """bind 探测「成功」：Windows 上它**不等于**没人监听。"""
        probe = mock.patch.object(bindcheck, "_bind_probe")
        probe.start()
        self.addCleanup(mock.patch.stopall)
        return probe

    def _as_windows(self) -> None:
        """在任何平台上按 Windows 语义走 netstat 分支（netstat 本身被 mock）。"""
        mock.patch.object(bindcheck, "_windows", return_value=True).start()
        self.addCleanup(mock.patch.stopall)

    def _patch_in_use(self, exc: OSError | None = None) -> mock.Mock:
        """让 bind 探测报「端口被占」（不依赖真实端口）。"""
        probe = mock.patch.object(
            bindcheck, "_bind_probe",
            side_effect=exc or OSError(errno.EADDRINUSE, "in use"))
        probe.start()
        self.addCleanup(mock.patch.stopall)
        return probe

    def _patch_capture(self, netstat: str = "", tasklist: str = "",
                       raises: BaseException | None = None) -> mock.Mock:
        def fake(command, **_kwargs):
            if raises is not None:
                raise raises
            return netstat if str(command[0]).lower() == "netstat" else tasklist

        patcher = mock.patch.object(bindcheck.procutil, "capture_text",
                                    side_effect=fake)
        captured = patcher.start()
        self.addCleanup(mock.patch.stopall)
        return captured

    # -- ok --------------------------------------------------------------
    def test_free_port_is_ok_when_netstat_shows_no_listener(self) -> None:
        self._bind_succeeds()
        self._as_windows()
        capture = self._patch_capture(netstat=netstat_lines())
        result = bindcheck.check_port(28222)
        self.assertEqual(result["state"], "ok")
        self.assertIsNone(result["owner_pid"])
        self.assertEqual(result["owner_name"], "")
        self.assertIs(result["degraded"], False)
        self.assertEqual(result["port"], 28222)
        # bind 成功不再单独构成「没人监听」：Windows 上必须让 netstat 确认一次。
        self.assertEqual([c.args[0] for c in capture.call_args_list],
                         [["netstat", "-ano"]])

    def test_real_free_port_binds_for_real(self) -> None:
        # 真 socket：确认 ok 不是靠 mock 造出来的。
        port = self._hold_tcp_port()
        self._held.pop().close()  # 释放后再探测，这个端口此刻确实空闲
        self._as_windows()
        self._patch_capture(netstat=netstat_lines())
        result = bindcheck.check_port(port)
        self.assertEqual(result["state"], "ok")
        self.assertIs(result["degraded"], False)

    # -- in_use_foreign --------------------------------------------------
    def test_real_holder_is_reported_foreign_with_owner(self) -> None:
        port = self._hold_tcp_port()  # 真占端口，真 bind 冲突
        capture = self._patch_capture(
            netstat=netstat_tcp(port, 4321),
            tasklist='"python.exe","4321","Console","1","10,000 K"\r\n')
        result = bindcheck.check_port(port)
        self.assertEqual(result["state"], "in_use_foreign")
        self.assertEqual(result["owner_pid"], 4321)
        self.assertEqual(result["owner_name"], "python.exe")
        self.assertIs(result["degraded"], True)
        commands = [c.args[0] for c in capture.call_args_list]
        self.assertEqual(commands[0], ["netstat", "-ano"])
        self.assertEqual(commands[1],
                         ["tasklist", "/FI", "PID eq 4321", "/FO", "CSV", "/NH"])

    def test_unparsable_netstat_still_says_foreign_but_owner_unknown(self) -> None:
        self._patch_in_use()
        # TIME_WAIT 的 pid 恒为 0、UDP 行没有 STATE 列：都不是「谁在监听」。
        self._patch_capture(netstat=netstat_lines(
            "  TCP    127.0.0.1:53148        127.0.0.1:8891         "
            "TIME_WAIT       0",
            "  UDP    0.0.0.0:8891           *:*                                 "
            "    15516"))
        result = bindcheck.check_port(8891)
        self.assertEqual(result["state"], "in_use_foreign")
        self.assertIsNone(result["owner_pid"])
        self.assertEqual(result["owner_name"], "")
        self.assertIs(result["degraded"], True)

    def test_other_port_listening_lines_are_ignored(self) -> None:
        self._patch_in_use()
        self._patch_capture(netstat=netstat_tcp(18891, 999))
        result = bindcheck.check_port(8891)
        self.assertEqual(result["state"], "in_use_foreign")
        self.assertIsNone(result["owner_pid"])  # :18891 不是 :8891

    def test_empty_pid_line_is_ignored(self) -> None:
        self._patch_in_use()
        self._patch_capture(netstat=netstat_tcp(8891, 0))
        result = bindcheck.check_port(8891)
        self.assertEqual(result["state"], "in_use_foreign")
        self.assertIsNone(result["owner_pid"])

    def test_tasklist_info_line_leaves_owner_name_empty(self) -> None:
        self._patch_in_use()
        self._patch_capture(
            netstat=netstat_tcp(8891, 4321),
            tasklist="INFO: No tasks are running which match the specified "
                     "criteria.\r\n")
        result = bindcheck.check_port(8891)
        self.assertEqual(result["state"], "in_use_foreign")
        self.assertEqual(result["owner_pid"], 4321)
        self.assertEqual(result["owner_name"], "")

    # -- in_use_self -----------------------------------------------------
    def test_own_pid_is_in_use_self_and_not_degraded(self) -> None:
        self._patch_in_use()
        pid = os.getpid()
        self._patch_capture(
            netstat=netstat_tcp(8891, pid),
            tasklist=f'"python.exe","{pid}","Console","1","10,000 K"\r\n')
        result = bindcheck.check_port(8891, self_pids={pid})
        self.assertEqual(result["state"], "in_use_self")
        self.assertEqual(result["owner_pid"], pid)
        self.assertEqual(result["owner_name"], "python.exe")
        # 我们自己占着 = 发现监听是我们自己的，谈不上降级。
        self.assertIs(result["degraded"], False)

    def test_own_pid_is_self_without_explicit_self_pids(self) -> None:
        """生产调用都不传 ``self_pids``：必须是 ``in_use_self``，不是 foreign。

        现场：``desktop_api._device_port_state()`` 与 ``cli.cmd_self()`` 都调
        ``check_port(port)``。如果 8891 是我们自己的 daemon 在监听（隔离实例、
        重启后旧进程还在），旧实现把占用者报成 ``in_use_foreign`` —— GUI 于是
        常驻一条假的「被别的进程占用 · 仅发送模式」，用户去关一个不存在的进程。
        """
        self._patch_in_use()
        pid = os.getpid()
        self._patch_capture(
            netstat=netstat_tcp(8891, pid),
            tasklist=f'"python.exe","{pid}","Console","1","10,000 K"\r\n')
        result = bindcheck.check_port(8891)
        self.assertEqual(result["state"], "in_use_self")
        self.assertEqual(result["owner_pid"], pid)
        self.assertIs(result["degraded"], False)

    def test_own_pid_wins_over_a_narrow_self_pids_set(self) -> None:
        """``self_pids`` 只列子进程时，当前进程也必须永远算「自己」。"""
        self._patch_in_use()
        pid = os.getpid()
        self._patch_capture(
            netstat=netstat_tcp(8891, pid),
            tasklist=f'"python.exe","{pid}","Console","1","10,000 K"\r\n')
        result = bindcheck.check_port(8891, self_pids={15516})
        self.assertEqual(result["state"], "in_use_self")
        self.assertIs(result["degraded"], False)

    def test_foreign_pid_outside_self_pids(self) -> None:
        self._patch_in_use()
        self._patch_capture(netstat=netstat_tcp(8891, 15516),
                            tasklist='"RelayDesk.exe","15516","Console","1","1 K"')
        result = bindcheck.check_port(8891, self_pids={os.getpid()})
        self.assertEqual(result["state"], "in_use_foreign")
        self.assertEqual(result["owner_name"], "RelayDesk.exe")

    # -- 具体地址监听：wildcard bind 成功不等于没人监听 -------------------
    def test_loopback_listener_is_never_reported_ok(self) -> None:
        """真实 ``127.0.0.1:port`` 监听 + Windows：wildcard bind 仍会成功。

        这是假绿的现场：旧实现只看「0.0.0.0 能不能 bind」，于是报
        ``ok`` / ``degraded=False``，而真实设备通道的入站已经归了别人。
        """
        port = self._hold_loopback_port()
        self._as_windows()
        self._patch_capture(
            netstat=netstat_tcp_at("127.0.0.1", port, 4321),
            tasklist='"python.exe","4321","Console","1","10,000 K"\r\n')
        result = bindcheck.check_port(port)
        self.assertEqual(result["state"], "in_use_foreign")
        self.assertIs(result["degraded"], True)
        if sys.platform.startswith("win"):
            # 具体地址监听的归属由 netstat 回答（POSIX 上 bind 本身就冲突，
            # 没有 netstat -ano 这条路，pid 只能是未知）。
            self.assertEqual(result["owner_pid"], 4321)
            self.assertEqual(result["owner_name"], "python.exe")

    def test_wildcard_bind_success_with_foreign_loopback_owner(self) -> None:
        self._bind_succeeds()
        self._as_windows()
        self._patch_capture(
            netstat=netstat_tcp_at("127.0.0.1", 28223, 4321),
            tasklist='"flix.exe","4321","Console","1","1 K"\r\n')
        result = bindcheck.check_port(28223)
        self.assertEqual(result["state"], "in_use_foreign")
        self.assertEqual(result["owner_pid"], 4321)
        self.assertEqual(result["owner_name"], "flix.exe")
        self.assertIs(result["degraded"], True)

    def test_wildcard_bind_success_with_own_listener_is_self(self) -> None:
        """我们自己只在回环上监听时，也必须认成 ``in_use_self``，不降级。"""
        self._bind_succeeds()
        self._as_windows()
        pid = os.getpid()
        self._patch_capture(
            netstat=netstat_tcp_at("127.0.0.1", 28224, pid),
            tasklist=f'"python.exe","{pid}","Console","1","10,000 K"\r\n')
        result = bindcheck.check_port(28224)
        self.assertEqual(result["state"], "in_use_self")
        self.assertEqual(result["owner_pid"], pid)
        self.assertEqual(result["owner_name"], "python.exe")
        self.assertIs(result["degraded"], False)

    def test_self_and_foreign_on_the_same_port_reports_foreign(self) -> None:
        """我们和外人同时占着这个端口（Windows wildcard 共存）：必须报降级。"""
        self._bind_succeeds()
        self._as_windows()
        pid = os.getpid()
        self._patch_capture(
            netstat=netstat_lines(
                f"  TCP    0.0.0.0:28225          0.0.0.0:0              "
                f"LISTENING       {pid}",
                f"  TCP    127.0.0.1:28225        0.0.0.0:0              "
                f"LISTENING       4321"),
            tasklist='"flix.exe","4321","Console","1","1 K"\r\n')
        result = bindcheck.check_port(28225)
        self.assertEqual(result["state"], "in_use_foreign")
        self.assertEqual(result["owner_pid"], 4321)
        self.assertEqual(result["owner_name"], "flix.exe")
        self.assertIs(result["degraded"], True)

    def test_ipv6_loopback_listener_is_detected(self) -> None:
        self._bind_succeeds()
        self._as_windows()
        self._patch_capture(
            netstat=netstat_tcp_at("[::1]", 28226, 4321),
            tasklist='"flix.exe","4321","Console","1","1 K"\r\n')
        result = bindcheck.check_port(28226)
        self.assertEqual(result["state"], "in_use_foreign")
        self.assertEqual(result["owner_pid"], 4321)

    def test_bind_success_with_only_other_ports_is_ok(self) -> None:
        # 别的端口在听，不能把我们这个端口报成被占（反向假红）。
        self._bind_succeeds()
        self._as_windows()
        self._patch_capture(netstat=netstat_tcp(28227, 999))
        result = bindcheck.check_port(28228)
        self.assertEqual(result["state"], "ok")
        self.assertIs(result["degraded"], False)

    def test_bind_success_with_unreadable_netstat_is_check_failed(self) -> None:
        """bind 成功但 netstat 采不到：不能宣称 ok（Windows 上 bind 不是证据）。"""
        self._bind_succeeds()
        self._as_windows()
        self._patch_capture(netstat="")
        result = bindcheck.check_port(28229)
        self.assertEqual(result["state"], "check_failed")
        self.assertIs(result["degraded"], True)

    def test_netstat_exception_after_bind_success_is_check_failed(self) -> None:
        self._bind_succeeds()
        self._as_windows()
        self._patch_capture(raises=RuntimeError("boom"))
        result = bindcheck.check_port(28230)
        self.assertEqual(result["state"], "check_failed")
        self.assertIs(result["degraded"], True)

    def test_non_windows_bind_success_returns_ok_without_netstat(self) -> None:
        """POSIX 上 wildcard bind 与具体地址监听是硬冲突：不必再跑命令。"""
        self._bind_succeeds()
        capture = self._patch_capture()
        mock.patch.object(bindcheck, "_windows", return_value=False).start()
        self.addCleanup(mock.patch.stopall)
        result = bindcheck.check_port(28231)
        self.assertEqual(result["state"], "ok")
        self.assertIs(result["degraded"], False)
        capture.assert_not_called()

    # -- check_failed ----------------------------------------------------
    def test_procutil_exception_becomes_check_failed(self) -> None:
        self._patch_in_use()
        self._patch_capture(raises=RuntimeError("boom"))
        result = bindcheck.check_port(8891)
        self.assertEqual(result["state"], "check_failed")
        self.assertIs(result["degraded"], True)

    def test_empty_procutil_output_does_not_crash(self) -> None:
        # capture_text 子进程失败时返回空串：必须当成「不知道」，不是崩。
        self._patch_in_use()
        self._patch_capture(netstat="", tasklist="")
        result = bindcheck.check_port(8891)
        self.assertEqual(result["state"], "in_use_foreign")
        self.assertIsNone(result["owner_pid"])
        self.assertIs(result["degraded"], True)

    def test_bind_failure_other_than_in_use_is_check_failed(self) -> None:
        self._patch_in_use(OSError(errno.EACCES, "permission denied"))
        capture = self._patch_capture()
        result = bindcheck.check_port(8891)
        self.assertEqual(result["state"], "check_failed")
        self.assertIs(result["degraded"], True)
        capture.assert_not_called()

    @unittest.skipUnless(sys.platform.startswith("win"), "Windows winerror only")
    def test_winerror_10048_shape_is_recognised(self) -> None:
        # 真实 Windows 上 errno 与 winerror 都可能是 10048，这里只造 winerror。
        self._patch_in_use(OSError(0, "in use", None, 10048))
        self._patch_capture(netstat=netstat_tcp(8891, 4321),
                            tasklist='"flix.exe","4321","Console","1","1 K"')
        result = bindcheck.check_port(8891)
        self.assertEqual(result["state"], "in_use_foreign")
        self.assertEqual(result["owner_name"], "flix.exe")

    # -- 非 Windows ------------------------------------------------------
    def test_non_windows_skips_netstat(self) -> None:
        self._patch_in_use()
        capture = self._patch_capture(netstat=netstat_tcp(8891, 4321))
        mock.patch.object(bindcheck, "_windows", return_value=False).start()
        self.addCleanup(mock.patch.stopall)
        result = bindcheck.check_port(8891)
        self.assertEqual(result["state"], "in_use_foreign")
        self.assertIsNone(result["owner_pid"])
        self.assertIs(result["degraded"], True)
        capture.assert_not_called()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
