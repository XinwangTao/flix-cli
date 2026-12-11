"""`flixcli.procutil`：采集子进程输出时**不许卡住调用线程**。

回归背景（2026-12-10 本机实测）：在 Windows 上用
``subprocess.run(cmd, capture_output=True, timeout=5)`` 采集 ``ipconfig``，
``ipconfig`` 停住不退出时调用方本该 5 秒失败，实际却**永久阻塞**——
CPython 超时后 kill 了子进程，紧接着**不带超时**地把管道读干净，
而管道还被别的进程占着。后果是 GUI 启动链
（``_refresh_model_status -> lan_urls_named -> _ipconfig_text``）整条挂死，
pytest 的 ``test_gui_adaptive`` 卡了 25 分钟、没有任何输出。

这组用例把「有界」这件事本身锁住：超时必须按时返回，大输出不许死锁。
"""
from __future__ import annotations

import sys
import time
import unittest
from unittest import mock

from flixcli import model_gateway, procutil


class CaptureTests(unittest.TestCase):
    def test_captures_normal_output(self):
        # 超时给足：某些机器上「父进程的第一次 CreateProcess」可能被安全软件
        # 拖到分钟级，那不属于本模块要解决的范围（Popen 本身不受 timeout 约束）。
        out = procutil.capture_bytes(
            [sys.executable, "-c", "print('hello')"], timeout=300.0)
        self.assertIsNotNone(out)
        self.assertIn(b"hello", out or b"")

    def test_large_output_does_not_deadlock(self):
        """输出大于管道缓冲区时，走管道 + 不读会死锁；落临时文件不会。"""
        out = procutil.capture_bytes(
            [sys.executable, "-c",
             "import sys; sys.stdout.write('x' * 300000)"], timeout=300.0)
        self.assertIsNotNone(out)
        self.assertEqual(len(out or b""), 300000)

    def test_hanging_child_returns_none_within_budget(self):
        """子进程睡 600 秒、超时 1 秒：必须**远早于子进程**返回 None。

        断言不写死秒数：这台机器上「新建进程」本身可能就要一两分钟，那是环境问题，
        不是本模块的返回值问题。这里要证的是「不会等子进程自己退出」。
        """
        began = time.monotonic()
        out = procutil.capture_bytes(
            [sys.executable, "-c", "import time; time.sleep(600)"], timeout=1.0)
        elapsed = time.monotonic() - began
        self.assertIsNone(out)
        self.assertLess(elapsed, 300.0,
                        f"超时后仍然等了 {elapsed:.1f}s —— 管道清理又挂住了")

    def test_missing_binary_returns_none(self):
        self.assertIsNone(
            procutil.capture_bytes(["definitely-not-a-real-binary-xyz"],
                                   timeout=5.0))

    def test_text_helpers_never_raise(self):
        self.assertEqual(
            procutil.capture_text(["definitely-not-a-real-binary-xyz"]), "")
        self.assertEqual(
            procutil.capture_text_with_encodings(
                ["definitely-not-a-real-binary-xyz"], ("mbcs", "utf-8")), "")

    def test_encoding_fallback_decodes_oem_bytes(self):
        # 编码名不存在时不许炸，退回 utf-8
        out = procutil.capture_text_with_encodings(
            [sys.executable, "-c", "print('iface')"],
            ("no-such-codec-xyz", "utf-8"), timeout=300.0)
        self.assertIn("iface", out)


class IpconfigFailureTests(unittest.TestCase):
    """`_ipconfig_text` 采集失败时必须立刻返回空串，并进入冷却期。"""

    def _patch_platform(self):
        return mock.patch.object(model_gateway.sys, "platform", "win32")

    def test_failure_returns_empty_and_is_not_retried(self):
        calls: list[int] = []

        def fake_capture(command, *, timeout=5.0):  # 模拟「采不到」
            calls.append(1)
            return None

        with self._patch_platform(), \
                mock.patch.object(model_gateway.procutil, "capture_bytes",
                                  fake_capture), \
                mock.patch.object(model_gateway, "_IPCONFIG_CACHE",
                                  {"at": 0.0, "text": ""}), \
                mock.patch.object(model_gateway, "_IPCONFIG_FAILED_AT", 0.0):
            self.assertEqual(model_gateway._ipconfig_text(), "")
            # 冷却期内第二次调用不该再跑子进程（设置页会反复问）
            self.assertEqual(model_gateway._ipconfig_text(), "")
        self.assertEqual(len(calls), 1, "失败没有进冷却期，每次都会再卡一次")

    def test_success_caches_text(self):
        calls: list[int] = []

        def fake_capture(command, *, timeout=5.0):
            calls.append(1)
            return "IPv4 地址 . . . . . . . . . . . . : 192.168.1.9\n".encode("utf-8")

        with self._patch_platform(), \
                mock.patch.object(model_gateway.procutil, "capture_bytes",
                                  fake_capture), \
                mock.patch.object(model_gateway, "_IPCONFIG_CACHE",
                                  {"at": 0.0, "text": ""}), \
                mock.patch.object(model_gateway, "_IPCONFIG_FAILED_AT", 0.0):
            first = model_gateway._ipconfig_text()
            second = model_gateway._ipconfig_text()
        self.assertIn("192.168.1.9", first)
        self.assertEqual(first, second)
        self.assertEqual(len(calls), 1)

    def test_non_windows_is_a_noop(self):
        with mock.patch.object(model_gateway.sys, "platform", "linux"):
            self.assertEqual(model_gateway._ipconfig_text(), "")


if __name__ == "__main__":
    unittest.main()
