"""无控制台启动（pythonw / PyInstaller --noconsole）不得再崩。

现场（2026-11-30，用户机上）::

    File "flixcli\\gui.py", line 4711, in main
    AttributeError: 'NoneType' object has no attribute 'flush'

原因是 pythonw 与 --noconsole 都把 ``sys.stdout`` / ``sys.stderr`` 设成 None，
而退出路径只 ``contextlib.suppress(OSError)``，于是最后一行 flush 抛
AttributeError，进程"退出时崩溃"。

这组测试钉住三件事：
  1. ``ensure_std_streams`` 把 None 补成可写 sink，且**幂等**；
  2. 已有真实流（StringIO 等）**不被替换**（测试/重定向依赖这一点）；
  3. ``flush_quietly`` / ``safe_stream`` 对 None 与任意异常都安全 ——
     退出路径绝不能再抛。
"""
from __future__ import annotations

import io
import subprocess
import sys
import unittest
from pathlib import Path

from flixcli.console import (NullStream, ensure_std_streams, flush_quietly,
                             safe_stream)

ROOT = Path(__file__).resolve().parent.parent


class EnsureStdStreamsTests(unittest.TestCase):
    def setUp(self):
        self._saved = (sys.stdout, sys.stderr)

    def tearDown(self):
        sys.stdout, sys.stderr = self._saved

    def test_none_streams_get_a_sink(self):
        sys.stdout = None
        sys.stderr = None
        out_missing, err_missing = ensure_std_streams()
        self.assertTrue(out_missing)
        self.assertTrue(err_missing)
        self.assertIsInstance(sys.stdout, NullStream)
        # 关键断言：旧代码崩在这一行
        sys.stdout.flush()
        sys.stderr.flush()
        print("writing to the sink must not raise")

    def test_is_idempotent(self):
        sys.stdout = None
        ensure_std_streams()
        first = sys.stdout
        out_missing, _ = ensure_std_streams()
        self.assertFalse(out_missing, "第二次不应再判定为缺失")
        self.assertIs(sys.stdout, first, "第二次不应替换已有对象")

    def test_real_streams_are_left_alone(self):
        buf = io.StringIO()
        sys.stdout = buf
        sys.stderr = io.StringIO()
        out_missing, err_missing = ensure_std_streams()
        self.assertFalse(out_missing)
        self.assertFalse(err_missing)
        self.assertIs(sys.stdout, buf, "真实流不许被 sink 顶掉")
        print("still goes to my buffer")
        self.assertIn("still goes to my buffer", buf.getvalue())


class NullStreamProtocolTests(unittest.TestCase):
    def test_write_counts_and_flush_is_noop(self):
        sink = NullStream()
        self.assertEqual(sink.write("abc"), 3)
        self.assertIsNone(sink.flush())
        self.assertFalse(sink.isatty())
        self.assertFalse(sink.closed)

    def test_fileno_raises_oserror(self):
        # 没有真实 fd：logging/subprocess 应当走自己的兜底，而不是拿到假 fd。
        with self.assertRaises(OSError):
            NullStream().fileno()

    def test_writelines_swallows_any_iterable(self):
        NullStream().writelines(["a", "b", "c"])


class FlushQuietlyTests(unittest.TestCase):
    def test_none_is_ignored(self):
        flush_quietly(None, None)   # 不抛即通过

    def test_exploding_stream_is_swallowed(self):
        class Boom:
            def flush(self):
                raise ValueError("teardown must not raise")

        flush_quietly(Boom(), None, Boom())

    def test_safe_stream_returns_usable_sink_for_none(self):
        stream = safe_stream(None)
        self.assertIsInstance(stream, NullStream)
        stream.write("x")
        stream.flush()


class EntryPointGuardTests(unittest.TestCase):
    """源码级断言：入口必须真的装了 sink（防止有人在重构时删掉）。"""

    def test_gui_main_installs_the_sink(self):
        text = (ROOT / "src" / "flixcli" / "gui.py").read_text(encoding="utf-8")
        self.assertIn("ensure_std_streams()", text,
                      "gui.main 必须在最前面补 stdout sink")
        self.assertIn("flush_quietly(sys.stdout, sys.stderr)", text,
                      "退出路径必须用 flush_quietly 而不是裸 flush")
        # 旧写法（只 suppress OSError 后裸 flush）不许回来
        self.assertNotIn("with contextlib.suppress(OSError):\n"
                         "        sys.stdout.flush()", text)

    def test_launcher_installs_the_sink(self):
        text = (ROOT / "scripts" / "launch_relaydesk.py").read_text(
            encoding="utf-8")
        self.assertIn("_install_console_sink()", text)
        self.assertIn("ensure_std_streams", text)


class NoConsoleSubprocessTests(unittest.TestCase):
    """真跑一个子进程：把 stdout/stderr 置 None，确认不会崩。"""

    def test_gui_exit_path_flush_in_a_console_less_process(self):
        # 标记文件落在 /.tmp（.gitignore 里的运行时目录）。干净检出里它不存在，
        # 子进程里的 open() 会 FileNotFoundError；而 stderr 已被置 None，崩得
        # 只剩一个 returncode=1 和空 stderr —— 断言信息全丢。先建目录再跑。
        marker = ROOT / ".tmp" / "noconsole-subproc.txt"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.unlink(missing_ok=True)
        code = (
            "import sys; sys.stdout=None; sys.stderr=None\n"
            "sys.path.insert(0, r'%s')\n"
            "from flixcli.console import ensure_std_streams, flush_quietly\n"
            "ensure_std_streams()\n"
            "flush_quietly(sys.stdout, sys.stderr)\n"
            "open(r'%s','w').write('ok')\n"
        ) % (str(ROOT / "src"), str(marker))
        proc = subprocess.run([sys.executable, "-c", code],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0,
                         f"stdout={proc.stdout!r} stderr={proc.stderr!r}")
        self.assertTrue(marker.exists())
        self.assertEqual(marker.read_text(encoding="utf-8"), "ok")


if __name__ == "__main__":
    unittest.main()
