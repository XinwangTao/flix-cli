"""RelayDesk desktop client — dark, frameless, three-column.

Presentation layer targets a modern Windows 11 look: frameless window with a
custom title bar, native rounded corners, device avatars, layered surfaces.
All state comes from flixd's loopback API; functional behavior is unchanged.
"""
from __future__ import annotations

import contextlib
import ctypes
import json
import os
import queue
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
try:
    from ctypes import wintypes
except (ImportError, ValueError):  # macOS/Linux: ctypes.wintypes is Windows-only
    wintypes = None
from datetime import datetime
from pathlib import Path
from string import Template

from PySide6.QtCore import (
    QEasingCurve, QEvent, QPoint, QPointF, QPropertyAnimation, QRect, QRectF, QSize,
    QThread, QTimer, Qt, QUrl, Signal,
)
from PySide6.QtGui import (
    QAction, QColor, QDesktopServices, QFont, QFontMetrics, QImage,
    QLinearGradient, QPainter, QPalette, QPen, QPixmap,
)
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QFileDialog, QFrame, QGraphicsBlurEffect,
    QGraphicsDropShadowEffect, QGraphicsOpacityEffect, QGraphicsPixmapItem,
    QGraphicsScene, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMainWindow, QMenu, QMessageBox, QPushButton, QScrollArea, QSizePolicy,
    QStackedWidget,
    QStatusBar, QSystemTrayIcon, QTextEdit, QVBoxLayout, QWidget,
)

from . import is_port_text
from .console import ensure_std_streams, flush_quietly
from .icons import icon, logo_icon, logo_pixmap
from .presence import is_online
from . import __version__ as APP_VERSION
from . import build_id as _build_id
# Compare values, not the function object: importing `build_id`
# directly made every build check false, so the window never
# accepted its own daemon and sat on the offline page.
APP_BUILD = _build_id()


if sys.platform == "darwin":
    FONT_FAMILIES = ["SF Pro Text", "Helvetica Neue", "PingFang SC"]
    FONT_STACK = '"SF Pro Text", "Helvetica Neue", "PingFang SC"'
else:
    FONT_FAMILIES = ["Segoe UI Variable Text", "Microsoft YaHei UI",
                     "Microsoft YaHei", "Segoe UI"]
    FONT_STACK = ('"Segoe UI Variable Text", "Microsoft YaHei UI", '
                  '"Microsoft YaHei", "Segoe UI"')


class ApiError(RuntimeError):
    pass


def pick_notification(bubbles: list[dict], previous_ids, self_id: str, *,
                      active: bool, enabled: bool) -> dict | None:
    """Which bubble deserves a toast, or None when we stay quiet.

    `previous_ids is None` means this is the very first poll: seed only.
    """
    if previous_ids is None or not enabled or active:
        return None
    fresh = [b for b in bubbles
             if b.get("id") not in previous_ids and b.get("from") != self_id]
    if not fresh:
        return None
    return max(fresh, key=lambda b: b.get("time") or 0)


def notification_text(bubble: dict, devices: list[dict]) -> tuple[str, str]:
    sender = bubble.get("from") or ""
    alias = next((d.get("alias") for d in devices
                  if d.get("fingerprint") == sender), "")
    alias = alias or sender[:8] or "新消息"
    content = bubble.get("content")
    if isinstance(content, dict):
        body = "▤ " + str(content.get("name") or "文件")
    else:
        body = str(content or "")
    body = " ".join(body.split())[:120] or "（空消息）"
    title = f"{alias} · 群消息" if bubble.get("groupId") else alias
    return title, body


TOAST_W, TOAST_H, TOAST_MARGIN, TOAST_GAP = 340, 86, 18, 10


# ---------- 远程会话指标（v2.9）----------
# 机器码翻译成人话：运维不该背 last_error 的枚举值。
MEDIA_ERROR_TEXT = {
    "frame-timeout": "超过设定时间没有收到画面（无帧超时），已自动断开",
    "capability-revoked": "本机已撤销这项能力授权，会话被立即掐断",
    "peer-hangup": "对端挂断了会话",
    "request-failed": "请求没能送到对端（网络或端口不通）",
    "daemon-shutdown": "本机服务退出，会话已关闭",
    "denied": "请求被拒绝",
    "expired": "会话超过有效期",
    "media-failed": "媒体链路失败（网络或对端中断）",
    "media-closed": "媒体链路已关闭",
    "media-disconnected": "媒体链路断开",
}


def size_text(size) -> str:
    """字节数的人话写法（B/KB/MB/GB）。"""
    try:
        value = float(size or 0)
    except (TypeError, ValueError):
        value = 0.0
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.0f} B"


def media_error_text(last_error) -> str:
    """把 last_error 机器码翻成人话；未知码原样露出，方便排障。"""
    code = str(last_error or "").strip()
    if not code:
        return "无异常"
    return MEDIA_ERROR_TEXT.get(code, f"未知错误（{code}）")


def media_metrics_text(session: dict) -> str:
    """一行 live 指标：收发帧数与字节数。"""
    session = session or {}
    return (f"已发送 {int(session.get('frames_sent') or 0)} 帧 / "
            f"{size_text(session.get('bytes_sent'))}"
            f" · 已接收 {int(session.get('frames_received') or 0)} 帧 / "
            f"{size_text(session.get('bytes_received'))}")



def toast_position(area: tuple[int, int, int, int], index: int, *,
                   w: int = TOAST_W, h: int = TOAST_H,
                   margin: int = TOAST_MARGIN, gap: int = TOAST_GAP) -> tuple[int, int]:
    """Top-left corner of the index-th toast, stacked up from the corner.

    `area` is (x, y, width, height) of a screen's available geometry, so this
    stays testable without Qt.
    """
    ax, ay, aw, ah = area
    return (ax + aw - w - margin, ay + ah - h - margin - index * (h + gap))


class Toast(QWidget):
    """Bottom-right notification card drawn by the app itself.

    Windows quietly drops Shell_NotifyIcon balloons on plenty of machines (no
    AppUserModelID, notifications muted at the OS level), and on this box
    `QSystemTrayIcon.showMessage` produced nothing at all. Drawing the card
    ourselves makes the toast independent of shell settings.
    """

    closed = Signal()

    def __init__(self, title: str, body: str, *, dark: bool, on_click=None):
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint
                         | Qt.WindowStaysOnTopHint | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setFixedSize(TOAST_W, TOAST_H)
        self._on_click = on_click
        self._closing = False
        # Toast shares the design tokens with the main window so a theme flip
        # never leaves a mismatched card floating over the app.
        colors = PALETTES["dark" if dark else "light"]
        border = colors["border_hi"]
        fg = colors["text"]
        sub = colors["muted"]
        accent = colors["accent"]

        card = QFrame(self)
        card.setObjectName("toastCard")
        card.setGeometry(0, 0, TOAST_W, TOAST_H)
        card.setStyleSheet(
            f"#toastCard {{ background: {colors['menu_bg']};"
            f" border: 1px solid {border}; border-radius: {SCALE['r_lg']}; }}")
        inner = QVBoxLayout(card)
        inner.setContentsMargins(16, 12, 16, 12)
        inner.setSpacing(4)
        head = QLabel(title)
        head.setStyleSheet(f"color: {accent}; font-size: {SCALE['fs_md']};"
                           " font-weight: 600;")
        text = QLabel(body)
        text.setStyleSheet(f"color: {fg}; font-size: {SCALE['fs_base']};")
        text.setWordWrap(True)
        text.setMaximumHeight(40)
        hint = QLabel("点击打开 RelayDesk")
        hint.setStyleSheet(f"color: {sub}; font-size: {SCALE['fs_sm']};")
        inner.addWidget(head)
        inner.addWidget(text, 1)
        inner.addWidget(hint)

        self._slide = QPropertyAnimation(self, b"pos", self)
        self._slide.setDuration(160)
        self._slide.setEasingCurve(QEasingCurve.OutCubic)

    def fade_in(self):
        """Show with a slide-in.

        Deliberately not a `windowOpacity` animation: on Windows that collides
        with `WA_TranslucentBackground` (SetLayeredWindowAttributes vs Qt's
        per-pixel alpha path) and the window ends up on screen but unpainted.
        """
        target = self.pos()
        self.move(target.x() + 24, target.y())
        self.show()
        self._slide.stop()
        self._slide.setStartValue(self.pos())
        self._slide.setEndValue(target)
        self._slide.start()

    def start_lifetime(self, msecs: int = 5000):
        QTimer.singleShot(msecs, self.dismiss)

    def dismiss(self):
        if self._closing:
            return
        self._closing = True
        out = QPropertyAnimation(self, b"pos", self)
        out.setDuration(140)
        out.setStartValue(self.pos())
        out.setEndValue(self.pos() + QPoint(24, 0))
        out.finished.connect(self.close)
        self._slide = out
        out.start()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self._on_click is not None:
            self._on_click()
        self.dismiss()

    def closeEvent(self, event):
        super().closeEvent(event)
        self.closed.emit()


class LocalApi:
    """Loopback client. Port 8898 may legitimately be occupied by the OFFICIAL
    Flix client (its Desktop API answers there too), so callers must verify a
    port actually speaks flixcli (/api/overview) instead of trusting it."""

    CANDIDATE_PORTS = (8898, 18998, 19098, 19598, 18997, 18996)

    # 启动空白期的预算。逐端口 30 秒超时是卡住的根因：端口被「只 accept 不
    # 回复」的进程占着（防火墙丢包、假死守护、代理把 127.0.0.1 也接走）时，
    # 串行一轮要等 6×30 秒，用户看到的就是一直空着的窗口。并发之后整轮只
    # 等最慢的那一个。
    #
    # 两个窗口管两件事，别混：
    # - PROBE_TIMEOUT/PROBE_BUDGET 是**闸门**（/api/self 有没有人答话）；
    # - IDENTITY_TIMEOUT 是一次身份核对（/api/overview 的 version/build）
    #   的上限，比闸门长得多，因为真 daemon 首次 overview 要先跑端口探测。
    # 所以 `discover()` 的墙钟上界是 PROBE_BUDGET + IDENTITY_TIMEOUT
    # （`discover_ceiling()`），不是 PROBE_BUDGET —— 后者只在「没人答话」
    # 这条路上成立。
    PROBE_TIMEOUT = 1.5   # 单个候选端口：闸门问答的上限
    PROBE_BUDGET = 2.5    # 闸门阶段的墙钟上限

    # 身份核对的上限。`/api/overview` 是唯一带 version/build 的身份来源，但它
    # 首次被请求时要先跑一次「设备通道端口被谁占着」（desktop_api
    # `_PORT_DEADLINE_S = 6.0`，本机终端防护下的 netstat 常常要好几秒）。
    # 用 1.5 秒的探测窗口等它，就会把**活着的** daemon 判成离线 —— 升级后窗口
    # 一直空着就是这么来的。所以身份核对分两步：先用轻量 /api/self 当闸门
    # （静默端口在这一步就出局，官方 Flix 桌面端也答它，随后被 overview 的
    # 404/身份不符挡掉），再给 overview 一个大于那个 deadline 的上限。
    IDENTITY_TIMEOUT = 7.0

    # 上一轮连通过的是哪个端口。只存端口号、不缓存客户端：每次都要重新核对
    # version/build，daemon 换版本或换端口时缓存自然失效，不会连到旧服务。
    _last_good_port: int | None = None

    def __init__(self, port: int = 8898):
        self.base = f"http://127.0.0.1:{port}"

    @classmethod
    def reset_discovery_cache(cls) -> None:
        """忘掉上一轮探测结果（测试用，也用于用户显式重连）。"""
        cls._last_good_port = None

    @classmethod
    def discover_ceiling(cls) -> float:
        """`discover()` 用默认参数时的墙钟上界（秒）。

        调用方都在 GUI 线程上，它们要能一眼算出「最坏会冻多久」。闸门阶段
        最多 `PROBE_BUDGET`，之后一次身份核对最多 `IDENTITY_TIMEOUT`。
        """
        return cls.PROBE_BUDGET + cls.IDENTITY_TIMEOUT

    @classmethod
    def _candidate_ports(cls, first_port: int,
                         cached: int | None = None) -> list[int]:
        """探测顺序：环境变量指定 > 调用方端口 > 上一轮端口 > 内置候选。

        缓存只是**排序提示**，不是短路：`discover` 从不让它跳过显式指定的
        端口（用户在 FLIX_API_PORT 里选的口、调用方传进来的口），否则用户
        换端口后窗口会一直连着旧的那个。
        """
        candidates = [first_port]
        env = os.environ.get("FLIX_API_PORT")
        if env and is_port_text(env):
            candidates.insert(0, int(env))
        if cached is not None and cached not in candidates:
            candidates.append(cached)
        candidates += [p for p in cls.CANDIDATE_PORTS if p not in candidates]
        return candidates

    @classmethod
    def discover(cls, first_port: int = 8898, *, timeout: float | None = None,
                 budget: float | None = None,
                 identity: float | None = None) -> "LocalApi | None":
        """Return an API handle for the first port serving a flixcli overview.

        Ports are probed concurrently. Two budgets keep the blank window bounded:
        a short per-port window for "does anything answer at all" (silent and
        dead ports are out after one window, not one 30 s default), and a longer
        identity window for `/api/overview`, which may be doing its first port
        check. The cached port is probed inside the same sweep and only reorders
        the candidates, so the whole call — cache stage included — shares one
        wall-clock deadline.
        """
        per_port = (cls.PROBE_TIMEOUT if timeout is None
                    else max(0.05, float(timeout)))
        total = (cls.PROBE_BUDGET if budget is None
                 else max(0.05, float(budget)))
        identity_wait = (cls.IDENTITY_TIMEOUT if identity is None
                         else max(0.05, float(identity)))
        ports = cls._candidate_ports(first_port, cls._last_good_port)
        found = cls._sweep(ports, per_port, total, identity_wait)
        cls._last_good_port = (
            int(found.base.rsplit(":", 1)[-1]) if found is not None else None)
        return found

    @classmethod
    def _verified(cls, port: int, timeout: float,
                  identity: float | None = None) -> "LocalApi | None":
        """`port` 上跑的确实是本版本的 flixcli 时，返回可用客户端。

        先问轻量 `/api/self` 当闸门：静默端口/死端口在这一步就出局，不会把
        整轮探测拖到 overview 的长上限。闸门过了才核对 overview —— 官方 Flix
        桌面端也答 /api/self（它没有 /api/overview），所以 version/build 这一步
        一步都不能省。
        """
        api = cls(port)
        try:
            gate = api.get("/api/self", timeout=timeout)
        except ApiError:
            return None
        if not isinstance(gate, dict) or not gate:
            return None
        verify = (cls.IDENTITY_TIMEOUT if identity is None
                  else max(0.05, float(identity)))
        try:
            data = api.get("/api/overview", timeout=verify)
        except ApiError:
            return None
        if not isinstance(data, dict) or "self" not in data or "devices" not in data:
            return None
        # Version alone is not identity: a pre-fix and a post-fix build
        # both answer 2.4.0. Reusing the old daemon silently disables the
        # new endpoints (and this actually happened during an upgrade).
        # Require both; the offline page offers to start a fresh one.
        if (data.get("version") == APP_VERSION
                and data.get("build") == APP_BUILD):
            return api
        return None

    @classmethod
    def overviews(cls, ports, *, timeout: float | None = None) -> "dict[int, dict]":
        """并发读取多个端口的 `/api/overview`，只返回认得出的 JSON 对象。

        `_stop_stale_daemons` 要逐个端口看身份：串行 + `_request` 默认 30 秒
        超时意味着 6 个候选端口能把 GUI 线程按满三分钟。并发 + 一个上限把它
        压成「最慢的那个端口」，调用方的判定逻辑一字不变。
        """
        wait = (cls.IDENTITY_TIMEOUT if timeout is None
                else max(0.05, float(timeout)))
        port_list = list(ports)
        if not port_list:
            return {}
        found: "dict[int, dict]" = {}
        results: "queue.Queue[tuple[int, dict | None]]" = queue.Queue()

        def probe(port: int) -> None:
            try:
                data = cls(port).get("/api/overview", timeout=wait)
            except ApiError:
                data = None
            except Exception:  # noqa: BLE001 - 探测线程不许把异常带回主线程
                data = None
            results.put((port, data if isinstance(data, dict) else None))

        for port in port_list:
            threading.Thread(target=probe, args=(port,),
                             name=f"flix-overview-{port}", daemon=True).start()

        # 多给半秒：线程在 socket 超时之后还要把结果塞进队列。
        deadline = time.monotonic() + wait + 0.5
        remaining = len(port_list)
        while remaining:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                port, data = results.get(timeout=left)
            except queue.Empty:
                break
            remaining -= 1
            if data is not None:
                found[port] = data
        return found

    @classmethod
    def _sweep(cls, ports: list[int], per_port: float, budget: float,
               identity: float | None = None) -> "LocalApi | None":
        """并发探测 `ports`，按候选顺序返回第一个可用的客户端。

        每个探测线程都是 daemon，闸门受 `window` 限制，身份核对受 `identity`
        限制。调用方在「所有候选都有了结论」或总上限到点时立刻返回，即使还有
        线程卡在 read 里也不会拖住界面（下一轮探测重新起线程，不会一直攒着）。
        """
        if not ports:
            return None
        window = max(0.05, min(per_port, budget))
        identity_wait = (cls.IDENTITY_TIMEOUT if identity is None
                         else max(0.05, float(identity)))
        # 单个端口最坏情况 = 闸门（≤budget）+ 身份核对（≤identity）：上面的
        # 提前退出保证「没有端口答话」时耗的是 window，而不是这个总和。
        deadline = time.monotonic() + budget + identity_wait
        results: "queue.Queue[tuple[int, LocalApi | None]]" = queue.Queue()
        pending = set(range(len(ports)))

        def probe(index: int, port: int) -> None:
            try:
                results.put((index, cls._verified(port, window, identity_wait)))
            except Exception:  # noqa: BLE001 - 探测线程不许把异常带回主线程
                results.put((index, None))

        for index, port in enumerate(ports):
            threading.Thread(target=probe, args=(index, port),
                             name=f"flix-discover-{port}", daemon=True).start()

        best: "LocalApi | None" = None
        best_index = len(ports)
        while pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                index, api = results.get(timeout=remaining)
            except queue.Empty:
                break
            pending.discard(index)
            if api is not None and index < best_index:
                best, best_index = api, index
            # 更靠前的候选都还没有结论时才值得继续等。
            if best is not None and all(i > best_index for i in pending):
                break
        return best

    def get(self, path: str, timeout: float = 30):
        return self._request(path, timeout=timeout)

    def post(self, path: str, payload: dict, timeout: int = 30):
        return self._request(path, payload, timeout)

    def bytes(self, path: str) -> bytes:
        try:
            with urllib.request.urlopen(self.base + path,  # nosec B310
                                       timeout=3) as response:
                return response.read()
        except (OSError, urllib.error.URLError) as exc:
            raise ApiError(str(exc)) from exc

    def _request(self, path: str, payload: dict | None = None,
                 timeout: int = 30):
        try:
            data = json.dumps(payload).encode("utf-8") if payload is not None else None
            req = urllib.request.Request(self.base + path, data=data,
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as response:  # nosec B310
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                body = json.loads(exc.read().decode("utf-8"))
            except (ValueError, OSError):
                body = {"error": f"http-{exc.code}"}
            raise ApiError(body.get("detail") or body.get("error", str(exc))) from exc
        except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
            raise ApiError(str(exc)) from exc


class ApiThread(QThread):
    result = Signal(object)
    failed = Signal(str)

    def __init__(self, fn):
        super().__init__()
        self.fn = fn

    def run(self):
        try:
            self.result.emit(self.fn())
        except Exception as exc:  # worker boundary; surface the exact message
            self.failed.emit(str(exc))


# 关窗时还没退出的 QThread 必须留着 Python 引用，直到它自己 finished。
#
# `ApiThread.run()` 里跑的是一次阻塞 HTTP（`discover` / `get`），它没有事件
# 循环，`quit()` 对它无效；`wait(1500)` 只会把**关窗**冻住 1.5 秒，然后照样
# 留下一个 running 线程。窗口一析构、Python 引用一断，C++ 里的 QThread 就被
# 回收，Qt 直接 abort —— 进程退出码 0xC0000409，日志只有一行
# "QThread: Destroyed while thread is still running"。所以：只做有界等待，
# 没退出就挂在这里等 finished，既不阻塞主线程，也不销毁还在跑的线程。
_LINGERING_WORKERS: "list[ApiThread]" = []


def _linger_worker(worker) -> None:
    """把一个还没退出的 QThread 托管到自己结束（不阻塞，不 terminate）。"""
    if worker is None or worker in _LINGERING_WORKERS:
        return
    _LINGERING_WORKERS.append(worker)

    def forget(_=None, held=worker) -> None:
        try:
            _LINGERING_WORKERS.remove(held)
        except ValueError:
            pass

    try:
        worker.finished.connect(forget)
    except (RuntimeError, TypeError):
        # 连接不上就退化成「一直持有」：宁可多留一个对象，也不能让运行中的
        # QThread 被回收。
        pass


def _forget_worker(worker) -> None:
    """测试用：把一个托管中的 worker 移出登记表（不碰线程本身）。"""
    try:
        _LINGERING_WORKERS.remove(worker)
    except ValueError:
        pass


def _join_threads_bounded(workers, budget: float = 2.0) -> None:
    """在一个**共享**预算内尽力收线程，收不掉的交给托管表。

    逐个 `wait(2000)` 串起来是 7×2 秒：界面退出能冻十几秒，比不做还糟。这里
    所有线程共用一条 deadline，超时之后立刻转托管（对象留着、线程照跑），
    绝不在 GUI 线程里无限 join，也不 terminate 一个正在读写的线程。
    """
    deadline = time.monotonic() + max(0.0, float(budget))
    for worker in workers:
        if worker is None:
            continue
        try:
            worker.quit()
        except (RuntimeError, AttributeError):
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _linger_worker(worker)
            continue
        try:
            if worker.wait(int(min(remaining, 1.0) * 1000)):
                continue
        except (RuntimeError, AttributeError):
            continue
        _linger_worker(worker)


def cli_command(args: list[str]) -> list[str]:
    """How to invoke this app's own CLI: the frozen binary re-enters itself,
    a source checkout goes through the module. `serve`/`mcp`/`update` rely on
    this exact split, so keep it in one place."""
    if getattr(sys, "frozen", False):
        return [sys.executable, *args]
    return [sys.executable, "-m", "flixcli.cli", *args]


def run_cli_json(args: list[str], timeout: float = 180.0) -> dict:
    """Run a CLI subcommand and return its JSON payload.

    `update` prints a human log line before a *pretty-printed* JSON object, so
    the payload has to be found by decoding from each candidate brace rather
    than by taking the last line.
    """
    import subprocess
    kwargs = {"capture_output": True, "text": True, "timeout": timeout}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    proc = subprocess.run(cli_command(args), **kwargs)
    payload = parse_cli_json(proc.stdout or "")
    if payload is None:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise RuntimeError(f"命令没有返回结果（退出码 {proc.returncode}）："
                           + (detail[-1] if detail else "无输出"))
    if not payload.get("ok"):
        raise RuntimeError(str(payload.get("detail") or payload.get("error")
                               or "命令失败"))
    return payload


def parse_cli_json(text: str) -> dict | None:
    """First JSON object in `text` that carries an `ok` verdict."""
    decoder = json.JSONDecoder()
    index = text.find("{")
    while index != -1:
        try:
            obj, _end = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            index = text.find("{", index + 1)
            continue
        if isinstance(obj, dict) and "ok" in obj:
            return obj
        index = text.find("{", index + 1)
    return None


# Avatar discs are intentionally dark in both themes so the white glyph stays
# legible; they are not part of the light/dark token swap.
AVATAR_TONES = ("#33473e", "#42574d", "#2a3b33")


def avatar_color(key: str) -> QColor:
    # Three ink tones from the product's neutral family. Variation comes from
    # lightness, not a rainbow wheel: the list stays one palette.
    return QColor(AVATAR_TONES[sum(key.encode()) % len(AVATAR_TONES)])


class Avatar(QLabel):
    """Circle with the first glyph of the display name (hue from the key).

    Rendered into a QPixmap once — no custom paintEvent, so the widget is
    safe to construct before show.
    """

    def __init__(self, text: str, key: str, size: int = 38):
        super().__init__()
        self._size = size
        self.setFixedSize(size, size)
        self.set_alignment(Qt.AlignCenter)
        self.set_identity(text, key)

    def set_alignment(self, alignment):
        self.setAlignment(alignment)

    def set_identity(self, text: str, key: str):
        size = self._size
        pm = QPixmap(size, size)
        pm.fill(Qt.transparent)
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(avatar_color(key)))
        painter.drawEllipse(1, 1, size - 2, size - 2)
        painter.setPen(QColor("white"))
        font = QFont(self.font())
        font.setPointSizeF(max(10.0, size / 30.0))
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(pm.rect(), Qt.AlignCenter, text[:1].upper())
        painter.end()
        self.setPixmap(pm)


class ElidedLabel(QLabel):
    """Single-line label that ellipsizes at its real width.

    The session cards used to pre-truncate titles for a 320 px sidebar, which
    hard-clipped them once the panel narrowed. Eliding here means the text
    follows whatever width the layout actually gives it.
    """

    def __init__(self, text: str = "", mode: Qt.TextElideMode = Qt.ElideRight):
        super().__init__()
        self._full_text = text
        self._mode = mode
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setToolTip(text)
        self._apply()

    def setText(self, text: str):
        self._full_text = text
        self.setToolTip(text)
        self._apply()

    def fullText(self) -> str:
        return self._full_text

    def minimumSizeHint(self):
        hint = super().minimumSizeHint()
        return QSize(0, hint.height())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._apply()

    def _apply(self):
        shown = QFontMetrics(self.font()).elidedText(
            self._full_text, self._mode, max(0, self.width()))
        if shown != QLabel.text(self):
            QLabel.setText(self, shown)


def system_transparency_enabled() -> bool:
    """Windows' accessibility switch for transparency in the UI."""
    if sys.platform != "win32":
        return True
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            value, _ = winreg.QueryValueEx(key, "EnableTransparency")
        return bool(value)
    except OSError:
        return True


def system_motion_enabled() -> bool:
    """Windows' "show animations in Windows" accessibility switch.

    HIG Motion: motion must be optional, so the page transition listens to the
    same setting people already use to calm the rest of the desktop.
    """
    if sys.platform != "win32":
        return True
    try:
        enabled = ctypes.c_int(1)
        ok = ctypes.windll.user32.SystemParametersInfoW(
            0x1042, 0, ctypes.byref(enabled), 0)  # SPI_GETCLIENTAREAANIMATION
        return bool(enabled.value) if ok else True
    except (AttributeError, OSError):
        return True


def system_contrast_enabled() -> bool:
    """Windows' high-contrast switch.

    HIG Accessibility: when the system asks for increased contrast, the
    interface must not replace it with a translucent material, so glass is
    suspended and the opaque theme takes over.
    """
    if sys.platform != "win32":
        return False
    try:
        class HIGHCONTRASTW(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint),
                        ("dwFlags", ctypes.c_uint),
                        ("lpszDefaultScheme", ctypes.c_wchar_p)]

        hc = HIGHCONTRASTW()
        hc.cbSize = ctypes.sizeof(HIGHCONTRASTW)
        ok = ctypes.windll.user32.SystemParametersInfoW(
            0x0042, hc.cbSize, ctypes.byref(hc), 0)  # SPI_GETHIGHCONTRAST
        return bool(hc.dwFlags & 0x00000001) if ok else False  # HCF_HIGHCONTRASTON
    except (AttributeError, OSError):
        return False


def desktop_snapshot():
    """Grab the composited desktop before our own window is mapped.

    Returns ``(image, origin)`` in logical screen coordinates. The material is
    rendered from this still rather than from DWM: on Windows the Mica/acrylic
    attribute call succeeds for a Qt top-level window, but the surface stays
    opaque (Qt's window is layered), so the backdrop never shows through.
    """
    app = QApplication.instance()
    if app is None:
        return None
    screens = app.screens()
    if not screens:
        return None
    union = QRect()
    for screen in screens:
        union = union.united(screen.geometry())
    if union.isEmpty():
        return None
    image = QImage(union.size(), QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.black)
    painter = QPainter(image)
    drawn = False
    for screen in screens:
        pixmap = screen.grabWindow(0)
        if pixmap.isNull():
            continue
        geometry = screen.geometry()
        painter.drawImage(QRect(geometry.topLeft() - union.topLeft(), geometry.size()),
                          pixmap.toImage())
        drawn = True
    painter.end()
    return (image, union.topLeft()) if drawn else None


def blur_image(image: QImage, radius: float) -> QImage:
    scene = QGraphicsScene()
    item = QGraphicsPixmapItem(QPixmap.fromImage(image))
    effect = QGraphicsBlurEffect()
    effect.setBlurRadius(radius)
    effect.setBlurHints(QGraphicsBlurEffect.BlurHint.QualityHint)
    item.setGraphicsEffect(effect)
    scene.addItem(item)
    out = QImage(image.size(), QImage.Format_ARGB32_Premultiplied)
    out.fill(Qt.transparent)
    painter = QPainter(out)
    scene.render(painter, QRectF(out.rect()), QRectF(image.rect()))
    painter.end()
    return out


class GlassBackdrop(QWidget):
    """Fallback backdrop: a blurred desktop still, tinted per theme.

    Windows 11 22H2+ draws the real thing (Mica/Acrylic) behind the window, so
    this widget only paints when ``set_native(True)`` has not been called. The
    still is captured once at launch, which is why it drifts whenever the
    window moves or the desktop behind changes — that is the fallback, not the
    preferred look.
    """

    SHRINK = 4  # blur at quarter resolution; the upscale hides the loss

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("glassRoot")
        self._source: QImage | None = None
        self._origin = QPoint(0, 0)
        self._tint = QColor(PALETTES["dark"]["bg"])
        self._tint_alpha = 150
        self._enabled = False
        self._native = False
        self._cache: QPixmap | None = None
        self._cache_key = None
        # Blurring a maximized window costs tens of milliseconds; do it once
        # the resize/move settles instead of on every paint.
        self._rebuild = QTimer(self)
        self._rebuild.setSingleShot(True)
        self._rebuild.setInterval(80)
        self._rebuild.timeout.connect(self._rebuild_cache)

    def has_source(self) -> bool:
        return self._source is not None and not self._source.isNull()

    def set_snapshot(self, snapshot) -> None:
        if snapshot:
            self._source, self._origin = snapshot
        self._invalidate()

    def set_material(self, tint: QColor, alpha: int, enabled: bool) -> None:
        self._tint = QColor(tint)
        self._tint_alpha = int(alpha)
        self._enabled = bool(enabled)
        self._invalidate()

    def set_native(self, native: bool) -> None:
        """DWM paints the surface; stop painting our own still over it."""
        self._native = bool(native)
        self._invalidate()

    def _invalidate(self) -> None:
        self._cache_key = None
        self._cache = None
        self.update()

    def _crop(self):
        if not self._enabled or not self.has_source():
            return None
        size = self.size()
        if size.isEmpty():
            return None
        offset = self.mapToGlobal(QPoint(0, 0)) - self._origin
        canvas = QImage(size, QImage.Format_ARGB32_Premultiplied)
        canvas.fill(self._tint)
        painter = QPainter(canvas)
        painter.drawImage(QPoint(0, 0), self._source, QRect(offset, size))
        painter.end()
        return canvas

    def _render(self):
        crop = self._crop()
        if crop is None:
            return None
        width, height = crop.width(), crop.height()
        small = crop.scaled(max(1, width // self.SHRINK), max(1, height // self.SHRINK),
                            Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        small = blur_image(small, 9.0)
        canvas = small.scaled(width, height, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        base = canvas.copy()
        # Bleed a grayscale copy into the blur so the desktop reads as a
        # material instead of a picture competing with the text. Qt has no
        # HSL saturation blend mode; this is the cheap equivalent.
        gray = canvas.convertToFormat(QImage.Format_Grayscale8).convertToFormat(
            QImage.Format_ARGB32_Premultiplied)
        painter = QPainter(canvas)
        # HIG asks for a 1.2-1.5x saturation boost so colors stay lively
        # through the material; overlay with the blur is the cheap Qt
        # approximation. Only enough gray to keep text from fighting the
        # wallpaper bleeds in.
        painter.setOpacity(0.15)
        painter.drawImage(0, 0, gray)
        painter.setOpacity(0.2)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Overlay)
        painter.drawImage(0, 0, base)
        painter.setOpacity(0.35)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SoftLight)
        painter.drawImage(0, 0, base)
        tint = QColor(self._tint)
        if tint.lightness() < 128:
            # A dark desktop under a dark tint is otherwise a flat sheet;
            # screen-blend the blur back so the material keeps its glow.
            painter.setOpacity(0.35)
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Screen)
            painter.drawImage(0, 0, base)
        painter.setOpacity(1.0)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        dark = tint.lightness() < 128
        alpha = self._tint_alpha
        if dark:
            # A bright window behind a dark theme would otherwise turn the
            # rail and sidebar into a washed-out sheet. Deepen the tint in
            # proportion to how bright the desktop actually is, so the
            # material looks the same whatever is behind the window.
            probe = small.scaled(8, 8, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
            samples = [probe.pixelColor(x, y).lightness()
                       for y in range(probe.height()) for x in range(probe.width())]
            mean = sum(samples) / max(1, len(samples))
            alpha = min(255, int(alpha + max(0.0, (mean - 70) * 0.6)))
        tint.setAlpha(alpha)
        painter.fillRect(canvas.rect(), tint)
        highlight = QLinearGradient(0, 0, 0, height * 0.7)
        highlight.setColorAt(0.0, QColor(255, 255, 255, 40 if dark else 48))
        highlight.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.fillRect(canvas.rect(), highlight)
        # A single soft specular band: the one liquid-glass cue that still
        # reads when the desktop behind is dark and low-contrast.
        sheen = QLinearGradient(0, 0, width * 0.9, height)
        sheen.setColorAt(0.0, QColor(255, 255, 255, 0))
        sheen.setColorAt(0.38, QColor(255, 255, 255, 0))
        sheen.setColorAt(0.5, QColor(255, 255, 255, 16 if dark else 24))
        sheen.setColorAt(0.62, QColor(255, 255, 255, 0))
        sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.fillRect(canvas.rect(), sheen)
        painter.end()
        return QPixmap.fromImage(canvas)

    def _cache_signature(self):
        return (self.size(), self.mapToGlobal(QPoint(0, 0)), self._enabled,
                self._tint.rgba(), self._tint_alpha)

    def _rebuild_cache(self):
        self._cache_key = self._cache_signature()
        try:
            self._cache = self._render()
            self._last_error = None
        except Exception as exc:  # noqa: BLE001
            # An exception escaping a paint handler aborts the process; a flat
            # tint is always an acceptable fallback. Keep the reason so a
            # window with no material can be diagnosed instead of guessed at.
            self._cache = None
            self._last_error = f"{type(exc).__name__}: {exc}"
        self.update()

    def paintEvent(self, event):
        if self._native:
            # DWM owns the surface; painting here would hide the real blur.
            return
        key = self._cache_signature()
        if key != self._cache_key:
            if self._cache is None:
                self._rebuild_cache()
            elif not self._rebuild.isActive():
                self._rebuild.start()
        painter = QPainter(self)
        if self._cache is not None:
            if self._cache.size() == self.size():
                painter.drawPixmap(0, 0, self._cache)
            else:
                # The old material stretched reads better than a blank frame
                # while the debounced rebuild waits for the drag to settle.
                painter.drawPixmap(self.rect(), self._cache)
        # No material: paint nothing so the window's own gradient shows.


class _HoverIconButton(QPushButton):
    """A window button whose glyph changes ink while it is hovered.

    QSS can restyle a background on :hover but cannot recolour an icon, and the
    close button turns red on hover, where the resting grey would disappear.
    """

    def __init__(self, name: str, normal: str, size: int, hover: str):
        super().__init__()
        self._icon_size = size
        self.set_icon(name, normal, hover)
        self.setIconSize(QSize(size, size))

    def set_icon(self, name: str, normal: str, hover: str) -> None:
        """Redraw both inks: the palette was just swapped or the state changed."""
        self._name = name
        self._normal_color = normal
        self._hover_color = hover
        self.setIcon(icon(name, normal, self._icon_size))

    def enterEvent(self, event):  # noqa: N802 - Qt naming
        self.setIcon(icon(self._name, self._hover_color, self._icon_size))
        super().enterEvent(event)

    def leaveEvent(self, event):  # noqa: N802 - Qt naming
        self.setIcon(icon(self._name, self._normal_color, self._icon_size))
        super().leaveEvent(event)


class TitleBar(QFrame):
    """Custom title bar: drag, double-click maximize, window buttons."""

    def __init__(self, window: "MainWindow"):
        super().__init__()
        self.window = window
        self.setFixedHeight(42)
        self.setObjectName("titleBar")
        self._icon_color = PALETTES["dark"]["muted"]

        row = QHBoxLayout(self)
        row.setContentsMargins(14, 0, 0, 0)
        row.setSpacing(10)
        logo = QLabel()
        logo.setPixmap(logo_pixmap(24))
        name = QLabel("RelayDesk")
        name.setObjectName("titleName")
        row.addWidget(logo)
        row.addWidget(name)
        row.addStretch()

        self.btn_min = self._win_button("min", self._minimize)
        self.btn_min.setAccessibleName("最小化")
        self.btn_max = self._win_button("max", self._toggle_max)
        self.btn_max.setAccessibleName("最大化")
        self.btn_close = self._win_button("close", self._close, danger=True)
        self.btn_close.setAccessibleName("关闭")
        for b in (self.btn_min, self.btn_max, self.btn_close):
            row.addWidget(b)

    def _win_button(self, icon_name: str, fn, danger: bool = False) -> QPushButton:
        if danger:
            # Hover paints the frame with $danger, so the glyph has to flip to
            # the ink that survives it (dark ink in dark mode, white in light).
            b = _HoverIconButton(icon_name, self._icon_color, 15,
                                 PALETTES[self.window.theme]["on_accent"])
        else:
            b = QPushButton()
            b.setIcon(icon(icon_name, self._icon_color, 15))
        b.setObjectName("closeBtn" if danger else "winBtn")
        b.setIconSize(QSize(15, 15))
        b.setFixedSize(44, 42)
        b.setCursor(Qt.PointingHandCursor)
        b.clicked.connect(fn)
        return b

    def refresh_icons(self, color: str) -> None:
        """Window buttons are pixmaps, so a theme switch must redraw them."""
        self._icon_color = color
        hover = PALETTES[self.window.theme]["on_accent"]
        self.btn_min.setIcon(icon("min", color, 15))
        self.btn_max.setIcon(
            icon("restore" if self.window.isMaximized() else "max", color, 15))
        self.btn_close.set_icon("close", color, hover)

    def _minimize(self):
        self.window.showMinimized()

    def _toggle_max(self):
        if self.window.isMaximized():
            self.window.showNormal()
            self.btn_max.setIcon(icon("max", self._icon_color, 15))
        else:
            self.window.showMaximized()
            self.btn_max.setIcon(icon("restore", self._icon_color, 15))

    def _close(self):
        self.window.close()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.window._drag_pos = event.globalPosition().toPoint()

    def mouseMoveEvent(self, event):
        if self.window._drag_pos is not None and not self.window.isMaximized():
            delta = event.globalPosition().toPoint() - self.window._drag_pos
            self.window.move(self.window.pos() + delta)
            self.window._drag_pos = event.globalPosition().toPoint()

    def mouseReleaseEvent(self, event):
        self.window._drag_pos = None

    def mouseDoubleClickEvent(self, event):
        self._toggle_max()


def _mask_token(token: str) -> str:
    """首 6 位 + … + 末 4 位；太短就整体掩掉。和 Android 端口径一致。"""
    text = str(token or "")
    if len(text) <= 12:
        return "…" if text else ""
    return f"{text[:6]}…{text[-4:]}"


# ---------- 设备授权（配对 ≠ 授权） ----------
# 第一性原理：配对 = 「我认识这台设备」（身份层），授权 = 「我允许它做什么」
# （能力层）。旧实现把两步合成一步，于是「拿到共享密钥」直接等于「可以远程执行
# 命令」。服务端现在按能力表拒绝（403 capability-not-granted），GUI 这一侧要做
# 的只有一件：让用户看得见「现在到底给了什么」，并给一个写同一张表的按钮。
PRIVILEGED_CAPABILITY_HINTS = {
    "exec": "远程命令（rdShell 一次性 exec / PTY）",
    "screen": "查看屏幕（屏幕共享）",
    "control": "远程控制（鼠标 / 键盘）",
}


def _fingerprint_prefix(fingerprint: str, size: int = 8) -> str:
    """指纹前缀：完整指纹是设备身份，没必要整串摊在（可能被共享的）画面上。"""
    text = str(fingerprint or "")
    return text[:size] if text else "（未知）"


def _secret_origin_text(origin: str) -> str:
    """密钥来源分级（强 / 弱 / 无）。**永远不返回密钥本身**。

    用 config 的常量做键：来源分级只有一处定义，GUI 不会自己编一套。
    """
    from .config import SECRET_ORIGIN_HTTP, SECRET_ORIGIN_QR
    return {
        SECRET_ORIGIN_QR: "强（二维码带外）",
        SECRET_ORIGIN_HTTP: "弱（HTTP 明文交换）",
    }.get(str(origin or ""), "无（legacy 配对）")


def _capability_summary(grants) -> str:
    """`message,exec` 这种给人看的能力列表；空列表也要说清楚是「无」。"""
    caps = [str(cap) for cap in (grants or []) if cap]
    return ",".join(caps) if caps else "无"


class DeviceTrustDialog(QDialog):
    """给一台已配对设备授予 exec / screen / control，或撤销。

    所有写入都走 `Store.grant/revoke_grant`（和 `flix trust` 同一条路），没有
    第二条授权通道；撤销立即生效 —— 服务端每个敏感请求都现查能力表，不需要重启
    守护进程。对话框只显示密钥的**来源分级**：这个窗口会出现在共享屏幕上，密钥
    明文一旦画出来就等于交给了看画面的人。

    ``store_factory`` 必须每次返回一个新的 ``Store``（默认就是）；测试用临时库。
    """

    changed = Signal()

    def __init__(self, store_factory=None, fingerprint: str = "", parent=None):
        super().__init__(parent)
        from .config import PRIVILEGED_CAPABILITIES

        self._store_factory = store_factory or self._default_store
        self.fingerprint = str(fingerprint or "")
        self.setWindowTitle("设备授权")
        self.setObjectName("trustDialog")
        self.setMinimumWidth(560)
        self.setMinimumHeight(520)

        box = QVBoxLayout(self)
        box.setContentsMargins(22, 18, 22, 16)
        box.setSpacing(10)

        title = QLabel("设备授权")
        title.setObjectName("pageTitle")
        box.addWidget(title)
        note = QLabel(
            "配对只代表「我认识这台设备」。远程命令、看屏幕、远程控制必须在这里"
            "显式授予；未授予时默认只允许收发消息与文件。")
        note.setObjectName("muted")
        note.setWordWrap(True)
        box.addWidget(note)

        self.device_list = QListWidget()
        self.device_list.setObjectName("contentList")
        self.device_list.setMinimumHeight(132)
        self.device_list.currentItemChanged.connect(self._on_device_changed)
        box.addWidget(self.device_list, 1)

        card = QFrame()
        card.setObjectName("settingsCard")
        card_box = QVBoxLayout(card)
        card_box.setContentsMargins(16, 12, 16, 12)
        card_box.setSpacing(6)
        self.device_title = QLabel("选择一台已配对设备")
        self.device_title.setObjectName("entityName")
        card_box.addWidget(self.device_title)
        self.device_detail = QLabel("")
        self.device_detail.setObjectName("muted")
        self.device_detail.setWordWrap(True)
        card_box.addWidget(self.device_detail)
        self.capabilities_label = QLabel("")
        self.capabilities_label.setObjectName("settingsText")
        self.capabilities_label.setWordWrap(True)
        card_box.addWidget(self.capabilities_label)
        baseline = QLabel(
            "message（收发消息与文件）随配对自动授予、不能撤销；"
            "下面三项与它无关，勾选后立即写入本机授权表。")
        baseline.setObjectName("muted")
        baseline.setWordWrap(True)
        card_box.addWidget(baseline)
        self.capability_checks: dict[str, QCheckBox] = {}
        for capability in PRIVILEGED_CAPABILITIES:
            check = QCheckBox(PRIVILEGED_CAPABILITY_HINTS.get(capability, capability))
            check.setObjectName("trustCapability")
            check.setProperty("capability", capability)
            check.toggled.connect(
                lambda on, cap=capability: self.set_capability(cap, bool(on)))
            self.capability_checks[capability] = check
            card_box.addWidget(check)
        box.addWidget(card)

        row = QHBoxLayout()
        self.revoke_all_button = QPushButton("撤销全部特权")
        self.revoke_all_button.setObjectName("secondaryButton")
        self.revoke_all_button.setCursor(Qt.PointingHandCursor)
        self.revoke_all_button.clicked.connect(self.revoke_all)
        self.close_button = QPushButton("完成")
        self.close_button.setObjectName("primaryBtn")
        self.close_button.setCursor(Qt.PointingHandCursor)
        self.close_button.clicked.connect(self.accept)
        row.addWidget(self.revoke_all_button)
        row.addStretch()
        row.addWidget(self.close_button)
        box.addLayout(row)

        self.reload()

    @staticmethod
    def _default_store():
        from .config import Store
        return Store()

    # -- 读 ----------------------------------------------------------------

    def _rows(self) -> list[dict]:
        with self._store_factory() as store:
            return store.grant_table()

    def _selected_fingerprint(self) -> str:
        item = self.device_list.currentItem()
        return str(item.data(Qt.UserRole) or "") if item is not None else ""

    # -- 画 ----------------------------------------------------------------

    def reload(self) -> None:
        """从库里重建已配对设备列表，再重画面板。"""
        rows = self._rows()
        wanted = self._selected_fingerprint() or self.fingerprint
        self.device_list.blockSignals(True)
        self.device_list.clear()
        for row in rows:
            item = QListWidgetItem(
                f"{row.get('alias') or '（未命名）'} · "
                f"{_fingerprint_prefix(row.get('fingerprint'))}\n"
                f"    {_secret_origin_text(row.get('secretOrigin'))} · "
                f"{_capability_summary(row.get('grants'))}")
            item.setData(Qt.UserRole, row.get("fingerprint") or "")
            self.device_list.addItem(item)
        self.device_list.blockSignals(False)
        self.fingerprint = wanted
        self._select_fingerprint(wanted)
        self.refresh()

    def _select_fingerprint(self, fingerprint: str) -> None:
        count = self.device_list.count()
        if not count:
            return
        if fingerprint:
            for index in range(count):
                item = self.device_list.item(index)
                if item.data(Qt.UserRole) == fingerprint:
                    self.device_list.setCurrentItem(item)
                    return
            # 指定了设备但它没配对：不替用户选另一台（那会显示错的授权状态）。
            self.device_list.setCurrentRow(-1)
            return
        self.device_list.setCurrentRow(0)

    def refresh(self) -> None:
        """按库里的授权表重画面板 —— store 是唯一事实来源，不缓存半份状态。"""
        fingerprint = self._selected_fingerprint() or self.fingerprint
        rows = self._rows()
        row = next((r for r in rows if r.get("fingerprint") == fingerprint), None)
        if row is None:
            self.fingerprint = fingerprint
            self.device_title.setText(
                "没有已配对设备" if not rows
                else ("这台设备还没有配对" if fingerprint else "选择一台已配对设备"))
            self.device_detail.setText(
                "先配对（flix pair / 扫码），配对之后才有能力可授予。")
            self.capabilities_label.setText("当前能力：无")
            for check in self.capability_checks.values():
                check.blockSignals(True)
                check.setChecked(False)
                check.setEnabled(False)
                check.blockSignals(False)
            self.revoke_all_button.setEnabled(False)
            return
        self.fingerprint = fingerprint
        where = (f"{row.get('ip')}:{row.get('port')}"
                 if row.get("ip") else "地址未知")
        self.device_title.setText(
            row.get("alias") or _fingerprint_prefix(fingerprint))
        self.device_detail.setText(
            f"指纹 {_fingerprint_prefix(fingerprint)} · {where} · "
            f"密钥来源 {_secret_origin_text(row.get('secretOrigin'))}")
        grants = [str(cap) for cap in (row.get("grants") or [])]
        self.capabilities_label.setText(f"当前能力：{_capability_summary(grants)}")
        for capability, check in self.capability_checks.items():
            check.blockSignals(True)
            check.setChecked(capability in grants)
            check.setEnabled(True)
            check.blockSignals(False)
        self.revoke_all_button.setEnabled(
            any(cap in grants for cap in self.capability_checks))

    # -- 写 ----------------------------------------------------------------

    def set_capability(self, capability: str, granted: bool) -> bool:
        """授予 / 撤销一项能力（走 Store.grant / revoke_grant，没有别的通道）。"""
        capability = str(capability or "")
        if capability not in self.capability_checks:
            return False
        fingerprint = self._selected_fingerprint() or self.fingerprint
        if not fingerprint:
            return False
        with self._store_factory() as store:
            ok = (store.grant(fingerprint, capability) if granted
                  else store.revoke_grant(fingerprint, capability))
        self.refresh()
        if ok:
            self.changed.emit()
        return ok

    def revoke_all(self) -> list[str]:
        """撤销这台设备的全部特权；message 是配对基线，不在其中。"""
        fingerprint = self._selected_fingerprint() or self.fingerprint
        if not fingerprint:
            return []
        with self._store_factory() as store:
            revoked = [cap for cap in self.capability_checks
                       if store.revoke_grant(fingerprint, cap)]
        self.refresh()
        if revoked:
            self.changed.emit()
        return revoked

    def _on_device_changed(self, current, _previous=None) -> None:
        # 清空选择（未配对的目标设备）不算「换了一台」：保留 self.fingerprint，
        # 否则面板会退回「选择设备」而不是说清楚「这台还没配对」。
        if current is None:
            return
        self.fingerprint = str(current.data(Qt.UserRole) or "")
        self.refresh()


class MainWindow(QMainWindow):
    HOT_MARGIN = 6
    SIDEBAR_WIDE = 320
    SIDEBAR_NARROW = 280
    NARROW_BELOW = 1240

    def __init__(self, api_port: int = 8898, *, snapshot=None):
        super().__init__()
        self.api = LocalApi(api_port)
        self.api_port = api_port
        # 关窗后到达的排队信号（failed/result）不许再把探测、对话框或后台
        # 线程拉起来：那时窗口正在销毁，起线程=在自己的析构过程里重入。
        self._closing = False
        self._snapshot = snapshot
        self.glass = self._load_glass()
        self.animations = self._load_animations()
        self._high_contrast = system_contrast_enabled()
        self._page_fade: QPropertyAnimation | None = None
        self.worker: ApiThread | None = None
        self.action_worker: ApiThread | None = None
        self.payload: dict = {}
        self.self_id = ""
        self.current: dict | None = None
        # Which rail section the user is looking at. It decides whether a data
        # poll may (re)show the transcript: opening a chat must not yank a
        # reader off the settings or transfers page.
        self.mode = "devices"
        self.media_seq = 0
        self._drag_pos: QPoint | None = None
        self.offline_mode = False
        self._auto_start_tried = False
        self._seen_bubbles: set[str] | None = None
        self._update_worker: ApiThread | None = None
        self._prefetch_worker: ApiThread | None = None
        self._update_info: dict | None = None
        self._update_ready = False
        self._tray = None
        self._toasts: list[Toast] = []
        # Rebuilding the transcript every poll destroys any text selection, so
        # the renderer remembers what it last drew and skips identical frames.
        self._timeline_signature = None
        # "Follow the tail": true while the reader is at the newest message.
        # Switching conversations turns it on; scrolling up turns it off so a
        # poll cannot drag the reader away from history.
        self._follow_tail = True
        self._timeline_rebuilding = False
        # Mounted transcript rows, keyed by message id (days get their own key).
        # The renderer diffs against these instead of rebuilding everything.
        self._timeline_keys = []
        self._timeline_rows = {}
        self._timeline_row_sig = {}
        self._anchor_target = None
        self._pending_anchor = None
        self._setting_scroll = False
        self._pixmap_cache = {}
        self._render_seq = 0
        # True only when the reader moved the timeline themselves; layout
        # reflows and programmatic restores must not count as user intent.
        self._user_scrolled = False
        self.setWindowTitle("RelayDesk")
        self.resize(1280, 840)
        self.setMinimumSize(980, 640)
        if sys.platform == "darwin":
            # macOS keeps the native title bar: traffic lights, resize borders
            # and window dragging come from the system, not from WM_NCHITTEST.
            self.setWindowFlags(Qt.Window)
        else:
            self.setWindowFlags(Qt.FramelessWindowHint | Qt.Window)
        self.setObjectName("rootWindow")
        self._build()
        self.install_shortcuts()
        self._enable_round_corners()
        self.refresh()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(2500)

    def showEvent(self, event):
        super().showEvent(event)
        # Self-heal: frameless windows shown on a busy desktop can end up with
        # a collapsed geometry; re-assert the minimum and restore.
        self.setMinimumSize(980, 640)
        if self.width() < 980 or self.height() < 640:
            self.resize(1280, 840)
        # Both platforms paint the backdrop themselves; keep it fed from the
        # live desktop so moving the window or changing wallpaper updates it.
        if sys.platform in ("darwin", "win32"):
            self._start_glass_refresh()

    def moveEvent(self, event):
        super().moveEvent(event)
        self._queue_glass_refresh()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._queue_glass_refresh()

    def _queue_glass_refresh(self) -> None:
        """拖动/缩放停下来 400ms 后再抓背景，过程中不抓以免拖影。"""
        if not getattr(self, "glass", False) or not self.isVisible():
            return
        timer = getattr(self, "_glass_move_timer", None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(400)
            timer.timeout.connect(self._refresh_glass_source)
            self._glass_move_timer = timer
        timer.start()

    def _start_glass_refresh(self) -> None:
        if getattr(self, "_glass_timer", None) is not None:
            return
        self._glass_timer = QTimer(self)
        # 毛玻璃底不需要 3 秒一抓：每次抓图都要重绘整窗，节奏太快就是闪屏。
        # 桌面一般只在换壁纸/切程序时变，30 秒足够，移动窗口时另有即时刷新。
        self._glass_timer.setInterval(30_000)
        self._glass_timer.timeout.connect(self._refresh_glass_source)
        self._glass_timer.start()

    def _refresh_glass_source(self) -> None:
        """Re-grab the desktop behind the window so the blur stays live.

        QScreen.grabWindow would photograph this window too (white feedback),
        so CoreGraphics lists only the windows below ours.
        """
        if not self.glass or system_contrast_enabled():
            return
        root = getattr(self, "glass_root", None)
        if root is None or not root.isVisible():
            return
        app = QApplication.instance()
        if app is None:
            return
        origin = root.mapToGlobal(QPoint(0, 0))
        width, height = max(1, root.width()), max(1, root.height())
        if app.platformName() == "cocoa":
            # Only the real cocoa window has a CGWindow behind it.
            from . import desktop_capture
            image = desktop_capture.grab_below(
                int(self.winId()), origin.x(), origin.y(), width, height)
        elif app.platformName() == "windows":
            # Screen.grabWindow photographs every window, including this one,
            # which would feed the blur its own output. DWM_CLOAK hides the
            # window from the compositor for the half second it takes to grab.
            image = self._grab_desktop_cloaked(origin, width, height)
        else:
            return
        if image is None or image.isNull():
            return
        root.set_snapshot((image, origin))

    def _grab_desktop_cloaked(self, origin: QPoint, width: int, height: int):
        """Grab the desktop behind us without hiding the window.

        DWM_CLOAK did hide it — the window blinked out of the compositor every
        capture, which read as constant flicker. WDA_EXCLUDEFROMCAPTURE
        (Win10 2004+) removes the window from captures while leaving it on
        screen, so the grab never contains our own blur.
        """
        try:
            hwnd = int(self.winId())
            user32 = ctypes.windll.user32
            if not getattr(self, "_capture_excluded", False):
                # 0x11 = WDA_EXCLUDEFROMCAPTURE; only needs to be set once.
                user32.SetWindowDisplayAffinity(hwnd, 0x11)
                self._capture_excluded = True
        except Exception:
            return None
        try:
            screen = QApplication.primaryScreen()
            if screen is None:
                return None
            ratio = screen.devicePixelRatio() or 1.0
            pixmap = screen.grabWindow(
                0,
                int(origin.x() * ratio), int(origin.y() * ratio),
                int(width * ratio), int(height * ratio))
            image = pixmap.toImage() if pixmap is not None else None
            if image is not None and not image.isNull():
                image.setDevicePixelRatio(ratio)
            return image
        except Exception:
            return None

    def live_threads(self) -> list:
        """Workers that may still be running, for shutdown joins."""
        names = ("worker", "action_worker", "scan_worker", "_discovery_worker",
                 "_retry_worker", "_update_worker", "_model_stats_thread",
                 "_model_copy_thread", "_prefetch_worker")
        return [getattr(self, name, None) for name in names
                if getattr(self, name, None) is not None]

    # 关窗时所有 worker 共用这么久。`run()` 里是阻塞 HTTP，拿不到事件循环，
    # `quit()` 对它无效：等再久也只是把关窗冻住，线程照样在跑。所以是「总共」，
    # 不是「每个」。
    CLOSE_WAIT_MS = 200

    def closeEvent(self, event):
        # 先立起「正在关」的闸门：队列里可能已经躺着一个 failed/result 信号，
        # 它一旦在窗口析构过程中被派发，就会再起一次 discover 线程（正是
        # "QThread: Destroyed while thread is still running" 的来路之一）。
        self._closing = True
        self.timer.stop()
        if getattr(self, "_glass_timer", None) is not None:
            self._glass_timer.stop()
        self.offline_mode = True  # stop the refresh/discovery churn
        _join_threads_bounded(self.live_threads(),
                              budget=self.CLOSE_WAIT_MS / 1000.0)
        super().closeEvent(event)

    # ---------- frameless plumbing ----------

    def _apply_system_backdrop(self) -> bool:
        """Hand the surface to the OS compositor when it can blur for real.

        Windows 11 22H2+ paints Mica/Acrylic; macOS gets an NSVisualEffectView
        inserted behind Qt's own view. Either way the app stops drawing its
        launch-time desktop still: the blur follows whatever is actually
        behind the window instead of a frozen screenshot.
        """
        if sys.platform == "darwin":
            # AppKit will not composite a blur view behind Qt's layer-backed
            # content view, and re-parenting the content view stops Qt from
            # rendering at all. macOS therefore refreshes the painted backdrop
            # from a live screen capture instead (see _refresh_glass_source).
            return False
        if sys.platform != "win32":
            return False
        try:
            hwnd = int(self.winId())
            dwm = ctypes.windll.dwmapi
            # DWMWA_USE_IMMERSIVE_DARK_MODE keeps the DWM surface in step with
            # our own theme; it only affects the system-drawn parts.
            dark = ctypes.c_int(0 if self.theme == "light" else 1)
            dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark),
                                      ctypes.sizeof(dark))
            # DWM will happily accept DWMWA_SYSTEMBACKDROP_TYPE for a Qt
            # top-level window and then composite nothing: Qt's window is
            # layered, so the acrylic never reaches the screen. Reporting
            # True here is what made the app go flat — the painted backdrop
            # was switched off in favour of a material that never appeared.
            # Keep the immersive-dark-mode call above (system-drawn edges),
            # then let GlassBackdrop paint the blurred desktop instead.
            kind = ctypes.c_int(1)  # DWMSBT_NONE
            dwm.DwmSetWindowAttribute(hwnd, 38, ctypes.byref(kind),
                                      ctypes.sizeof(kind))
            return False
        except Exception:
            return False

    def _enable_round_corners(self):
        if sys.platform == "win32":
            try:
                hwnd = int(self.winId())
                pref = ctypes.c_int(2)  # DWMWCP_ROUND
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, 33, ctypes.byref(pref), 4)
            except Exception:
                pass

    def nativeEvent(self, eventType, message):
        # WM_NCHITTEST: native resize borders + aero snap for the frameless window
        if eventType == "windows_generic_MSG" and sys.platform == "win32":
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == 0x0084:  # WM_NCHITTEST
                x = ctypes.c_short(msg.lParam & 0xFFFF).value
                y = ctypes.c_short((msg.lParam >> 16) & 0xFFFF).value
                rect = self.geometry()
                g = self.mapToGlobal(QPoint(0, 0))
                left, top = g.x(), g.y()
                right, bottom = left + rect.width(), top + rect.height()
                m = self.HOT_MARGIN
                on_left, on_right = x - left < m, right - x < m
                on_top, on_bottom = y - top < m, bottom - y < m
                if on_top and on_left:
                    return True, 13  # HTTOPLEFT
                if on_top and on_right:
                    return True, 14
                if on_bottom and on_left:
                    return True, 16
                if on_bottom and on_right:
                    return True, 17
                if on_left:
                    return True, 10
                if on_right:
                    return True, 11
                if on_top:
                    return True, 12
                if on_bottom:
                    return True, 15
        return super().nativeEvent(eventType, message)

    # ---------- construction ----------

    def _apply_app_font(self) -> None:
        """Native type per platform; Chinese falls back to the system CJK font."""
        app = QApplication.instance()
        if app is None:
            return
        font = app.font()
        font.setFamilies(FONT_FAMILIES)
        font.setPointSizeF(9.75)
        app.setFont(font)

    def _build(self):
        self._apply_app_font()
        self.theme = self._load_theme()
        central = GlassBackdrop()
        self.glass_root = central
        central.set_snapshot(self._snapshot)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.title_bar = TitleBar(self)
        self.title_bar.setVisible(sys.platform != "darwin")
        outer.addWidget(self.title_bar)
        self.update_banner = self._build_update_banner()
        outer.addWidget(self.update_banner)
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        body.addWidget(self._build_rail())
        body.addWidget(self._build_sidebar())
        body.addWidget(self._build_workspace(), 1)
        outer.addLayout(body, 1)
        self.setCentralWidget(central)
        status = QStatusBar()
        status.setSizeGripEnabled(False)
        self.setStatusBar(status)
        # 设备通道端口被别人占着时，入站消息/文件全部不可达，但旧版只往 stderr
        # 打一行，用户看到的现象是「设备时有时无」却查不出原因。这里放一个常驻
        # 控件而不是 showMessage 临时消息：每 2.5 s 的「最后更新」和用户的任何
        # 操作都会把临时消息冲掉，而降级状态恰恰需要一直看得见。
        self.port_badge = QLabel("")
        self.port_badge.setObjectName("portBadge")
        self.port_badge.setVisible(False)
        status.addPermanentWidget(self.port_badge)
        self.statusBar().showMessage("正在连接本机服务…")
        self.apply_theme(self.theme)
        # Windows 11 paints Mica/Acrylic behind the window itself. When DWM
        # accepts it, the app stops compositing its own still; otherwise the
        # snapshot fallback above stays active. macOS re-parents Qt's content
        # view, which is only safe once the window is on screen (showEvent).
        self._native_glass = False
        self.glass_root.set_native(False)
        if sys.platform != "darwin":
            self._native_glass = self._apply_system_backdrop()
            self.glass_root.set_native(self._native_glass)
        if self._native_glass:
            # DWM paints the material *behind* the window, so Qt has to stop
            # filling the client area with an opaque palette colour or the
            # blur never shows through. This was the missing half of glass on
            # Windows: the attribute left with an old notification experiment
            # and every pane's alpha then composited over solid grey.
            self.setAutoFillBackground(False)
            # The first stylesheet ran before we knew DWM would own the
            # surface, so it still carried the heavy fallback alphas.
            self._restyle()

    def _build_update_banner(self):
        """A window-wide line for the one update state that needs a decision.

        Not a modal dialog: the app is a chat client, and a check that happens
        on every launch must never block someone from reading a message.
        """
        banner = QFrame()
        banner.setObjectName("updateBanner")
        banner.hide()
        row = QHBoxLayout(banner)
        row.setContentsMargins(18, 8, 14, 8)
        row.setSpacing(10)
        mark = QLabel("↑")
        mark.setObjectName("updateBannerMark")
        self.update_banner_text = QLabel("")
        self.update_banner_text.setObjectName("updateBannerText")
        self.update_banner_action = QPushButton("重启并安装")
        self.update_banner_action.setObjectName("primaryBtn")
        self.update_banner_action.setCursor(Qt.PointingHandCursor)
        self.update_banner_action.clicked.connect(self.install_update)
        dismiss = QPushButton("稍后")
        dismiss.setObjectName("secondaryButton")
        dismiss.setCursor(Qt.PointingHandCursor)
        dismiss.clicked.connect(banner.hide)
        self.update_banner_dismiss = dismiss
        row.addWidget(mark)
        row.addWidget(self.update_banner_text, 1)
        row.addWidget(self.update_banner_action)
        row.addWidget(dismiss)
        return banner

    def _show_update_banner(self, text: str, *, action: bool):
        self.update_banner_text.setText(text)
        self.update_banner_action.setVisible(action)
        self.update_banner_action.setEnabled(action)
        self.update_banner.show()

    def _build_rail(self):
        rail = QFrame()
        rail.setObjectName("rail")
        rail.setFixedWidth(64)
        box = QVBoxLayout(rail)
        box.setContentsMargins(10, 14, 10, 12)
        box.setSpacing(6)
        logo = QLabel()
        logo.setPixmap(logo_pixmap(36))
        box.addWidget(logo, 0, Qt.AlignHCenter)
        box.addSpacing(12)
        self.rail_buttons = []
        # The tooltip doubles as the shortcut hint: the Ctrl+<n> bindings are
        # invisible otherwise, and nobody reads the changelog to find them.
        for number, (name, tip, mode) in enumerate((
            ("devices", "设备会话", "devices"), ("search", "搜索", "search"),
            ("groups", "群组", "groups"), ("transfers", "传输任务", "transfers"),
            ("android", "Android / ADB", "adb"),
            ("settings", "设置与状态", "settings"),
        ), 1):
            tip = f"{tip}（Ctrl+{number}）"
            button = QPushButton()
            button.setObjectName("railButton")
            button.setToolTip(tip)
            button.setAccessibleName(tip)
            button.setCheckable(True)
            button.setCursor(Qt.PointingHandCursor)
            button.setFixedSize(44, 44)
            button.setProperty("iconName", name)
            button.setIcon(icon(name, PALETTES[self.theme]["icon"], 20))
            button.setIconSize(QSize(20, 20))
            button.clicked.connect(lambda _checked=False, m=mode: self.set_mode(m))
            button.setProperty("mode", mode)
            button.toggled.connect(self._refresh_rail_icon)
            self.rail_buttons.append(button)
            box.addWidget(button, 0, Qt.AlignHCenter)
        box.addStretch()
        self.connection_dot = QLabel("●")
        self.connection_dot.setObjectName("connectionDot")
        self.connection_dot.setAlignment(Qt.AlignCenter)
        box.addWidget(self.connection_dot)
        return rail

    def _refresh_rail_icon(self, _checked: bool) -> None:
        colors = PALETTES[self.theme]
        for button in getattr(self, "rail_buttons", []):
            name = button.property("iconName")
            if name:
                button.setIcon(icon(
                    name, colors["accent"] if button.isChecked() else colors["icon"], 20))

    def _sidebar_width(self) -> int:
        return (self.SIDEBAR_NARROW if self.width() < self.NARROW_BELOW
                else self.SIDEBAR_WIDE)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        panel = getattr(self, "sidebar_panel", None)
        if panel is not None:
            width = self._sidebar_width()
            if panel.minimumWidth() != width:
                panel.setFixedWidth(width)

    def _build_sidebar(self):
        panel = QFrame()
        panel.setObjectName("sidebar")
        self.sidebar_panel = panel
        panel.setFixedWidth(self._sidebar_width())
        box = QVBoxLayout(panel)
        box.setContentsMargins(20, 18, 16, 12)
        box.setSpacing(12)
        title_row = QHBoxLayout()
        brand_box = QVBoxLayout()
        brand = QLabel("RelayDesk")
        brand.setObjectName("brand")
        brand_sub = QLabel("局域网设备协作中心")
        brand_sub.setObjectName("brandSub")
        brand_box.addWidget(brand)
        brand_box.addWidget(brand_sub)
        title_row.addLayout(brand_box)
        title_row.addStretch()
        refresh = QPushButton()
        refresh.setObjectName("roundBtn")
        refresh.setToolTip("重新广播并刷新")
        refresh.setAccessibleName("刷新设备列表")
        refresh.setFixedSize(32, 32)
        refresh.setIconSize(QSize(15, 15))
        refresh.setIcon(icon("refresh", PALETTES[self.theme]["icon"], 15))
        refresh.setCursor(Qt.PointingHandCursor)
        refresh.clicked.connect(self.refresh_and_scan)
        add = QPushButton()
        add.setObjectName("roundBtn")
        add.setToolTip("新建群组 / 添加设备")
        add.setAccessibleName("新建群组或添加设备")
        add.setFixedSize(32, 32)
        add.setIconSize(QSize(15, 15))
        add.setIcon(icon("plus", PALETTES[self.theme]["icon"], 15))
        add.setCursor(Qt.PointingHandCursor)
        add.clicked.connect(self.show_add_menu)
        self._round_icon_buttons = [(refresh, "refresh"), (add, "plus")]
        title_row.setSpacing(6)
        title_row.addWidget(refresh)
        title_row.addWidget(add)
        box.addLayout(title_row)
        self.search = QLineEdit()
        self.search.setObjectName("search")
        self.search.setPlaceholderText("搜索设备、群组或消息")
        self.search.textChanged.connect(self.populate_sidebar)
        box.addWidget(self.search)
        self.sidebar_title = QLabel("设备")
        self.sidebar_title.setObjectName("sidebarTitle")
        box.addWidget(self.sidebar_title)
        self.entity_list = QListWidget()
        self.entity_list.setObjectName("entityList")
        self.entity_list.currentItemChanged.connect(self.select_entity)
        # Re-clicking the conversation already open should still take the
        # reader back to the newest message.
        self.entity_list.itemClicked.connect(self._on_entity_clicked)
        self.entity_list.setMouseTracking(True)
        box.addWidget(self.entity_list, 1)
        self.sidebar_footer = QLabel("等待服务状态")
        self.sidebar_footer.setObjectName("muted")
        box.addWidget(self.sidebar_footer)
        return panel

    def _build_workspace(self):
        area = QFrame()
        area.setObjectName("workspace")
        box = QVBoxLayout(area)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(0)
        box.addWidget(self._build_header())
        self.workspace_stack = QStackedWidget()
        self.workspace_stack.addWidget(self._build_empty())
        self.workspace_stack.addWidget(self._build_chat())
        self.workspace_stack.addWidget(self._build_transfers())
        self.workspace_stack.addWidget(self._build_adb())
        self.workspace_stack.addWidget(self._build_settings())
        self.workspace_stack.addWidget(self._build_remote())
        self.workspace_stack.addWidget(self._build_offline())
        box.addWidget(self.workspace_stack, 1)
        return area

    def _build_offline(self):
        page = QWidget()
        page.setObjectName("page")
        box = QVBoxLayout(page)
        box.addStretch()
        logo = QLabel()
        logo.setPixmap(logo_pixmap(88))
        logo.setAlignment(Qt.AlignCenter)
        badge = QFrame()
        badge.setObjectName("haloBadge")
        badge.setFixedSize(124, 124)
        badge_box = QVBoxLayout(badge)
        badge_box.setContentsMargins(0, 0, 0, 0)
        badge_box.addWidget(logo)
        wrap = QHBoxLayout()
        wrap.addStretch()
        wrap.addWidget(badge)
        wrap.addStretch()
        box.addLayout(wrap)
        box.addSpacing(18)
        self.offline_title = QLabel("未连接本机服务")
        self.offline_title.setObjectName("emptyTitle")
        self.offline_title.setAlignment(Qt.AlignCenter)
        box.addWidget(self.offline_title)
        self.offline_detail = QLabel(
            "默认端口 8898 可能被原生 Flix 占用。\n"
            "可一键启动本机服务（设备端口优先 8891，被占时退 18991）。")
        self.offline_detail.setObjectName("emptyNote")
        self.offline_detail.setAlignment(Qt.AlignCenter)
        box.addWidget(self.offline_detail)
        box.addSpacing(18)
        actions = QHBoxLayout()
        self.start_daemon_button = QPushButton("启动本机服务")
        self.start_daemon_button.setObjectName("primaryBtn")
        self.start_daemon_button.setCursor(Qt.PointingHandCursor)
        self.start_daemon_button.clicked.connect(lambda: self.start_local_daemon())
        retry = QPushButton("重试连接")
        retry.setObjectName("secondaryButton")
        retry.setCursor(Qt.PointingHandCursor)
        retry.clicked.connect(self.retry_connection)
        wrap2 = QHBoxLayout()
        wrap2.addStretch()
        wrap2.addWidget(self.start_daemon_button)
        wrap2.addSpacing(10)
        wrap2.addWidget(retry)
        wrap2.addStretch()
        actions.addLayout(wrap2)
        box.addLayout(actions)
        box.addStretch()
        return page

    # 点「启动本机服务」之后，等一个**刚起来**的 daemon 绑定 API 口的窗口。
    # 早先是 30 次同步 discover（每次一整轮预算），界面能僵住几十秒；这里固定
    # 一个秒级窗口，每次探测都带上限，窗口内没等到就交给 _stop_stale_daemons
    # 判定（它会顺带认出本 build 的 daemon 并改为附着）。
    ATTACH_WAIT = 3.0
    ATTACH_PROBE_TIMEOUT = 0.5
    ATTACH_PROBE_BUDGET = 0.8

    def start_local_daemon(self, force: bool = False):
        """Start the background service, preferring the official port 8891.

        The official Flix app sends to the fixed discovery/channel port 8891;
        an instance parked on 18991 can be discovered but cannot receive its
        messages. Fall back to 18991 only when 8891 is already owned.
        """
        force = force or getattr(self, "_force_start", False)
        self._force_start = False
        if getattr(self, "_closing", False):
            return  # 关窗后不许再拉起 daemon（排队信号可能刚好在这时到达）
        import subprocess
        from .config import APP_DIR
        if not force:
            # A daemon launched moments ago may still be binding its API port.
            # Spawning a second one here used to park it on 18991 permanently.
            # 闸门用短窗口（没人在听时就该立刻出局），**身份核对给足**
            # IDENTITY_TIMEOUT：刚起来的 daemon 首次 overview 要跑端口探测
            # （desktop_api 的 6 秒 deadline），拿闸门的窗口去等它会把活着的
            # daemon 判成离线，反而多走一遍「停旧 daemon + 重连」。
            deadline = time.monotonic() + self.ATTACH_WAIT
            while time.monotonic() < deadline:
                if LocalApi.discover(
                        self.api_port, timeout=self.ATTACH_PROBE_TIMEOUT,
                        budget=self.ATTACH_PROBE_BUDGET,
                        identity=LocalApi.IDENTITY_TIMEOUT) is not None:
                    self.retry_connection()
                    return
                time.sleep(0.1)
            if not self._stop_stale_daemons():
                # A daemon from this exact build is already running; attach.
                self.retry_connection()
                return
        log_dir = APP_DIR
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = open(log_dir / "flixd-gui-started.log", "ab")
        # One binary does both jobs: a frozen RelayDesk re-spawns *itself* with
        # `serve` (this is why launch_relaydesk.py routes arguments to the CLI).
        # Older builds needed a sibling flixd.exe, which is how users ended up
        # with a mismatched daemon.
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "serve"]
        else:
            cmd = [sys.executable, "-m", "flixcli.cli", "serve"]
        kwargs = {"stdout": log_file, "stderr": log_file, "close_fds": True}
        if sys.platform == "win32":
            kwargs["creationflags"] = (subprocess.DETACHED_PROCESS
                                       | subprocess.CREATE_NO_WINDOW)
        else:
            kwargs["start_new_session"] = True
        device_port = 8891 if self._port_free(8891) else 18991
        # A stale daemon may still own 18998; start the new build on the next
        # free candidate so discover() can find it instead of colliding.
        api_port = next(
            (p for p in (18998, 19098, 19598, 18997, 18996, 8898)
             if self._port_free(p)), 18998)
        subprocess.Popen(
            cmd + ["--device-port", str(device_port),
                   "--api-port", str(api_port)], **kwargs)
        self.offline_detail.setText(
            f"正在启动本机服务（{device_port}/{api_port}）…几秒后自动重连。")
        self.start_daemon_button.setEnabled(False)
        QTimer.singleShot(3500, self.retry_connection)

    def _stop_stale_daemons(self) -> bool:
        """Terminate daemons from another build before starting this one.

        The daemon holds a single-instance lock and the fixed device port, so a
        pre-upgrade process would both block the new daemon and keep serving
        8891 with the old code. Only runs when the user explicitly starts the
        service. Returns False when a current-build daemon is already running.
        """
        import os
        import signal
        stopped = False
        # 逐个端口串行 + `_request` 默认 30 秒超时：6 个候选端口能把 GUI 线程
        # 按满三分钟。改成一次并发读取、只有一个上限；判定逻辑（谁能停、按
        # 什么顺序停）一字未动。
        overviews = LocalApi.overviews(LocalApi.CANDIDATE_PORTS,
                                       timeout=LocalApi.IDENTITY_TIMEOUT)
        for port in LocalApi.CANDIDATE_PORTS:
            data = overviews.get(port)
            if not isinstance(data, dict):
                continue
            if (data.get("version") == APP_VERSION
                    and data.get("build") == APP_BUILD):
                return False
            pid = (data.get("self") or {}).get("pid")
            if not isinstance(pid, int) or pid <= 1:
                # Builds before the `pid` field cannot name themselves; find
                # the process listening on the API port instead.
                pid = self._pid_on_port(port)
            if isinstance(pid, int) and pid > 1:
                try:
                    os.kill(pid, signal.SIGTERM)
                    stopped = True
                except OSError:
                    pass
        if stopped:
            # Wait specifically for the preferred device port. Breaking on an
            # already-free 18991 let the new daemon start there while 8891 was
            # still being released, and it never moved back.
            for _ in range(40):
                if self._port_free(8891):
                    break
                time.sleep(0.1)
        return True

    def _terminate_api_daemon(self, api_port: int) -> None:
        """Stop the daemon serving one desktop API port (self-heal path)."""
        import signal
        try:
            data = LocalApi(api_port).get("/api/overview")
        except ApiError:
            data = {}
        pid = (data.get("self") or {}).get("pid") if isinstance(data, dict) else None
        if not isinstance(pid, int) or pid <= 1:
            pid = self._pid_on_port(api_port)
        if isinstance(pid, int) and pid > 1:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass

    @staticmethod
    def _pid_on_port(port: int) -> int | None:
        """PID listening on a TCP port, for daemons too old to report `pid`."""
        from .procutil import capture_text

        try:
            if sys.platform == "win32":
                # procutil：netstat 若被卡住，subprocess.run 的超时救不了
                # 「超时后无条件清管道」这一步，GUI 线程会一起挂掉。
                out = capture_text(["netstat", "-ano"], timeout=3.0)
                for line in out.splitlines():
                    parts = line.split()
                    if (len(parts) >= 5 and parts[0] == "TCP"
                            and parts[1].endswith(f":{port}")
                            and parts[3] == "LISTENING"):
                        return int(parts[4])
            else:
                out = capture_text(
                    ["lsof", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"], timeout=3.0)
                pids = [int(x) for x in out.split() if x.isdigit()]
                if pids:
                    return pids[0]
        except (OSError, ValueError):
            return None
        return None

    @staticmethod
    def _port_free(port: int) -> bool:
        import socket
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            probe.bind(("0.0.0.0", port))
            return True
        except OSError:
            return False
        finally:
            probe.close()

    def _heal_device_port(self, self_port: int) -> bool:
        """Move a daemon parked off 8891 back to the official port once."""
        if getattr(self, "_closing", False):
            return  # 关窗后才到的排队结果：不许再弹框/停 daemon/改界面
        # Only the known fallback port is healed. A user who chose a custom
        # --device-port intentionally must not be moved, and test payloads
        # (e.g. an API port in self.port) must not trigger a restart.
        if (self_port != 18991
                or getattr(self, "_port_heal_attempted", False)
                or not self._port_free(8891)):
            return False
        self._port_heal_attempted = True
        self.statusBar().showMessage(
            "8891 已空闲，正在重启本机服务以恢复官方 Flix 互通…", 8000)
        stale_api = int(self.api_port) if self.api_port else 0
        if stale_api:
            self._terminate_api_daemon(stale_api)
        import time
        for _ in range(40):
            if self._port_free(8891) and (not stale_api
                                          or self._port_free(stale_api)):
                break
            time.sleep(0.1)
        self._force_start = True
        self.start_local_daemon()
        return True

    def retry_connection(self):
        """重新发现并附着本机服务。**网络部分全部在 worker 线程里跑。**

        这段以前整个在 GUI 线程上：一次 `discover`（闸门预算 2.5s + 身份窗口
        7s，最坏 9.5s）+ 一次 `/api/overview`（`_request` 默认 30 秒）。慢端口
        或冷 overview 就把界面冻住半分钟，而它恰好是按钮、`QTimer(3500)` 和
        `_discovery_done` 都会走到的常路。现在主线程只负责派发和贴结果。
        """
        if getattr(self, "_closing", False):
            return  # 关窗后不许再起一次探测
        worker = getattr(self, "_retry_worker", None)
        if worker is not None and worker.isRunning():
            return  # 已经有一次在跑，别叠（QTimer 与按钮会同时到）
        worker = ApiThread(lambda: self._probe_local_service(self.api_port))
        self._retry_worker = worker
        worker.result.connect(self._retry_done)
        worker.failed.connect(self._retry_failed)
        worker.start()

    @staticmethod
    def _probe_local_service(first_port: int) -> dict:
        """worker 体：快速筛选 → 一次身份核对 → 取一次业务 overview。

        只做一次身份核对（`discover` 内部就是「闸门 + overview 的 version/build」），
        过了之后才读业务 overview，两个阶段各自有上限。
        """
        found = LocalApi.discover(first_port, budget=LocalApi.PROBE_BUDGET,
                                  identity=LocalApi.IDENTITY_TIMEOUT)
        if found is None:
            return {"found": None, "overview": {}}
        try:
            overview = found.get("/api/overview", timeout=LocalApi.IDENTITY_TIMEOUT)
        except ApiError:
            overview = {}
        return {"found": found, "overview": overview if isinstance(overview, dict) else {}}

    def _retry_done(self, result):
        if getattr(self, "_closing", False):
            return  # 关窗后才到的结果：不许停 daemon、不许改界面
        found = (result or {}).get("found")
        if found is None:
            self.offline_detail.setText("仍未发现 flixcli 服务。确认 flixd 已启动后重试。")
            self.start_daemon_button.setEnabled(True)
            return
        overview = (result or {}).get("overview") or {}
        device_port = 0
        if isinstance(overview, dict):
            device_port = int((overview.get("self") or {}).get("port") or 0)
        # A daemon parked on 18991 while 8891 is free cannot receive official
        # Flix traffic (that client is hard-wired to 8891). Move it back once
        # per GUI session; if 8891 stays busy, keep the working daemon.
        if self._heal_device_port(device_port):
            return
        self.api = found
        self.api_port = found.base.rsplit(":", 1)[-1]
        self.api_port = int(self.api_port)
        self.offline_mode = False
        self.start_daemon_button.setEnabled(True)
        self_port = 0
        if isinstance(overview, dict):
            self_port = int((overview.get("self") or {}).get("port") or 0)
        if self_port and self_port != 8891:
            self.statusBar().showMessage(
                f"设备端口 {self_port}：官方 Flix 互通不可用（8891 被占用）", 10000)
        else:
            self.statusBar().showMessage(f"已连接本机服务 :{self.api_port}")
        self.refresh()

    def _retry_failed(self, detail):
        if getattr(self, "_closing", False):
            return
        self.offline_detail.setText(f"连接本机服务失败：{detail}（可重试）")
        self.start_daemon_button.setEnabled(True)

    def _build_header(self):
        header = QFrame()
        header.setObjectName("sessionHeader")
        header.setFixedHeight(68)
        row = QHBoxLayout(header)
        row.setContentsMargins(24, 8, 20, 8)
        row.setSpacing(12)
        self.session_avatar = Avatar("◉", "relaydesk", 40)
        row.addWidget(self.session_avatar)
        labels = QVBoxLayout()
        self.session_title = QLabel("选择设备或群组")
        self.session_title.setObjectName("sessionTitle")
        self.session_subtitle = QLabel("从左侧列表开始")
        self.session_subtitle.setObjectName("muted")
        labels.addSpacing(2)
        labels.addWidget(self.session_title)
        labels.addWidget(self.session_subtitle)
        row.addLayout(labels)
        row.addStretch()
        self.session_search = QLineEdit()
        self.session_search.setObjectName("sessionSearch")
        self.session_search.setPlaceholderText("在会话中搜索")
        self.session_search.setClearButtonEnabled(True)
        self.session_search.setFixedWidth(208)
        self.session_search.textChanged.connect(lambda _t: self.render_timeline())
        row.addWidget(self.session_search)
        # One sealed container for the icon actions: four loose 1px borders in
        # a row read as clutter, one segmented control reads as a tool bar.
        toolbar = QFrame()
        toolbar.setObjectName("headerToolbar")
        self.header_toolbar = toolbar
        self.header_actions = QHBoxLayout(toolbar)
        self.header_actions.setContentsMargins(3, 3, 3, 3)
        self.header_actions.setSpacing(2)
        row.addWidget(toolbar)
        self._header_icon_buttons = []
        for glyph, tip, fn, icon_name in (
            ("▣", "发送文件", self.choose_files, "file"),
            ("⧉", "发送剪贴板文本", self.send_clipboard, "clipboard"),
            ("⌁", "请求远程观看", self.request_remote, "remote"),
            ("⋯", "更多操作", self.show_more, "more"),
        ):
            button = QPushButton()
            button.setObjectName("headerBtn")
            button.setToolTip(tip)
            button.setAccessibleName(tip)
            button.setFixedSize(32, 32)
            button.setIcon(icon(icon_name, PALETTES[self.theme]["icon"], 16))
            button.setIconSize(QSize(16, 16))
            button.setCursor(Qt.PointingHandCursor)
            button.clicked.connect(fn)
            self._header_icon_buttons.append((button, icon_name))
            self.header_actions.addWidget(button)
        return header

    def _build_empty(self):
        page = QWidget()
        page.setObjectName("page")
        box = QVBoxLayout(page)
        box.addStretch()
        badge = QFrame()
        badge.setObjectName("haloBadge")
        badge.setFixedSize(124, 124)
        badge_box = QVBoxLayout(badge)
        badge_box.setContentsMargins(0, 0, 0, 0)
        halo = QLabel()
        halo.setPixmap(logo_pixmap(88))
        halo.setAlignment(Qt.AlignCenter)
        badge_box.addWidget(halo)
        wrap = QHBoxLayout()
        wrap.addStretch()
        wrap.addWidget(badge)
        wrap.addStretch()
        box.addLayout(wrap)
        box.addSpacing(20)
        title = QLabel("选择一台设备开始协作")
        title.setObjectName("emptyTitle")
        title.setAlignment(Qt.AlignCenter)
        box.addWidget(title)
        note = QLabel("发送文本、图片、文件，或发起经过批准的远程会话")
        note.setObjectName("emptyNote")
        note.setAlignment(Qt.AlignCenter)
        box.addWidget(note)
        box.addStretch()
        return page

    def _build_chat(self):
        page = QWidget()
        page.setObjectName("page")
        box = QVBoxLayout(page)
        box.setContentsMargins(28, 12, 28, 18)
        box.setSpacing(10)
        day_holder = QVBoxLayout()
        self.timeline = QScrollArea()
        self.timeline.setObjectName("timeline")
        self.timeline.setWidgetResizable(True)
        self.timeline_widget = QWidget()
        self.timeline_widget.setObjectName("timelineCanvas")
        self.timeline_layout = QVBoxLayout(self.timeline_widget)
        self.timeline_layout.setContentsMargins(14, 18, 14, 18)
        self.timeline_layout.setSpacing(2)
        self.timeline_layout.addStretch()
        self.timeline.setWidget(self.timeline_widget)
        # Right-clicking the empty space of the transcript still offers copy:
        # the bubbles cover most of it, but the gaps between them do not.
        self.timeline_widget.setContextMenuPolicy(Qt.CustomContextMenu)
        self.timeline_widget.customContextMenuRequested.connect(self._canvas_menu)
        # Ctrl+A/Ctrl+C are useless if the transcript keeps rebuilding under the
        # cursor, so the renderer skips unchanged frames and defers while a
        # selection is live. This is the safety net when nothing has focus.
        copy_all = QAction("复制整个会话", self)
        copy_all.setShortcut("Ctrl+Shift+C")
        copy_all.triggered.connect(self.copy_all_messages)
        self.addAction(copy_all)
        box.addWidget(self.timeline, 1)
        # 收到新消息但用户正在往上翻历史时，不抢滚动，只给这个提示。
        self.new_msg_btn = QPushButton("↓ 有新消息")
        self.new_msg_btn.setObjectName("newMsgPill")
        self.new_msg_btn.setCursor(Qt.PointingHandCursor)
        self.new_msg_btn.hide()
        self.new_msg_btn.clicked.connect(self.jump_to_latest)
        box.addWidget(self.new_msg_btn, 0, Qt.AlignHCenter)
        self.timeline.verticalScrollBar().valueChanged.connect(self._on_timeline_scroll)
        self.timeline.verticalScrollBar().rangeChanged.connect(
            self._on_timeline_range_changed)
        for widget in (self.timeline, self.timeline.viewport(),
                       self.timeline.verticalScrollBar()):
            widget.installEventFilter(self)
        composer = QFrame()
        composer.setObjectName("composer")
        # Kept: apply_theme() re-shades this frame and flips the focus border.
        self.composer_frame = composer
        cbox = QVBoxLayout(composer)
        cbox.setContentsMargins(14, 12, 14, 10)
        self.composer = QTextEdit()
        self.composer.setObjectName("composerEdit")
        self.composer.setPlaceholderText("输入消息，回车发送（Shift+回车换行）")
        self.composer.setMaximumHeight(96)
        self.composer.installEventFilter(self)
        cbox.addWidget(self.composer)
        actions = QHBoxLayout()
        actions.setSpacing(6)
        image = QPushButton()
        image.setObjectName("chipBtn")
        image.setToolTip("发送图片")
        image.setAccessibleName("发送图片")
        image.setFixedSize(36, 36)
        image.setIcon(icon("image", PALETTES[self.theme]["icon"], 16))
        image.setIconSize(QSize(16, 16))
        image.setCursor(Qt.PointingHandCursor)
        image.clicked.connect(lambda: self.choose_files(images_only=True))
        file_button = QPushButton()
        file_button.setObjectName("chipBtn")
        file_button.setToolTip("发送文件")
        file_button.setAccessibleName("发送文件")
        file_button.setFixedSize(36, 36)
        file_button.setIcon(icon("file", PALETTES[self.theme]["icon"], 16))
        file_button.setIconSize(QSize(16, 16))
        file_button.setCursor(Qt.PointingHandCursor)
        file_button.clicked.connect(self.choose_files)
        actions.addWidget(image)
        actions.addWidget(file_button)
        self._chip_icon_buttons = [(image, "image"), (file_button, "file")]
        self.composer_hint = QLabel("消息经本机服务发送")
        self.composer_hint.setObjectName("muted")
        actions.addSpacing(6)
        actions.addWidget(self.composer_hint)
        actions.addStretch()
        self.send_button = QPushButton(" 发送")
        self.send_button.setObjectName("sendButton")
        self.send_button.setIcon(icon("send", PALETTES[self.theme]["on_accent"], 15))
        self.send_button.setIconSize(QSize(15, 15))
        self.send_button.setCursor(Qt.PointingHandCursor)
        self.send_button.clicked.connect(self.send_message)
        actions.addWidget(self.send_button)
        cbox.addLayout(actions)
        box.addWidget(composer)
        return page

    def _build_transfers(self):
        page = QWidget(); page.setObjectName("page")
        box = QVBoxLayout(page); box.setContentsMargins(28, 24, 28, 24)
        title = QLabel("传输任务"); title.setObjectName("pageTitle"); box.addWidget(title)
        note = QLabel("文件气泡与落盘状态由 flixd 统一记录")
        note.setObjectName("muted"); box.addWidget(note); box.addSpacing(8)
        self.transfer_list = QListWidget(); self.transfer_list.setObjectName("contentList")
        box.addWidget(self.transfer_list, 1)
        return page

    def _build_adb(self):
        page = QWidget(); page.setObjectName("page")
        box = QVBoxLayout(page); box.setContentsMargins(28, 24, 28, 24)
        title = QLabel("Android / ADB"); title.setObjectName("pageTitle"); box.addWidget(title)
        note = QLabel("USB / 无线序列号与授权状态；文件操作要求显式目标。")
        note.setObjectName("muted"); box.addWidget(note); box.addSpacing(8)
        row = QHBoxLayout()
        qr_button = QPushButton("显示连接二维码")
        qr_button.setObjectName("secondaryButton")
        qr_button.setCursor(Qt.PointingHandCursor)
        qr_button.setToolTip("手机 RelayDesk 扫码：一次完成配对与模型配置")
        qr_button.clicked.connect(self.show_connect_qr)
        row.addWidget(qr_button)
        wireless = QPushButton("一键无线连接")
        wireless.setObjectName("primaryBtn")
        wireless.setCursor(Qt.PointingHandCursor)
        wireless.setToolTip("自动发现手机无线调试端口，经回环中继连接（无需扫码）")
        wireless.clicked.connect(self.wireless_adb_connect)
        row.addWidget(wireless)
        pair_qr = QPushButton("扫码配对（ADB）")
        pair_qr.setObjectName("secondaryButton")
        pair_qr.setCursor(Qt.PointingHandCursor)
        pair_qr.setToolTip("显示官方 ADB 配对二维码，手机无线调试扫码后自动配对")
        pair_qr.clicked.connect(self.adb_pair_qr)
        row.addWidget(pair_qr)
        row.addStretch()
        box.addLayout(row)
        self.adb_list = QListWidget(); self.adb_list.setObjectName("contentList")
        box.addWidget(self.adb_list, 1)
        return page

    def _build_settings(self):
        page = QWidget(); page.setObjectName("page")
        box = QVBoxLayout(page); box.setContentsMargins(28, 24, 28, 24)
        title = QLabel("设置与状态"); title.setObjectName("pageTitle"); box.addWidget(title)
        box.addSpacing(6)
        card = QFrame(); card.setObjectName("settingsCard")
        card.setMaximumWidth(760)
        self.settings_card = card
        card_box = QVBoxLayout(card); card_box.setContentsMargins(20, 18, 20, 18)
        self.settings_text = QLabel("等待服务配置")
        self.settings_text.setObjectName("settingsText")
        self.settings_text.setWordWrap(True)
        card_box.addWidget(self.settings_text)
        card_box.addSpacing(12)
        row = QHBoxLayout()
        self.copy_button = QPushButton("复制本机信息")
        self.copy_button.setObjectName("secondaryButton")
        self.copy_button.setCursor(Qt.PointingHandCursor)
        self.copy_button.clicked.connect(self.copy_settings_info)
        self.open_dir_button = QPushButton("打开下载目录")
        self.open_dir_button.setObjectName("secondaryButton")
        self.open_dir_button.setCursor(Qt.PointingHandCursor)
        self.open_dir_button.clicked.connect(self.open_save_dir)
        # 配对 ≠ 授权：设备管理（谁能远程命令 / 看屏幕 / 控制）也要能从设置页进。
        self.trust_button = QPushButton("设备授权…")
        self.trust_button.setObjectName("secondaryButton")
        self.trust_button.setToolTip(
            "逐台查看已配对设备的密钥来源（强/弱/无）与当前能力，"
            "并授予远程命令、查看屏幕、远程控制")
        self.trust_button.setCursor(Qt.PointingHandCursor)
        self.trust_button.clicked.connect(lambda: self.device_trust_dialog())
        self.theme_button = QPushButton()
        self.theme_button.setObjectName("secondaryButton")
        self.theme_button.setCursor(Qt.PointingHandCursor)
        self.theme_button.clicked.connect(self.toggle_theme)
        row.addWidget(self.copy_button)
        row.addWidget(self.open_dir_button)
        row.addWidget(self.trust_button)
        row.addWidget(self.theme_button)
        row.addStretch()
        card_box.addLayout(row)
        self.glass_check = QCheckBox("毛玻璃窗口材质：模糊窗口后面的桌面")
        self.glass_check.setChecked(bool(self.glass))
        self.glass_check.toggled.connect(self.set_glass)
        card_box.addWidget(self.glass_check)
        self.motion_check = QCheckBox("界面动效：分区切换时淡入")
        self.motion_check.setChecked(bool(self.animations))
        self.motion_check.toggled.connect(self.set_animations)
        card_box.addWidget(self.motion_check)
        self.notify_check = QCheckBox("桌面提醒：收到新消息时弹出提示")
        self.notify_check.setChecked(self._load_prefs().get("notify", True) is not False)
        self.notify_check.toggled.connect(self._toggle_notify)
        card_box.addWidget(self.notify_check)
        self.auto_update_check = QCheckBox("启动时自动检查更新（发现新版会在后台下载）")
        self.auto_update_check.setChecked(
            self._load_prefs().get("auto_update", True) is not False)
        self.auto_update_check.toggled.connect(
            lambda on: self._save_prefs(auto_update=bool(on)))
        card_box.addWidget(self.auto_update_check)
        # Auto-connect: discovery -> pairing with no prompt. Identity is still
        # proven by ping_v2 at the source address before either side pairs.
        self.auto_connect_check = QCheckBox(
            "自动连接：发现同网段新设备就直接配对，不再弹确认")
        self.auto_connect_check.setChecked(self._auto_connect_on())
        self.auto_connect_check.toggled.connect(self.set_auto_connect)
        card_box.addWidget(self.auto_connect_check)

        # Phone model sharing: one Anthropic endpoint on the LAN, forwarded to
        # the local cc-switch proxy. The token is the only secret we hold.
        card_box.addSpacing(10)
        self.model_check = QCheckBox("模型共享：让手机用局域网地址访问本机模型")
        self.model_check.setChecked(self._model_cfg().get("enabled") is True)
        self.model_check.toggled.connect(self.toggle_model_gateway)
        card_box.addWidget(self.model_check)
        self.model_status = QLabel("")
        self.model_status.setObjectName("muted")
        self.model_status.setWordWrap(True)
        # A long Chinese status line has no spaces to break on; without this
        # the label's minimum width widens the whole stack and squeezes the
        # transcript.
        self.model_status.setSizePolicy(QSizePolicy.Ignored,
                                        QSizePolicy.Preferred)
        self.model_status.setMinimumWidth(0)
        card_box.addWidget(self.model_status)
        upstream_row = QHBoxLayout()
        upstream_label = QLabel("上游")
        self.model_upstream = QLineEdit(self._model_cfg().get("upstream", ""))
        self.model_upstream.setPlaceholderText("http://127.0.0.1:15721")
        self.model_upstream.setClearButtonEnabled(True)
        self.model_upstream_save = QPushButton("保存上游")
        self.model_upstream_save.setObjectName("secondaryButton")
        self.model_upstream_save.setCursor(Qt.PointingHandCursor)
        self.model_upstream_save.clicked.connect(self.save_model_upstream)
        upstream_row.addWidget(upstream_label)
        upstream_row.addWidget(self.model_upstream, 1)
        upstream_row.addWidget(self.model_upstream_save)
        card_box.addLayout(upstream_row)
        # 级联：把上游指向局域网里另一台有 VPN 的 RelayDesk。
        # 这个能力一直只存在于 CLI（--allow-remote-upstream），用户在面板里
        # 填局域网地址只会看到「请用 CLI」的报错 —— 核心功能在 GUI 里配不了。
        self.model_allow_remote = QCheckBox(
            "允许上游指向局域网内另一台 RelayDesk（级联中继）")
        self.model_allow_remote.setToolTip(
            "本机没有 VPN / cc-switch 时用：把上游填成那台机器的网关地址"
            "（如 http://192.168.1.10:18993），由它代为访问模型。"
            "仅在你信任该局域网时开启。")
        self.model_allow_remote.setChecked(
            bool(self._model_cfg().get("allow_remote_upstream")))
        self.model_allow_remote.toggled.connect(self.toggle_model_remote_upstream)
        card_box.addWidget(self.model_allow_remote)
        model_row = QHBoxLayout()
        self.model_copy_button = QPushButton("复制手机配置")
        self.model_copy_button.setObjectName("secondaryButton")
        self.model_copy_button.setCursor(Qt.PointingHandCursor)
        self.model_copy_button.clicked.connect(self.copy_model_config)
        self.model_qr_button = QPushButton("显示连接二维码")
        self.model_qr_button.setObjectName("secondaryButton")
        self.model_qr_button.setToolTip("手机 RelayDesk 扫码：一次完成配对与模型配置")
        self.model_qr_button.setCursor(Qt.PointingHandCursor)
        self.model_qr_button.clicked.connect(self.show_model_qr)
        self.model_page_button = QPushButton("打开自检页")
        self.model_page_button.setObjectName("secondaryButton")
        self.model_page_button.setToolTip(
            "在本机浏览器打开手机自检页：显示该手机能用的地址、实时模型列表，"
            "并可一键发送测试（Anthropic / OpenAI 两种协议）")
        self.model_page_button.setCursor(Qt.PointingHandCursor)
        self.model_page_button.clicked.connect(self.open_model_page)
        self.model_token_button = QPushButton("重置令牌")
        self.model_token_button.setObjectName("secondaryButton")
        self.model_token_button.setCursor(Qt.PointingHandCursor)
        self.model_token_button.clicked.connect(self.reset_model_token)
        model_row.addWidget(self.model_copy_button)
        model_row.addWidget(self.model_qr_button)
        model_row.addWidget(self.model_page_button)
        model_row.addWidget(self.model_token_button)
        model_row.addStretch()
        card_box.addLayout(model_row)
        self._refresh_model_status(live=False)

        hint = QLabel("主题、材质和动效立即应用到整个窗口，下次启动沿用")
        hint.setObjectName("muted")
        card_box.addWidget(hint)

        # The updater ships as a CLI subcommand; without this the only way to
        # install a release is a terminal, which the windowed build cannot even
        # open. Same binary, same verified download path.
        card_box.addSpacing(10)
        update_row = QHBoxLayout()
        self.version_label = QLabel(f"客户端版本 {APP_VERSION}")
        self.version_label.setObjectName("muted")
        update_row.addWidget(self.version_label)
        update_row.addSpacing(10)
        self.check_update_button = QPushButton("检查更新")
        self.check_update_button.setObjectName("secondaryButton")
        self.check_update_button.setCursor(Qt.PointingHandCursor)
        self.check_update_button.clicked.connect(
            lambda: self.check_updates(silent=False))
        self.update_now_button = QPushButton("立即更新并重启")
        self.update_now_button.setObjectName("primaryBtn")
        self.update_now_button.setCursor(Qt.PointingHandCursor)
        self.update_now_button.hide()
        self.update_now_button.clicked.connect(self.install_update)
        update_row.addWidget(self.check_update_button)
        update_row.addWidget(self.update_now_button)
        update_row.addStretch()
        card_box.addLayout(update_row)
        self.update_hint = QLabel("更新会校验 sha256，安装失败会自动回滚")
        self.update_hint.setObjectName("muted")
        card_box.addWidget(self.update_hint)
        box.addWidget(card)
        box.addStretch()
        self._sync_theme_button()
        self._sync_glass_button()
        self._sync_animation_button()
        # The card list outgrew a small window; scroll it so the stack's
        # minimum height stays driven by the chat page, not by settings.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setObjectName("settingsScroll")
        scroll.setWidget(page)
        return scroll

    # -- model gateway (phone sharing) --------------------------------------
    def _model_store(self):
        """The gateway's own Store: one source of truth for its config.

        The GUI keeps window preferences in ~/.relaydesk_gui.json, but the
        gateway runs as `flix models start` or inside the daemon and reads
        `%APPDATA%/flixcli/shared_preferences.json`. Writing the gateway config
        into the GUI file minted a second token that never reached the running
        process, so the phone got 401 with a token the UI showed as valid.
        """
        from .config import Store
        return Store()

    def _model_cfg(self) -> dict:
        from .model_gateway import load_config
        with self._model_store() as store:
            return load_config(store)

    def _refresh_model_status(self, live: bool = True):
        from .model_gateway import phone_urls_named, port_open
        running_thread = getattr(self, "_model_stats_thread", None)
        if live and running_thread is not None and running_thread.isRunning():
            # Replacing a running QThread drops its last Python reference and
            # Qt aborts at teardown ("destroyed while still running").
            return
        cfg = self._model_cfg()
        token = cfg.get("token") or "（未生成，开启后生成）"
        named = phone_urls_named(cfg["port"])
        primary = named[0] if named else {
            "url": "没有手机可访问的局域网地址", "interface": ""}
        urls = primary["url"]
        if primary.get("interface"):
            urls += f"（{primary['interface']}）"
        if len(named) > 1:
            urls += f" 等 {len(named)} 个地址"
        # 先看用户开没开，再看端口有没有人听 —— 顺序反了会出现「未开启却显示运行中」：
        # port_open() 只证明那个端口有进程在听，不代表是本安装的网关。
        enabled = bool(cfg.get("enabled"))
        port_busy = bool(live and port_open(cfg["port"]))
        if not enabled:
            state = ("未开启（端口被别的实例占用）" if port_busy else "未开启")
        elif port_busy:
            state = "运行中"
        else:
            state = "已开启但未运行（重启本机服务或再点一次开关）"
        # 令牌不能明文挂在面板上：这个软件本身就是拿来共享屏幕的，
        # 面板一旦出现在共享画面里，等于把网关凭据直接给了看的人。
        # 手机端 App 早就做了同样的掩码，两边保持一致。
        # 要完整值请用「复制手机配置」或「显示连接二维码」。
        shown = (token if token.startswith("（")
                 else _mask_token(token))
        self.model_status.setText(f"{state}｜{urls}｜令牌 {shown}")
        self.model_status.setToolTip(
            "完整令牌请用「复制手机配置」或「显示连接二维码」获取；"
            "面板只显示首尾，避免共享屏幕时泄露。")
        if enabled and port_busy:
            self._fetch_model_stats(cfg["port"], cfg["token"])

    def _fetch_model_stats(self, port: int, token: str):
        """Pull /health off the GUI thread; the numbers land in the same label."""
        from .model_gateway import probe

        def done(live: dict) -> None:
            stats = live.get("stats") or {}
            if not stats:
                return
            mins = int(stats.get("uptime", 0)) // 60
            upstream_ok = live.get("upstream_ok")
            upstream = ("上游正常" if upstream_ok
                        else ("上游不可达" if upstream_ok is False
                              else "上游未探测"))
            if live.get("models"):
                upstream += f"（{live['models']} 个模型）"
            # 只把**直连**路由不通当成本机故障来说；中继不通是对端的事，
            # 而且网关已把那些模型从列表隐藏了。这和 `flix models doctor` 的
            # 严重度口径一致 —— 面板若照抄「不通路由 N 条」，会让人以为本机坏了。
            routes = live.get("routes") or {}
            dead_direct = [model_id for model_id, row in routes.items()
                           if not row.get("ok", True)
                           and model_id.count("--") <= 1]
            dead_relay = [model_id for model_id, row in routes.items()
                          if not row.get("ok", True)
                          and model_id.count("--") > 1]
            if dead_direct:
                upstream += f"｜直连路由不通 {len(dead_direct)} 条"
            prefixes = live.get("relay_prefixes") or {}
            if prefixes:
                upstream += (f"｜对端中继 {len(prefixes)} 个前缀暂不可用"
                             "（相关模型已隐藏）")
            elif dead_relay:
                upstream += f"｜对端中继路由不通 {len(dead_relay)} 条"
            no = "\n请求 "
            self.model_status.setText(
                self.model_status.text() + no +
                f"{stats.get('requests', 0)}（成功 {stats.get('ok', 0)}，"
                f"失败 {stats.get('failed', 0)}，拒绝 {stats.get('rejected', 0)}，"
                f"超限 {stats.get('too_large', 0)}）"
                f"｜进行中 {stats.get('active', 0)}｜{upstream}"
                f"｜已运行 {mins} 分钟")
            # Last unexplained failure, if the last call left one behind.
            if live.get("last_error") and stats.get("failed"):
                self.model_status.setText(
                    self.model_status.text() + f"\n最近错误：{live['last_error']}")

        thread = ApiThread(lambda: probe(port, token, timeout=2.0))
        thread.result.connect(done)
        thread.failed.connect(lambda _msg: None)
        self._model_stats_thread = thread
        thread.start()

    def save_model_upstream(self):
        from .model_gateway import save_config
        raw = self.model_upstream.text().strip()
        try:
            with self._model_store() as store:
                cfg = save_config(
                    store, upstream=raw,
                    allow_remote_upstream=self.model_allow_remote.isChecked())
        except ValueError as exc:
            self.model_status.setText(str(exc))
            return
        self.model_upstream.setText(cfg["upstream"])
        if cfg.get("enabled"):
            # A live gateway keeps the old target until it is restarted.
            self._stop_model_gateway()
            self._spawn_model_gateway()
        self._refresh_model_status()
        QTimer.singleShot(1500, self._refresh_model_status)

    def toggle_model_remote_upstream(self, on: bool):
        """级联开关单独保存：用户可能先勾选再去填上游地址。"""
        from .model_gateway import save_config
        try:
            with self._model_store() as store:
                save_config(store, allow_remote_upstream=bool(on))
        except ValueError as exc:  # pragma: no cover - 开关本身不会校验失败
            self.model_status.setText(str(exc))
            return
        if on:
            self.model_status.setText(
                "已允许级联：把上游填成另一台 RelayDesk 的网关地址后点「保存上游」")

    def auto_start_model_gateway(self):
        """Bring an enabled gateway back on boot instead of waiting for a click."""
        from .model_gateway import port_open
        cfg = self._model_cfg()
        if cfg.get("enabled") and not port_open(cfg["port"]):
            self._spawn_model_gateway()
        self._refresh_model_status()

    def toggle_model_gateway(self, on: bool):
        from .model_gateway import save_config
        with self._model_store() as store:
            save_config(store, enabled=bool(on))
        if on:
            self._spawn_model_gateway()
        else:
            self._stop_model_gateway()
        self._refresh_model_status()
        QTimer.singleShot(1500, self._refresh_model_status)

    def _spawn_model_gateway(self):
        import subprocess
        from .config import APP_DIR
        from .model_gateway import port_open
        cfg = self._model_cfg()
        if port_open(cfg["port"]):
            return  # already served by the daemon or a previous spawn
        APP_DIR.mkdir(parents=True, exist_ok=True)
        log_file = open(APP_DIR / "model-gateway.log", "ab")
        kwargs = {"stdout": log_file, "stderr": log_file, "close_fds": True}
        if sys.platform == "win32":
            kwargs["creationflags"] = (subprocess.DETACHED_PROCESS
                                       | subprocess.CREATE_NO_WINDOW)
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen(cli_command(["models", "start"]), **kwargs)

    def _stop_model_gateway(self):
        """Stop by port, not by remembered PID (PIDs get reused)."""
        from .model_gateway import stop_gateway
        cfg = self._model_cfg()
        result = stop_gateway(cfg["port"])
        if result.get("daemon_hosted"):
            self.model_status.setText(
                "共享已关闭；网关由本机服务托管，重启本机服务（或开关一次）后停止监听")
        elif result.get("refused"):
            self.model_status.setText(
                f"端口 {cfg['port']} 被其他程序占用，未终止："
                f"{result['refused']}")

    def copy_model_config(self):
        """Copy a paste-ready block for the phone.

        The model list comes from the live catalog: the old hardcoded
        claude-* names stopped resolving once the stack was re-routed, and a
        phone told to use them answered 503. Short names are what a person
        types, full ids are what the wire needs, so both stay available.
        """
        from .model_gateway import cached_models, phone_urls
        cfg = self._model_cfg()
        urls = phone_urls(cfg["port"])
        if not urls:
            self.model_status.setText("没有可供手机访问的局域网地址")
            return
        url = urls[0]
        try:
            with self._model_store() as store:
                rows = cached_models(store)
        except Exception:  # noqa: BLE001 - copying must work even if store breaks
            rows = []
        if rows:
            self._copy_model_text(url, cfg["token"], rows)
            return
        # Cache cold (first use this process): fetch off the UI thread.
        self.model_status.setText("正在读取上游模型列表…")

        def work():
            from .model_gateway import models_list
            with self._model_store() as store:
                return models_list(store)

        thread = ApiThread(work)
        thread.result.connect(
            lambda got: self._copy_model_text(url, cfg["token"], got or []))
        thread.failed.connect(
            lambda _msg: self._copy_model_text(url, cfg["token"], []))
        self._model_copy_thread = thread
        thread.start()

    def _copy_model_text(self, url: str, token: str, rows: list) -> None:
        if getattr(self, "_closing", False):
            return  # 关窗后才到的排队结果：不许再弹框/停 daemon/改界面
        lines = ["协议：Anthropic Messages，或 OpenAI（只支持 OpenAI 的客户端选它，"
                 "Base URL 填同一个地址）",
                 f"Base URL：{url}",
                 f"API Key：{token}"]
        if rows:
            lines.append(f"模型（短名可直接填，共 {len(rows)} 个）：")
            for row in rows[:8]:
                lines.append(f"  {row['short']}")
            if len(rows) > 8:
                lines.append("  ……其余见桌面端「模型共享」或 flix models list")
        else:
            lines.append("模型：上游暂无列表；手机打开自检页可看到实时列表")
        QApplication.clipboard().setText("\n".join(lines))
        self.model_status.setText(
            f"手机配置已复制（含 {len(rows)} 个模型）" if rows
            else "手机配置已复制；上游暂无模型列表，可在自检页刷新")

    def reset_model_token(self):
        from .model_gateway import load_config, port_open, reset_token
        with self._model_store() as store:
            load_config(store)      # make sure a config exists before rotating
            reset_token(store)
        cfg = self._model_cfg()
        if port_open(cfg["port"]):
            # The running process keeps the old token in memory.
            self._stop_model_gateway()
            self._spawn_model_gateway()
            QTimer.singleShot(1500, self._refresh_model_status)
        self._refresh_model_status(live=False)
        self.model_status.setText("令牌已重置并重启网关，手机端需重新填写新令牌")

    def show_model_qr(self):
        """One QR for both jobs.

        This used to encode only the usage-card URL, which the phone app reads
        as "not a pairing code". The unified connect code pairs the device and
        carries the model endpoint at the same time; the plain URL is still
        available through "复制手机配置".
        """
        self.show_connect_qr()

    def open_model_page(self):
        """Open the self-test page in the local browser.

        Same page the phone gets: live model list, both protocols, and a real
        request, which makes "网关照常吗" a two-second check without a phone.
        """
        from .model_gateway import port_open
        cfg = self._model_cfg()
        if not port_open(cfg["port"]):
            self.model_status.setText("网关未运行：先开启「模型共享」再试")
            return
        url = f"http://127.0.0.1:{cfg['port']}/?token={cfg['token']}"
        QDesktopServices.openUrl(QUrl(url))
        self.model_status.setText("已在本机浏览器打开自检页（手机上把地址换成局域网 IP 即可）")

    # The switch has to live where the daemon reads it: the GUI keeps window
    # preferences in ~/.relaydesk_gui.json, while Store.auto_connect_enabled()
    # reads %APPDATA%/flixcli/shared_preferences.json. Writing the GUI file
    # left the daemon auto-pairing after the user turned it off.
    def _auto_connect_on(self) -> bool:
        try:
            with self._model_store() as store:
                return store.auto_connect_enabled()
        except Exception:  # noqa: BLE001 - a broken store must not blow up the UI
            return True

    def _device_auto_connect_on(self, fingerprint: str) -> bool:
        try:
            with self._model_store() as store:
                return store.auto_connect_enabled(fingerprint)
        except Exception:  # noqa: BLE001
            return True

    def set_device_auto_connect(self, fingerprint: str, on: bool):
        try:
            with self._model_store() as store:
                store.set_auto_connect(bool(on), fingerprint)
        except Exception as error:  # noqa: BLE001
            self.statusBar().showMessage(f"保存失败：{error}", 6000)
            return
        self.statusBar().showMessage(
            "这台设备自动连接已" + ("开启" if on else "关闭"), 4000)

    def set_auto_connect(self, on: bool):
        try:
            with self._model_store() as store:
                store.set_auto_connect(bool(on))
        except Exception as error:  # noqa: BLE001
            self.statusBar().showMessage(f"保存失败：{error}", 6000)
            return
        # Paired and discovered devices only get another look on the next
        # discovery event; nudge the daemon so a fresh switch takes effect now.
        self.refresh()

    def _load_prefs(self) -> dict:
        try:
            data = json.loads(PREFS_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_prefs(self, **changes):
        data = self._load_prefs()
        data.update(changes)
        try:
            PREFS_FILE.write_text(json.dumps(data), encoding="utf-8")
            # Same credential rule as the store: owner-only.
            PREFS_FILE.chmod(0o600)
        except OSError:
            pass

    def _load_theme(self) -> str:
        return "light" if self._load_prefs().get("theme") == "light" else "dark"

    def apply_theme(self, theme: str):
        self.theme = "light" if theme == "light" else "dark"
        self._restyle()
        self._save_prefs(theme=self.theme)

    def _restyle(self):
        self.setStyleSheet(styles_for(self.theme, self._glass_visible(),
                                      getattr(self, "_native_glass", False)))
        # Widgets the sheet does not reach (menus, scroll viewports, dialogs)
        # follow the palette, so flip it too or they keep the old theme.
        app = QApplication.instance()
        if app is not None:
            app.setPalette(palette_for(self.theme))
        # Stylesheet changes do not always repaint already-shown pages: the
        # stacked workspace keeps its old background until something touches it.
        for widget in self.findChildren(QWidget):
            widget.style().unpolish(widget)
            widget.style().polish(widget)
            # QListWidget/QListView override update(index); call the base one.
            QWidget.update(widget)
        self._refresh_icons()
        self._apply_surfaces()
        self._sync_theme_button()
        self._sync_glass()
        self._sync_glass_button()
        self._sync_animation_button()
        self.update()
        self.repaint()

    # ---------- material and motion preferences ----------

    def _load_glass(self) -> bool:
        saved = self._load_prefs().get("glass")
        if isinstance(saved, bool):
            return saved
        # Windows (DWM Mica/Acrylic) and macOS (NSVisualEffectView) can both
        # blur for real; elsewhere the snapshot fallback is not worth showing
        # by default. HIG accessibility: respect "Reduce transparency" when the
        # user has not chosen yet.
        return (sys.platform in ("win32", "darwin")
                and system_transparency_enabled()
                and not system_contrast_enabled())

    def _glass_visible(self) -> bool:
        root = getattr(self, "glass_root", None)
        if root is None or not self.glass or system_contrast_enabled():
            return False
        # The desktop still is only needed by the painted fallback. macOS draws
        # a live NSVisualEffectView instead, so it needs no snapshot.
        return root.has_source() or sys.platform in ("win32", "darwin")

    def set_glass(self, enabled: bool):
        self.glass = bool(enabled)
        self._restyle()
        self._save_prefs(glass=self.glass)

    def _load_animations(self) -> bool:
        saved = self._load_prefs().get("animations")
        if isinstance(saved, bool):
            return saved
        return system_motion_enabled()

    def set_animations(self, enabled: bool):
        self.animations = bool(enabled)
        if not self.animations:
            self._finish_page_fade()
        self._sync_animation_button()
        self._save_prefs(animations=self.animations)

    def _finish_page_fade(self) -> None:
        anim = getattr(self, "_page_fade", None)
        if anim is not None:
            anim.stop()
            self._page_fade = None
        stack = getattr(self, "workspace_stack", None)
        if stack is None:
            return
        for index in range(stack.count()):
            page = stack.widget(index)
            if page is not None and page.graphicsEffect() is not None:
                page.setGraphicsEffect(None)

    def _switch_workspace(self, index: int, *, animate: bool = True) -> None:
        """Cross-fade the new page in; section switches only.

        HIG Motion asks for brief, purposeful feedback and warns against
        animating frequent interactions, so conversation switches stay
        instant and this fade runs only when the rail changes a section.
        """
        stack = self.workspace_stack
        if stack.currentIndex() == index:
            return
        if index == self.PAGE_INDEX.get("settings"):
            self._refresh_model_status()
        if not animate or not self.animations or not self.isVisible():
            self._finish_page_fade()
            stack.setCurrentIndex(index)
            return
        self._finish_page_fade()
        stack.setCurrentIndex(index)
        page = stack.currentWidget()
        if page is None:
            return
        effect = QGraphicsOpacityEffect(page)
        effect.setOpacity(0.0)
        page.setGraphicsEffect(effect)
        anim = QPropertyAnimation(effect, b"opacity", self)
        anim.setDuration(170)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setEasingCurve(QEasingCurve.OutCubic)

        def done():
            page.setGraphicsEffect(None)
            if self._page_fade is anim:
                self._page_fade = None
            anim.deleteLater()

        anim.finished.connect(done)
        self._page_fade = anim
        anim.start()

    def _sync_glass(self) -> None:
        root = getattr(self, "glass_root", None)
        if root is None:
            return
        colors = PALETTES[self.theme]
        alpha = 40 if self.theme == "dark" else 52
        root.set_material(QColor(colors["bg"]), alpha, self._glass_visible())
        # Toggling the checkbox must switch DWM between Acrylic and none too,
        # otherwise the window keeps a live blur the user just turned off.
        if getattr(self, "_native_glass", False):
            self._apply_system_backdrop()

    def _sync_glass_button(self):
        check = getattr(self, "glass_check", None)
        if check is None:
            return
        blocked = system_contrast_enabled()
        effective = bool(self.glass) and not blocked
        check.blockSignals(True)
        check.setChecked(effective)
        check.blockSignals(False)
        check.setEnabled(not blocked)
        check.setToolTip("系统已开启高对比度，窗口使用标准材质" if blocked
                         else "模糊窗口后面的桌面")

    def _sync_animation_button(self):
        check = getattr(self, "motion_check", None)
        if check is None:
            return
        check.blockSignals(True)
        check.setChecked(bool(self.animations))
        check.blockSignals(False)

    def _sync_contrast_state(self) -> None:
        """Follow the Windows high-contrast switch while the app is running."""
        now = system_contrast_enabled()
        if now != getattr(self, "_high_contrast", None):
            self._high_contrast = now
            self._restyle()

    def _apply_surfaces(self) -> None:
        """Re-shade the raised surfaces for the active theme.

        Elevation is a QGraphicsEffect, not a stylesheet property, so a theme
        flip has to rebuild it: light mode wants a soft warm grey, dark mode a
        deeper black at a higher alpha.
        """
        for widget, blur, dy in ((getattr(self, "composer_frame", None), 24, 7),
                                 (getattr(self, "settings_card", None), 18, 4)):
            if widget is not None:
                apply_shadow(widget, blur=blur, dy=dy, theme=self.theme)

    def _refresh_icons(self) -> None:
        """Icons are baked pixmaps: redraw them from the active palette."""
        colors = PALETTES[self.theme]
        self._refresh_rail_icon(False)
        for button, name in getattr(self, "_header_icon_buttons", []):
            button.setIcon(icon(name, colors["icon"], 17))
        for button, name in getattr(self, "_chip_icon_buttons", []):
            button.setIcon(icon(name, colors["icon"], 16))
        for button, name in getattr(self, "_round_icon_buttons", []):
            button.setIcon(icon(name, colors["icon"], 15))
        send = getattr(self, "send_button", None)
        if send is not None:
            send.setIcon(icon("send", colors["on_accent"], 15))
        title = getattr(self, "title_bar", None)
        if title is not None:
            title.refresh_icons(colors["muted"])
        # File bubbles bake their glyph when mounted. Recolouring just those
        # labels beats rebuilding the transcript, which would fight the scroll
        # anchoring for a purely cosmetic change.
        for row in getattr(self, "_timeline_rows", {}).values():
            for glyph in row.findChildren(QLabel, "fileGlyph"):
                glyph.setPixmap(icon("file", colors["icon"], 16).pixmap(16, 16))

    def copy_settings_info(self):
        QApplication.clipboard().setText(self.settings_text.text())

    @staticmethod
    def default_save_dir() -> str:
        """Path.home() is a shim on this machine, so ask Windows first."""
        profile = os.environ.get("USERPROFILE") or str(Path.home())
        downloads = Path(profile) / "Downloads"
        if downloads.is_dir():
            return str(downloads)
        return profile if Path(profile).is_dir() else ""

    @staticmethod
    def _open_local(target: str) -> None:
        """Open a file or folder with the OS default app on every platform."""
        if sys.platform == "win32":
            os.startfile(target)
        else:
            QDesktopServices.openUrl(QUrl.fromLocalFile(target))

    def open_save_dir(self):
        # The daemon only reports a saveDir when it was configured with one;
        # fall back to the OS Downloads folder the app writes to by default.
        configured = getattr(self, "save_dir", "")
        target = configured if configured and Path(configured).is_dir() else self.default_save_dir()
        if not target or not Path(target).is_dir():
            self.statusBar().showMessage(f"目录不存在：{target or '未设置'}", 5000)
            return
        try:
            self._open_local(target)
        except OSError as exc:
            self.statusBar().showMessage(f"打不开目录：{exc}", 4000)

    def _toggle_notify(self, on: bool):
        self._save_prefs(notify=bool(on))

    # ---------- updates ----------

    def auto_check_updates(self):
        """The launch-time check. Manual checks share the same pipeline."""
        if self._load_prefs().get("auto_update", True) is False:
            return
        self.check_updates(silent=True)

    def check_updates(self, silent: bool = False):
        """Ask the bundled updater whether a newer release exists.

        Runs off the UI thread: the check talks to api.github.com, and a slow
        or blocked network must not freeze the window. A silent (startup)
        check never touches the settings page; it either shows the banner or
        stays out of the way.
        """
        if self._update_worker is not None and self._update_worker.isRunning():
            return
        if not silent:
            self.check_update_button.setEnabled(False)
            self.update_hint.setText(f"正在检查更新（当前 {APP_VERSION}）…")
        self._update_worker = ApiThread(
            lambda: run_cli_json(["update", "--check", "--json"]))
        self._update_worker.result.connect(
            lambda info: self.apply_update_check(info, silent=silent))
        self._update_worker.failed.connect(
            lambda detail: self.fail_update_check(detail, silent=silent))
        self._update_worker.start()

    def apply_update_check(self, info: dict, *, silent: bool = False):
        if getattr(self, "_closing", False):
            return  # 关窗后才到的排队结果：不许再弹框/停 daemon/改界面
        self._update_info = info
        self.check_update_button.setEnabled(True)
        latest = info.get("latest") or "未知"
        if info.get("status") == "update-available":
            self.update_now_button.show()
            self.update_hint.setText(
                f"发现新版本 {latest}（当前 {info.get('current') or APP_VERSION}）")
            self.statusBar().showMessage(f"有新版本 {latest}，正在后台下载…", 6000)
            self._show_update_banner(
                f"发现新版本 {latest}（当前 {info.get('current') or APP_VERSION}），"
                "正在后台下载…", action=False)
            self.prefetch_update()
            return
        self.update_now_button.hide()
        self.update_hint.setText(f"已是最新版本 {info.get('current') or APP_VERSION}")
        if not silent:
            self.statusBar().showMessage("已是最新版本", 4000)

    def fail_update_check(self, detail: str, *, silent: bool = False):
        self.check_update_button.setEnabled(True)
        self.update_now_button.setEnabled(True)
        if silent:
            # A launch check that cannot reach GitHub must not interrupt a
            # working app; the manual button still reports the exact error.
            return
        # An install failure may have invalidated the cached archive (e.g. a
        # sha256 mismatch deletes it), so do not keep claiming it is ready.
        self._update_ready = False
        self.update_hint.setText("检查失败：" + detail)
        self.statusBar().showMessage("检查更新失败：" + detail, 8000)

    def prefetch_update(self):
        """Download and verify in the background so "install" is a relaunch.

        `--dry-run` walks the real path (download, sha256, unpack, layout
        check) and stops before the swap; the verified zip stays in the cache
        and the real install reuses it.
        """
        if self._update_ready:
            return
        if self._prefetch_worker is not None and self._prefetch_worker.isRunning():
            return
        self._prefetch_worker = ApiThread(
            lambda: run_cli_json(["update", "--dry-run", "--json"], timeout=1800.0))
        self._prefetch_worker.result.connect(self.apply_update_ready)
        self._prefetch_worker.failed.connect(self.fail_update_prefetch)
        self._prefetch_worker.start()

    def apply_update_ready(self, info: dict):
        if info.get("status") != "dry-run":
            # Another process may have installed it first, or the release was
            # removed between the check and the download.
            self._update_ready = False
            self._show_update_banner(
                "更新状态已变化，可在设置页重新检查", action=False)
            return
        self._update_ready = True
        latest = ((info.get("planned") or {}).get("wouldInstall")
                  or (self._update_info or {}).get("latest") or "新版本")
        self.update_now_button.show()
        self.update_now_button.setEnabled(True)
        self.update_hint.setText(f"新版本 {latest} 已下载并校验，重启即可安装")
        self._show_update_banner(
            f"新版本 {latest} 已下载并校验，重启 RelayDesk 即可完成安装",
            action=True)
        self.statusBar().showMessage(f"新版本 {latest} 已就绪", 6000)

    def fail_update_prefetch(self, detail: str):
        if getattr(self, "_closing", False):
            return  # 关窗后才到的排队结果：不许再弹框/停 daemon/改界面
        self._update_ready = False
        # Keep the action available: install_update downloads again and
        # reports the real failure on the settings page.
        self._show_update_banner(
            "新版本下载未完成，点「重启并安装」会重新下载", action=True)

    def install_update(self):
        """Let the updater replace this binary and restart it.

        The window is one of the processes the updater stops, so nothing after
        `run_cli_json` may rely on this instance still being alive.
        """
        latest = (self._update_info or {}).get("latest") or "新版本"
        if self._prefetch_worker is not None and self._prefetch_worker.isRunning():
            self.update_hint.setText("正在后台下载，请稍候…")
            self.statusBar().showMessage("正在后台下载新版本…", 4000)
            return
        if self._update_ready:
            detail = (f"{latest} 已下载并校验完成，重启窗口即可安装。\n\n"
                      "安装失败会自动回滚到当前版本。继续？")
        else:
            detail = (f"将下载并安装 {latest}，窗口会关闭并在安装完成后自动重开。\n\n"
                      "下载会校验 sha256；安装失败会自动回滚到当前版本。继续？")
        answer = QMessageBox.question(
            self, "立即更新", detail,
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        if self._update_worker is not None and self._update_worker.isRunning():
            return
        self.update_now_button.setEnabled(False)
        self.check_update_button.setEnabled(False)
        self.update_hint.setText(f"正在下载并安装 {latest}，完成后自动重启…")
        self._update_worker = ApiThread(
            lambda: run_cli_json(["update", "--json"], timeout=900.0))
        self._update_worker.result.connect(self.apply_update_installed)
        self._update_worker.failed.connect(self.fail_update_check)
        self._update_worker.start()

    def apply_update_installed(self, info: dict):
        installed = info.get("installed") or info.get("latest") or "新版本"
        self.update_hint.setText(f"已安装 {installed}，重启中…")
        self.update_banner.hide()
        self.statusBar().showMessage(f"已安装 {installed}", 10000)
        self.update_now_button.hide()
        self.check_update_button.setEnabled(True)

    # ---------- notifications ----------

    def ensure_tray(self):
        if self._tray is not None:
            return self._tray
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return None
        tray = QSystemTrayIcon(logo_icon(), self)
        tray.setToolTip("RelayDesk")
        menu = QMenu(self)
        menu.addAction("打开主窗口", self.restore_from_tray)
        menu.addAction("退出 RelayDesk", self.close)
        tray.setContextMenu(menu)
        tray.activated.connect(lambda _reason: self.restore_from_tray())
        tray.show()
        self._tray = tray
        return tray

    def restore_from_tray(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def window_is_attended(self) -> bool:
        """True only when the user is actually looking at the chat.

        `isActiveWindow()` alone is not enough: a window minimised by the shell
        can keep reporting itself as the active one, which silently swallowed
        every toast while the app sat in the taskbar.
        """
        return bool(self.isVisible()) and not self.isMinimized() \
            and self.isActiveWindow()

    def notify_new_bubbles(self, bubbles: list[dict]):
        """Toast for messages that arrived since the last poll.

        The first poll only seeds the id set: without that a fresh start would
        fire one toast per message already in the store.
        """
        seen = {b.get("id") for b in bubbles if b.get("id")}
        previous, self._seen_bubbles = self._seen_bubbles, seen
        chosen = pick_notification(
            bubbles, previous, self.self_id,
            active=self.window_is_attended(),
            enabled=self._load_prefs().get("notify", True) is not False)
        if chosen is not None:
            self.show_tray_message(chosen)

    def show_tray_message(self, bubble: dict):
        """Pop one notification card. The tray icon stays for menu/restore."""
        self.ensure_tray()
        title, body = notification_text(bubble, self.payload.get("devices") or [])
        while len(self._toasts) >= 3:  # never pile up more than three
            self._toasts[0].dismiss()
            self._drop_toast(self._toasts[0])
        toast = Toast(title, body, dark=self.theme == "dark",
                      on_click=self.restore_from_tray)
        toast.closed.connect(lambda t=toast: self._drop_toast(t))
        self._toasts.append(toast)
        self._place_toasts()
        toast.fade_in()
        toast.start_lifetime(5000)

    def _drop_toast(self, toast: Toast):
        if toast in self._toasts:
            self._toasts.remove(toast)
        self._place_toasts()

    def _place_toasts(self):
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        area = (geo.x(), geo.y(), geo.width(), geo.height())
        for index, toast in enumerate(self._toasts):
            toast.move(*toast_position(area, index))

    def toggle_theme(self):
        self.apply_theme("dark" if self.theme == "light" else "light")
        self._sync_theme_button()

    def _sync_theme_button(self):
        button = getattr(self, "theme_button", None)
        if button is not None:
            theme = getattr(self, "theme", "dark")
            button.setText("切换到浅色" if theme == "dark" else "切换到深色")

    def _build_remote(self):
        page = QWidget(); page.setObjectName("page")
        box = QVBoxLayout(page); box.setContentsMargins(24, 18, 24, 18)
        row = QHBoxLayout()
        self.remote_status = QLabel("默认仅观看；控制必须由对端单独批准")
        self.remote_status.setObjectName("muted")
        row.addWidget(self.remote_status)
        row.addStretch()
        self.remote_control = QCheckBox("请求控制")
        row.addWidget(self.remote_control)
        self.remote_request = QPushButton("请求观看")
        self.remote_request.setObjectName("primaryBtn")
        self.remote_request.setCursor(Qt.PointingHandCursor)
        self.remote_request.clicked.connect(self.request_remote)
        row.addWidget(self.remote_request)
        box.addLayout(row)
        box.addSpacing(8)
        self.remote_sessions = QListWidget(); self.remote_sessions.setObjectName("contentList")
        self.remote_sessions.currentItemChanged.connect(lambda _a, _b: self.update_remote_actions())
        box.addWidget(self.remote_sessions)
        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.approve_view = QPushButton("批准观看")
        self.approve_control = QPushButton("批准观看 + 控制")
        self.deny_remote = QPushButton("拒绝")
        self.connect_remote = QPushButton("连接")
        self.revoke_remote = QPushButton("断开")
        for button in (self.approve_view, self.approve_control, self.deny_remote,
                       self.connect_remote, self.revoke_remote):
            button.setObjectName("secondaryButton")
            button.setCursor(Qt.PointingHandCursor)
            actions.addWidget(button)
        self.approve_view.clicked.connect(lambda: self.decide_remote(["view"]))
        self.approve_control.clicked.connect(lambda: self.decide_remote(["view", "control"]))
        self.deny_remote.clicked.connect(self.deny_selected_remote)
        self.connect_remote.clicked.connect(self.connect_selected_remote)
        self.revoke_remote.clicked.connect(self.revoke_selected_remote)
        box.addLayout(actions)
        box.addSpacing(6)
        self.remote_preview = QLabel("等待远端画面")
        self.remote_preview.setObjectName("mediaPreview")
        self.remote_preview.setAlignment(Qt.AlignCenter)
        self.remote_preview.setMinimumHeight(320)
        self.remote_preview.installEventFilter(self)
        box.addWidget(self.remote_preview, 1)
        return page

    # ---------- navigation ----------

    # Sections whose page lives in the workspace and has nothing to do with the
    # open conversation: (header title, header subtitle, avatar glyph).
    PAGE_CHROME = {
        "transfers": ("传输任务", "文件气泡与落盘状态由 flixd 统一记录", "⇅"),
        "adb": ("Android / ADB", "USB / 无线序列号与授权状态", "◈"),
        "settings": ("设置与状态", "主题、桌面提醒与本机信息", "⚙"),
    }
    PAGE_INDEX = {"transfers": 2, "adb": 3, "settings": 4, "remote": 5}
    # The rail order doubles as the Ctrl+<n> shortcut order.
    MODE_ORDER = ("devices", "search", "groups", "transfers", "adb", "settings")
    SIDEBAR_TITLES = {"devices": "设备", "search": "搜索", "groups": "群组",
                      "transfers": "会话", "adb": "Android / ADB",
                      "settings": "会话"}
    # A sidebar row names the section it belongs to; picking one is the same
    # navigation intent as pressing the rail button.
    KIND_MODES = {"device": "devices", "group": "groups", "adb": "adb"}

    def install_shortcuts(self):
        """Ctrl+1…6 jump between sections; Esc falls back to the chat.

        The rail is the only other way in, and a reader who parks the pointer on
        the transcript should not have to aim at a 44 px button to get back.
        """
        for number, mode in enumerate(self.MODE_ORDER, 1):
            action = QAction(self)
            action.setShortcut(f"Ctrl+{number}")
            action.setShortcutContext(Qt.WindowShortcut)
            action.triggered.connect(
                lambda _checked=False, m=mode: self.set_mode(m))
            self.addAction(action)
        back = QAction(self)
        back.setShortcut("Esc")
        back.setShortcutContext(Qt.WindowShortcut)
        back.triggered.connect(self.back_to_chat)
        self.addAction(back)

    def back_to_chat(self):
        """Esc: leave a side page (or the remote view) and show the chat."""
        if self.mode in ("devices", "search", "groups") \
                and self.workspace_stack.currentIndex() in (0, 1):
            return
        kind = (self.current or {}).get("kind")
        self.set_mode("groups" if kind == "group" else "devices")

    def set_mode(self, mode: str):
        self._mark_mode(mode)
        if mode in self.PAGE_CHROME:
            self._switch_workspace(self.PAGE_INDEX[mode])
            self._set_page_header(*self.PAGE_CHROME[mode])
            self._show_chat_actions(False)
        else:
            if self.current and self.current.get("kind") == "adb":
                self.current = None  # an ADB row is a shell, not a conversation
            self._show_chat_actions(True)
            if self.current is None:
                self._switch_workspace(0)
                self._set_page_header("选择设备或群组", "从左侧列表开始", "◉")
            else:
                self._switch_workspace(1)
                # The transcript was frozen while another page was up, so its
                # cached signature no longer describes what is on screen.
                self._timeline_signature = None
                self.render_current(activate=False)
        self.populate_sidebar()

    def _mark_mode(self, mode: str) -> None:
        """Move the rail highlight without rebuilding the entity list.

        `set_mode` clears and refills the sidebar, which would kill the click
        that is being handled right now.
        """
        self.mode = mode
        for button in getattr(self, "rail_buttons", []):
            button.setChecked(button.property("mode") == mode)
        title = getattr(self, "sidebar_title", None)
        if title is not None:
            title.setText(self.SIDEBAR_TITLES.get(mode, "设备"))

    def _set_page_header(self, title: str, subtitle: str, glyph: str = "◉") -> None:
        self.session_title.setText(title)
        self.session_subtitle.setText(subtitle)
        self.session_avatar.set_identity(glyph, title)

    def _show_chat_actions(self, visible: bool) -> None:
        """Hide the send/search toolbar while a page owns the workspace.

        Those buttons act on the open conversation; leaving them clickable over
        the settings page silently messaged a chat that was not on screen.
        """
        self.session_search.setVisible(visible)
        self.header_toolbar.setVisible(visible)

    # ---------- data refresh ----------

    def refresh_and_scan(self) -> None:
        """Refresh locally, then ask the daemon for one LAN sweep."""
        self.refresh()
        if getattr(self, "api", None) is None:
            return
        worker = getattr(self, "scan_worker", None)
        if worker is not None and worker.isRunning():
            return
        self.scan_worker = ApiThread(lambda: self.api.post("/api/discover/scan", {}))
        self.scan_worker.result.connect(self._scan_done)
        self.scan_worker.failed.connect(
            lambda msg: self.statusBar().showMessage(f"扫描失败：{msg}", 5000))
        self.scan_worker.start()

    def _scan_done(self, result) -> None:
        if getattr(self, "_closing", False):
            return  # 关窗后才到的排队结果：不许再弹框/停 daemon/改界面
        found = result.get("found") if isinstance(result, dict) else None
        if found:
            self.statusBar().showMessage(f"扫描发现 {len(found)} 台设备", 5000)
        else:
            self.statusBar().showMessage("扫描完成，未发现新设备", 4000)
        self.refresh()

    def refresh(self):
        self._sync_contrast_state()
        if getattr(self, "_closing", False):
            return  # 正在关窗：排队的结果/失败不许再拉一次轮询
        if getattr(self, "offline_mode", False):
            return  # offline page waits for an explicit retry
        if self.worker and self.worker.isRunning():
            return
        self.worker = ApiThread(lambda: self.api.get("/api/overview"))
        self.worker.result.connect(self.apply_overview)
        self.worker.failed.connect(self.fail)
        self.worker.start()

    def apply_overview(self, payload: dict):
        if getattr(self, "_closing", False):
            return  # 关窗后才到的排队结果：不许再弹框/停 daemon/改界面
        self.payload = payload
        self.self_id = (payload.get("self") or {}).get("id", "")
        self_port = int((payload.get("self") or {}).get("port") or 0)
        if self._heal_device_port(self_port):
            return
        self.maybe_prompt_pair_requests(payload.get("pendingPairs") or [])
        self.notify_new_bubbles(payload.get("bubbles") or [])
        self.connection_dot.setProperty("online", True)
        self.connection_dot.style().unpolish(self.connection_dot)
        self.connection_dot.style().polish(self.connection_dot)
        devices = payload.get("devices") or []
        adb = (payload.get("adb") or {}).get("devices", [])
        self.sidebar_footer.setText(
            f"{len(devices)} 台设备 · {len(payload.get('groups') or [])} 个群组 · {len(adb)} 条 ADB 连接")
        self.save_dir = (payload.get("settings") or {}).get("saveDir") or ""
        self.settings_text.setText(
            f"本机别名：{(payload.get('self') or {}).get('alias', '未设置')}\n"
            f"指纹：{self.self_id}\n"
            f"控制台端口：http://127.0.0.1:{self.api_port}\n"
            f"设备通道端口：{(payload.get('self') or {}).get('port', '未设置')}\n"
            f"下载目录：{(payload.get('settings') or {}).get('saveDir') or '系统 Downloads'}\n"
            f"活动媒体会话：{sum(1 for s in (payload.get('media') or {}).get('sessions', []) if s.get('live', True))}")
        if (payload.get("self") or {}).get("port") not in (None, 8891):
            self.settings_text.setText(
                self.settings_text.text() + "\n⚠ 未占用 8891，官方 Flix 互通不可用")
        self._apply_port_state(payload.get("ports"))
        self.populate_sidebar()
        self.populate_transfers()
        self.populate_adb()
        self.populate_remote()
        # A poll may refresh the transcript, but it must never navigate: doing
        # that pulled the reader back to the chat page every 2.5 s, making
        # settings/transfers unreachable while a conversation was open.
        if self.current and self.chat_page_is_showing():
            self.render_current(activate=False)
        self.statusBar().showMessage("最后更新 " + datetime.now().strftime("%H:%M:%S"))

    def _apply_port_state(self, ports) -> None:
        """把 `/api/overview` 的 `ports.device` 反映到状态栏常驻提示上。

        三态，缺一不可：

        1. 降级（`in_use_foreign` / `check_failed`，即 `degraded=True`）：端口
           被占，入站不可达，必须一直看得见；
        2. 诊断未知（非降级，但带 `probe_error` / `diagnostic="refresh-pending"`）：
           最后一次真实结论可能是好的，但**这次的数据是旧的、刷新还在失败**。
           daemon 侧（`desktop_api._stale_port_block`）已经明确把这种情形叫
           「假绿」：只清徽标等于告诉用户「一切正常」，而实情是「不知道」；
        3. 其余（有正常结论、无诊断）：必须**清掉** —— 只加不清的话，用户一旦
           见过提示，就再也分不清现在到底还坏不坏。

        第 2 态**不**置 `degraded`、**不**提占用者：诊断坏了和端口被占是两件事。
        文案与 `flix self`（`cli.cmd_self`）保持一致，只加「仅发送模式」这个结果，
        因为 GUI 用户不需要读 daemon 日志才知道自己能干什么。
        旧版 daemon 的 overview 里没有 `ports`，按「无降级信息」处理，不报警。
        """
        badge = getattr(self, "port_badge", None)
        if badge is None:
            return
        state = (ports or {}).get("device") if isinstance(ports, dict) else None
        if not isinstance(state, dict):
            state = {}
        try:
            port = int(state.get("port") or 0)
        except (TypeError, ValueError):
            port = 0
        if not port:
            from . import DEVICE_PORT
            port = DEVICE_PORT
        probe_error = str(state.get("probe_error") or "").strip()
        if not state.get("degraded"):
            if probe_error or state.get("diagnostic") == "refresh-pending":
                # 「不知道」也是要说的状态：沿用同一个徽标，靠文案区分。
                if probe_error:
                    badge.setText(f"设备通道 {port} 诊断失败")
                    badge.setToolTip(
                        f"上次探测失败：{probe_error}\n"
                        '端口当前状态未知（不是"可用"，也不是"被占用"）。')
                else:
                    badge.setText(f"设备通道 {port} 核对中")
                    badge.setToolTip(
                        f"正在重新核对设备通道 {port}，稍后自动更新。")
                badge.setVisible(True)
                return
            badge.clear()
            badge.setToolTip("")
            badge.setVisible(False)
            return
        name = str(state.get("owner_name") or "").strip().lower()
        # 占用者像谁决定提示怎么写：只说「被占用」用户不知道该关哪个窗口。
        if "flix" in name and "relaydesk" not in name:
            text = f"设备通道 {port} 被官方 Flix 占用 · 仅发送模式"
        elif "relaydesk" in name:
            text = f"设备通道 {port} 被另一个 RelayDesk 占用 · 仅发送模式"
        else:
            text = f"设备通道 {port} 被占用 · 仅发送模式"
        owner = str(state.get("owner_name") or "").strip()
        pid = state.get("owner_pid")
        badge.setText(text)
        badge.setToolTip(
            f"占用者：{owner or '未知进程'}(pid {pid or '?'})\n"
            "入站消息/文件不可达，只能主动发现与发送。\n"
            "腾出端口后重启 serve 才能恢复双向互通。")
        badge.setVisible(True)

    def maybe_prompt_pair_requests(self, pending: list) -> None:
        """Operator confirmation for a phone-initiated pair (one tap on phone).

        The daemon holds the peer's /intent until this dialog answers; the
        poll interval is shorter than the 30 s server-side timeout.
        """
        if getattr(self, "_closing", False):
            return  # 关窗后才到的排队结果：不许再弹框/停 daemon/改界面
        if not pending:
            self._pair_dialog_fp = None
            return
        request = pending[0] if isinstance(pending[0], dict) else {}
        fingerprint = str(request.get("fingerprint") or "")
        if not fingerprint or getattr(self, "_pair_dialog_fp", None) == fingerprint:
            return
        self._pair_dialog_fp = fingerprint
        alias = request.get("alias") or fingerprint[:8]
        ip = request.get("ip") or "未知地址"
        box = QMessageBox(self)
        box.setWindowTitle("配对请求")
        code = request.get("code")
        detail = (f"对方验证码：{code}\n请与手机屏幕上的配对码核对后允许。"
                  if code else "对方未携带验证码，是否允许？")
        box.setText(f"「{alias}」（{ip}）请求与本机配对。\n{detail}")
        allow = box.addButton("允许", QMessageBox.AcceptRole)
        box.addButton("拒绝", QMessageBox.RejectRole)
        box.setModal(False)

        def decide(_button=None) -> None:
            accept = box.clickedButton() is allow
            self._pair_dialog_fp = None
            try:
                self.api.post("/api/pair/approve",
                              {"fingerprint": fingerprint, "accept": accept})
                self.statusBar().showMessage(
                    "已允许配对" if accept else "已拒绝配对", 5000)
            except ApiError as exc:
                self.statusBar().showMessage(f"配对确认失败：{exc}", 6000)
            self.refresh()

        box.buttonClicked.connect(decide)
        box.open()

    def populate_sidebar(self):
        if not hasattr(self, "entity_list"):
            return
        current_data = self.entity_list.currentItem().data(Qt.UserRole) if self.entity_list.currentItem() else None
        query = self.search.text().strip().lower()
        self.entity_list.blockSignals(True)
        self.entity_list.clear()
        mode = getattr(self, "mode", "devices")
        entities = []
        # transfers/settings replace the workspace, not the sidebar: a dead 320
        # px column read as "all my devices vanished". Keep the conversation
        # list there so a click still opens the chat.
        conversation_list = mode in ("devices", "search", "transfers", "settings")
        if conversation_list:
            for device in self.payload.get("devices") or []:
                title = device.get("alias") or device.get("fingerprint", "")[:8]
                subtitle = (f"{device.get('os') or 'unknown'} · "
                            f"{device.get('ip') or '离线'}:{device.get('port') or ''}")
                entities.append((title, subtitle, device.get("fingerprint", ""),
                                 "device", is_online(device)))
        if conversation_list or mode == "groups":
            for group in self.payload.get("groups") or []:
                entities.append((group.get("name") or "未命名群组",
                                 f"{len(group.get('members', []))} 位成员 · 支持 @指纹",
                                 group.get("id", ""), "group", True))
        if mode == "adb":
            for device in (self.payload.get("adb") or {}).get("devices", []):
                entities.append((device.get("model") or "Android",
                                 f"{device.get('state')} · {device.get('serial')}",
                                 device.get("serial", ""), "adb",
                                 device.get("authorized", False)))
        for title, subtitle, key, kind, online in entities:
            if query and query not in (title + " " + subtitle + " " + key).lower():
                continue
            item = QListWidgetItem()
            item.setData(Qt.UserRole, {"key": key, "kind": kind, "title": title,
                                       "subtitle": subtitle, "online": online})
            item.setSizeHint(QSize(0, 64))
            self.entity_list.addItem(item)
            card = self._entity_card(title, subtitle, key, online)
            self.entity_list.setItemWidget(item, card)
            if current_data == item.data(Qt.UserRole):
                self.entity_list.setCurrentItem(item)
        self.entity_list.blockSignals(False)

    def _entity_card(self, title: str, subtitle: str, key: str, online: bool) -> QWidget:
        card = QFrame()
        card.setObjectName("entityCard")
        row = QHBoxLayout(card)
        row.setContentsMargins(10, 8, 10, 8)
        row.setSpacing(11)
        avatar = Avatar(title, key, 38)
        row.addWidget(avatar)
        col = QVBoxLayout()
        col.setSpacing(1)
        name = ElidedLabel(title)
        name.setObjectName("entityName")
        sub = ElidedLabel(subtitle)
        sub.setObjectName("entitySub")
        col.addWidget(name)
        col.addWidget(sub)
        row.addLayout(col, 1)
        dot = QLabel("●" if online else "○")
        dot.setObjectName("onlineDot" if online else "offlineDot")
        row.addWidget(dot)
        return card

    def select_entity(self, current, _previous):
        if current is None:
            return
        data = current.data(Qt.UserRole) or {}
        self.current = data
        kind = data.get("kind")
        mode = self.KIND_MODES.get(kind)
        if mode and mode != self.mode:
            self._mark_mode(mode)
        self._follow_tail = True  # opening a conversation starts at the newest message
        # An explicit pick is a navigation intent: show its page, restore the
        # chat toolbar the side page hid, and un-freeze the transcript that the
        # poll skips while another page is up.
        self._timeline_signature = None
        if kind == "adb":
            self._set_page_header(*self.PAGE_CHROME["adb"])
            self._show_chat_actions(False)
            self.render_current()
            return
        self._show_chat_actions(True)
        self.render_current()

    def _on_entity_clicked(self, item):
        """Clicking the open conversation again jumps back to the newest message."""
        if item is None or not self.current:
            return
        data = item.data(Qt.UserRole) or {}
        if (data.get("kind"), data.get("key")) != (
                self.current.get("kind"), self.current.get("key")):
            return  # a different conversation: currentItemChanged already handles it
        self._follow_tail = True
        self.jump_to_latest()

    def chat_page_is_showing(self) -> bool:
        """True when the transcript page is the visible one."""
        stack = getattr(self, "workspace_stack", None)
        return stack is not None and stack.currentIndex() == 1

    def render_current(self, *, activate: bool = True):
        """Draw the open conversation.

        `activate=False` refreshes the transcript in place without changing
        the visible page, which is what a background poll must do: navigation
        belongs to the user's clicks, not to a timer.
        """
        if not self.current:
            if activate:
                self.workspace_stack.setCurrentIndex(0)
            return
        kind, key = self.current["kind"], self.current["key"]
        if kind == "adb":
            if activate:
                self.workspace_stack.setCurrentIndex(3)
            return
        if activate:
            self.workspace_stack.setCurrentIndex(1)
        # The in-conversation search belongs to the conversation it was typed
        # in: carrying it over to the next one silently hides every message
        # that does not match, which reads as an empty/broken transcript.
        previous = getattr(self, "_timeline_session", None)
        if previous is not None and previous != (kind, key) \
                and self.session_search.text():
            self.session_search.clear()
        if kind == "device":
            device = next((d for d in self.payload.get("devices", [])
                           if d.get("fingerprint") == key), {})
            title = device.get("alias") or key[:8]
            self.session_title.setText(title)
            self.session_subtitle.setText(
                f"{device.get('os') or 'unknown'} · {device.get('ip') or '离线'}:{device.get('port') or ''}")
            self.session_avatar.set_identity(title, key)
        else:
            group = next((g for g in self.payload.get("groups", []) if g.get("id") == key), {})
            title = group.get("name") or "群组"
            self.session_title.setText(title)
            self.session_subtitle.setText(f"{len(group.get('members', []))} 位成员 · 支持 @指纹前缀")
            self.session_avatar.set_identity("#", key)
        self.render_timeline()

    def render_timeline(self):
        if not self.current:
            self._timeline_signature = None
            self._clear_timeline()
            return
        kind, key = self.current["kind"], self.current["key"]
        query = getattr(self, "session_search", None)
        query = query.text().strip() if query is not None else ""
        messages = []
        for bubble in reversed(self.payload.get("bubbles") or []):
            if kind == "device" and key not in (bubble.get("from"), bubble.get("to")):
                continue
            if kind == "group" and bubble.get("groupId") != key:
                continue
            messages.append(bubble)
        if query:
            needle = query.lower()
            messages = [b for b in messages
                        if needle in self._search_text(b).lower()]
        items = self._timeline_items(messages, query)
        signature = (kind, key, query, tuple(item[3] for item in items))
        if signature == self._timeline_signature:
            return
        session_changed = getattr(self, "_timeline_session", None) != (kind, key)
        # A live selection must survive a poll, but it may not hold back a
        # conversation switch; pure appends are safe because no mounted widget
        # is touched.
        if (not session_changed and self.timeline_selection()
                and not self._is_safe_append(items)):
            QTimer.singleShot(1200, self.render_timeline)
            return
        bar = self.timeline.verticalScrollBar()
        saved_scroll = bar.value()
        previous_ids = getattr(self, "_timeline_ids", None)
        at_bottom = previous_ids is None or bar.maximum() - saved_scroll < 24
        # Opening (or re-clicking) a conversation always starts at the newest
        # message; otherwise only follow when the reader is already at the end.
        follow = bool(at_bottom or session_changed
                      or getattr(self, "_follow_tail", False))
        anchor = None if follow else self._scroll_anchor()
        self._follow_tail = follow
        self._timeline_rebuilding = True
        self._timeline_ids = {b.get("id") for b in messages}
        self._timeline_session = (kind, key)
        fresh = 0 if previous_ids is None else sum(
            1 for b in messages if b.get("id") not in previous_ids)
        self._timeline_signature = signature
        self._render_seq = getattr(self, "_render_seq", 0) + 1
        sequence = self._render_seq
        self._user_scrolled = False
        try:
            self._apply_timeline(items)
        except Exception:
            self._timeline_rebuilding = False
            raise
        QTimer.singleShot(0, lambda: self._settle_timeline_scroll(
            follow, saved_scroll, fresh, anchor, sequence))

    # ---------- incremental transcript ----------
    #
    # The old renderer tore the whole transcript down on every change: one
    # status flip re-decoded every image and lost the reader's place. Rows are
    # now mounted once and keyed by message id; each poll diffs the desired key
    # list against the mounted one and touches only what actually changed.

    # Consecutive messages from the same side inside this window read as one
    # group: only the tail bubble keeps a timestamp and the tail corner.
    GROUP_WINDOW_MS = 3 * 60 * 1000

    def _timeline_items(self, messages: list[dict], query: str) -> list[tuple]:
        """Desired rows in display order: (key, kind, payload, signature)."""
        if not messages:
            text = ("没有匹配的消息" if query
                    else "还没有消息。发送一条文本或文件开始会话。")
            return [("empty", "empty", text, ("empty", text))]
        prepared = [(bubble, datetime.fromtimestamp((bubble.get("time") or 0) / 1000))
                    for bubble in messages]

        def joined(previous, current) -> bool:
            (before, before_ts), (after, after_ts) = previous, current
            if before.get("from") != after.get("from"):
                return False
            if (before.get("type") or 0) != (after.get("type") or 0):
                return False
            if before_ts.date() != after_ts.date():
                return False
            gap = (after_ts - before_ts).total_seconds() * 1000
            return 0 <= gap <= self.GROUP_WINDOW_MS

        items = []
        last_day = None
        for index, (bubble, ts) in enumerate(prepared):
            if ts.date() != last_day:
                last_day = ts.date()
                items.append(("day:" + last_day.isoformat(), "day", last_day,
                              ("day", last_day)))
            first = index == 0 or not joined(prepared[index - 1], prepared[index])
            content = bubble.get("content", "")
            signature = (bubble.get("id"), bubble.get("status"),
                         bubble.get("time"), self._search_text(bubble),
                         repr(content) if isinstance(content, dict) else content,
                         # trust 是读侧派生值：设备后来配对了，历史行的徽标要
                         # 跟着消失，所以它必须进签名，否则行不会被重建。
                         bubble.get("trust"),
                         first)
            items.append(("msg:" + str(bubble.get("id")), "msg",
                          {"bubble": bubble, "first": first},
                          signature))
        return items

    def _is_safe_append(self, items: list[tuple]) -> bool:
        old_keys = getattr(self, "_timeline_keys", [])
        if len(items) < len(old_keys):
            return False
        if [item[0] for item in items[:len(old_keys)]] != old_keys:
            return False
        return all(self._timeline_row_sig.get(item[0]) == item[3]
                   for item in items[:len(old_keys)])

    def _clear_timeline(self) -> None:
        for key in list(getattr(self, "_timeline_keys", [])):
            self._unmount_row(key)
        self._timeline_keys = []
        self._timeline_ids = set()
        self._timeline_session = None

    def _unmount_row(self, key: str) -> None:
        widget = self._timeline_rows.pop(key, None)
        self._timeline_row_sig.pop(key, None)
        if widget is not None:
            self.timeline_layout.removeWidget(widget)
            widget.setParent(None)
            widget.deleteLater()

    def _mount_row(self, item: tuple, index: int) -> None:
        key, kind, payload, signature = item
        if kind == "empty":
            widget = QLabel(payload)
            widget.setObjectName("timelineEmpty")
            widget.setAlignment(Qt.AlignCenter)
        elif kind == "day":
            widget = QWidget()
            row = QHBoxLayout(widget)
            row.setContentsMargins(0, 12, 0, 12)
            row.setSpacing(12)
            pill = QLabel(payload.strftime("%m 月 %d 日"))
            pill.setObjectName("daySeparator")
            pill.setAlignment(Qt.AlignCenter)
            left = QFrame()
            left.setObjectName("dayRule")
            left.setFixedHeight(1)
            right = QFrame()
            right.setObjectName("dayRule")
            right.setFixedHeight(1)
            row.addWidget(left, 1)
            row.addWidget(pill, 0)
            row.addWidget(right, 1)
        else:
            bubble = payload["bubble"]
            ts = datetime.fromtimestamp((bubble.get("time") or 0) / 1000)
            raw = bubble.get("content", "")
            outgoing = bubble.get("from") == self.self_id
            widget = QWidget()
            line = QHBoxLayout(widget)
            # A little extra air above the first bubble of a group does the
            # work a per-message timestamp used to do.
            line.setContentsMargins(2, 9 if payload["first"] else 1, 2, 2)
            image = self._image_path(raw) if isinstance(raw, dict) else ""
            if image:
                inner = self._image_bubble(image, outgoing, ts)
            elif isinstance(raw, dict):
                inner = self._file_bubble(raw, outgoing, ts)
            else:
                inner = self._bubble(str(raw), outgoing, ts,
                                     str(bubble.get("trust") or ""))
            if outgoing:
                line.addStretch()
            line.addWidget(inner)
            if not outgoing:
                line.addStretch()
        self.timeline_layout.insertWidget(index, widget)
        self._timeline_rows[key] = widget
        self._timeline_row_sig[key] = signature

    def _apply_timeline(self, items: list[tuple]) -> None:
        old_keys = list(getattr(self, "_timeline_keys", []))
        new_keys = [item[0] for item in items]
        new_by_key = {item[0]: item for item in items}
        new_set = set(new_keys)
        # History only ever grows at the tail, so survivors normally form a
        # prefix of the desired order (the 100-message cap drops rows at the
        # front). Anything else (search rewrite, out-of-band edit) is rare and
        # falls back to a clean rebuild.
        survivors = [key for key in old_keys if key in new_set]
        if survivors != new_keys[:len(survivors)]:
            for key in old_keys:
                self._unmount_row(key)
        else:
            for key in old_keys:
                if key not in new_set:
                    self._unmount_row(key)
        for index, key in enumerate(new_keys):
            if key not in self._timeline_rows:
                self._mount_row(new_by_key[key], index)
        # Status/progress changes keep their key; redraw just that row.
        for index, key in enumerate(new_keys):
            if key not in self._timeline_rows:
                continue
            if self._timeline_row_sig.get(key) == new_by_key[key][3]:
                continue
            self._unmount_row(key)
            self._mount_row(new_by_key[key], index)
        self._timeline_keys = new_keys

    def _scroll_anchor(self):
        """(row key, offset from viewport top) for the first visible row."""
        bar = self.timeline.verticalScrollBar()
        top = bar.value()
        for key in getattr(self, "_timeline_keys", []):
            widget = self._timeline_rows.get(key)
            if widget is None:
                continue
            if widget.y() + widget.height() > top:
                return key, widget.y() - top
        return None

    def _restore_anchor(self, anchor) -> bool:
        if not anchor:
            return False
        key, offset = anchor
        widget = self._timeline_rows.get(key)
        if widget is None:
            return False
        bar = self.timeline.verticalScrollBar()
        target = max(0, widget.y() - offset)
        self._anchor_target = target
        self._set_scroll(target)
        return True

    def _set_scroll(self, value: int) -> None:
        """Programmatic scroll: never let it be mistaken for the reader moving."""
        self._setting_scroll = True
        try:
            self.timeline.verticalScrollBar().setValue(value)
        finally:
            self._setting_scroll = False

    def _reassert_anchor(self, anchor) -> None:
        if self._timeline_rebuilding or self._follow_tail or self._user_scrolled:
            return
        self._restore_anchor(anchor)

    def _settle_timeline_scroll(self, follow: bool, saved_scroll: int,
                                fresh: int, anchor=None,
                                sequence: int | None = None) -> None:
        """Follow the newest message only when the reader is already at the end."""
        if sequence is not None and sequence != getattr(self, "_render_seq", sequence):
            return  # a newer frame already took over
        bar = self.timeline.verticalScrollBar()
        pill = getattr(self, "new_msg_btn", None)
        self._timeline_rebuilding = False
        self._follow_tail = follow
        if follow:
            self._scroll_to_bottom()
            if pill is not None:
                pill.hide()
            return
        if not self._restore_anchor(anchor):
            self._anchor_target = None
            self._set_scroll(min(saved_scroll, max(0, bar.maximum())))
        self._pending_anchor = anchor
        # Layout activation timing differs per platform; re-assert a few beats
        # later so a late layout pass cannot leave the reader on a stale row.
        for delay in (0, 50, 150, 300):
            QTimer.singleShot(delay, lambda: self._reassert_anchor(anchor))
        if fresh and pill is not None:
            pill.setText(f"↓ {fresh} 条新消息")
            pill.show()

    def _scroll_to_bottom(self) -> None:
        """Pin to the tail; the range is only final once the layout settles."""
        self._anchor_target = None
        self._pending_anchor = None
        bar = self.timeline.verticalScrollBar()
        self._set_scroll(bar.maximum())
        QTimer.singleShot(0, self._reassert_bottom)
        QTimer.singleShot(80, self._reassert_bottom)

    def _reassert_bottom(self) -> None:
        if self._timeline_rebuilding or not self._follow_tail:
            return
        bar = self.timeline.verticalScrollBar()
        self._set_scroll(bar.maximum())

    def jump_to_latest(self) -> None:
        self._follow_tail = True
        self._scroll_to_bottom()
        self.new_msg_btn.hide()

    def _on_timeline_scroll(self, value: int) -> None:
        """Remember whether the reader is at the tail, and hide the pill there."""
        if self._timeline_rebuilding or self._setting_scroll:
            return
        if self._user_scrolled:
            self._pending_anchor = None
        bar = self.timeline.verticalScrollBar()
        at_bottom = bar.maximum() - value < 24
        self._follow_tail = at_bottom
        pill = getattr(self, "new_msg_btn", None)
        if pill is not None and pill.isVisible() and at_bottom:
            pill.hide()

    def _on_timeline_range_changed(self, _minimum: int, _maximum: int) -> None:
        """Keep the tail in view while following; never fight a reader above it."""
        if self._timeline_rebuilding:
            return
        if self._follow_tail:
            bar = self.timeline.verticalScrollBar()
            self._set_scroll(bar.maximum())
            return
        if self._pending_anchor and not self._user_scrolled:
            self._restore_anchor(self._pending_anchor)

    IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic"}

    # ---------- copying ----------

    def timeline_selection(self) -> str:
        """Whatever the user has highlighted across the bubbles of the chat."""
        selected = []
        for label in self.timeline_widget.findChildren(QLabel):
            if label.textInteractionFlags() & (
                    Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard):
                # selectedText() can report text on some platforms even when
                # nothing is selected; hasSelectedText() is the reliable gate.
                if not label.hasSelectedText():
                    continue
                text = (label.selectedText()
                        .replace(chr(0x2028), chr(10))
                        .replace(chr(0x2029), chr(10)).strip())
                if text:
                    selected.append(text)
        return "\n".join(selected)

    def copy_selection(self):
        text = self.timeline_selection()
        if text:
            QApplication.clipboard().setText(text)
            self.statusBar().showMessage(f"已复制 {len(text)} 个字符", 2500)

    def copy_all_messages(self):
        """Everything in the open conversation, oldest first, sender prefixed."""
        if not self.current:
            return
        kind, key = self.current["kind"], self.current["key"]
        lines = []
        for bubble in reversed(self.payload.get("bubbles") or []):
            if kind == "device" and key not in (bubble.get("from"), bubble.get("to")):
                continue
            if kind == "group" and bubble.get("groupId") != key:
                continue
            stamp = datetime.fromtimestamp((bubble.get("time") or 0) / 1000)
            who = "我" if bubble.get("from") == self.self_id else self._peer_label()
            content = bubble.get("content")
            body = ("[文件] " + str(content.get("name", ""))) if isinstance(content, dict) \
                else str(content or "")
            lines.append(f"{stamp.strftime('%m-%d %H:%M')} {who}：{body}")
        if not lines:
            self.statusBar().showMessage("这个会话还没有消息", 2500)
            return
        QApplication.clipboard().setText("\n".join(lines))
        self.statusBar().showMessage(f"已复制 {len(lines)} 条消息", 3000)

    def _peer_label(self) -> str:
        key = self.current["key"] if self.current else ""
        for device in self.payload.get("devices") or []:
            if device.get("fingerprint") == key:
                return device.get("alias") or key[:8]
        return key[:8]

    def _canvas_menu(self, pos):
        menu = QMenu(self.timeline_widget)
        if self.timeline_selection():
            menu.addAction("复制所选", self.copy_selection)
        menu.addAction("全选会话文本", self.select_all_bubbles)
        menu.addAction("复制整个会话", self.copy_all_messages)
        menu.exec(self.timeline_widget.mapToGlobal(pos))

    def select_all_bubbles(self):
        for label in self.timeline_widget.findChildren(QLabel):
            if label.textInteractionFlags() & (
                    Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard):
                label.selectAll()

    def _bubble_menu(self, label: QLabel, menu_anchor: QWidget) -> None:
        menu = QMenu(menu_anchor)
        selected = self.timeline_selection()
        if selected:
            menu.addAction("复制所选", self.copy_selection)
        menu.addAction("复制这条消息",
                       lambda: QApplication.clipboard().setText(label.text()))
        menu.addAction("复制整个会话", self.copy_all_messages)
        menu.exec(menu_anchor.mapToGlobal(menu_anchor.rect().bottomLeft()))

    @staticmethod
    def _search_text(bubble: dict) -> str:
        content = bubble.get("content", "")
        if isinstance(content, dict):
            return str(content.get("name", ""))
        return str(content)

    def _image_path(self, content: dict) -> str:
        """A received image keeps its local path in the bubble payload."""
        for key in ("path", "savePath", "filePath", "local", "downloadPath"):
            value = content.get(key)
            if isinstance(value, str) and value:
                file = Path(value)
                if file.suffix.lower() in self.IMAGE_SUFFIXES and file.is_file():
                    return str(file)
        return ""

    def _pixmap_for(self, path: str) -> QPixmap:
        """Decode once per (path, mtime, size); keep the 260 px version only."""
        try:
            stat = os.stat(path)
            cache_key = (path, stat.st_mtime_ns, stat.st_size)
        except OSError:
            cache_key = (path, 0, 0)
        cached = self._pixmap_cache.get(cache_key)
        if cached is not None:
            return cached
        pixmap = QPixmap(path)
        if not pixmap.isNull():
            pixmap = pixmap.scaled(260, 260, Qt.KeepAspectRatio,
                                   Qt.SmoothTransformation)
            self._pixmap_cache[cache_key] = pixmap
            while len(self._pixmap_cache) > 32:
                self._pixmap_cache.pop(next(iter(self._pixmap_cache)))
        return pixmap

    def _image_bubble(self, path: str, outgoing: bool, ts: datetime) -> QFrame:
        frame = QFrame()
        frame.setObjectName("bubbleOut" if outgoing else "bubbleIn")
        box = QVBoxLayout(frame)
        box.setContentsMargins(5, 5, 5, 5)
        box.setSpacing(2)
        picture = QLabel()
        pixmap = self._pixmap_for(path)
        if pixmap.isNull():
            picture.setText("图片无法解码")
            picture.setObjectName("bubbleText")
        else:
            picture.setPixmap(pixmap)
        picture.setToolTip(path)
        picture.setCursor(Qt.PointingHandCursor)
        picture.mouseDoubleClickEvent = lambda event, target=path: self.open_path(target)
        box.addWidget(picture)
        stamp = QLabel(ts.strftime("%H:%M"))
        stamp.setObjectName("bubbleMeta")
        stamp.setAlignment(Qt.AlignRight)
        box.addWidget(stamp)
        frame.setMaximumWidth(320)
        return frame

    def _file_bubble(self, content: dict, outgoing: bool, ts: datetime) -> QFrame:
        """Non-image attachment: name, size, transfer state, double-click to open."""
        frame = QFrame()
        frame.setObjectName("bubbleOut" if outgoing else "bubbleIn")
        box = QVBoxLayout(frame)
        box.setContentsMargins(12, 10, 12, 8)
        box.setSpacing(2)
        head = QHBoxLayout()
        head.setSpacing(7)
        glyph = QLabel()
        glyph.setObjectName("fileGlyph")
        glyph.setPixmap(icon("file", PALETTES[self.theme]["icon"], 16).pixmap(16, 16))
        glyph.setAlignment(Qt.AlignTop)
        head.addWidget(glyph, 0)
        name = QLabel(str(content.get("name") or "文件"))
        name.setObjectName("bubbleText")
        name.setWordWrap(True)
        head.addWidget(name, 1)
        box.addLayout(head)
        state = content.get("state")
        detail = self.format_size(content.get("size", 0))
        if state is not None and int(state) != 2:
            detail += f" · {float(content.get('progress', 0)) * 100:.0f}%"
        meta = QLabel(detail)
        meta.setObjectName("bubbleMeta")
        box.addWidget(meta)
        path = content.get("path") or ""
        if path and Path(path).exists():
            frame.setToolTip(path + "\n双击打开")
            frame.setCursor(Qt.PointingHandCursor)
            frame.mouseDoubleClickEvent = lambda event, target=path: self.open_path(target)
        stamp = QLabel(ts.strftime("%H:%M"))
        stamp.setObjectName("bubbleMeta")
        stamp.setAlignment(Qt.AlignRight)
        box.addWidget(stamp)
        frame.setMaximumWidth(340)
        return frame

    def open_path(self, path: str):
        try:
            self._open_local(path)
        except OSError as exc:
            self.statusBar().showMessage(f"打不开：{exc}", 4000)

    def _bubble(self, content: str, outgoing: bool, ts: datetime,
                trust: str = "") -> QFrame:
        frame = QFrame()
        frame.setObjectName("bubbleOut" if outgoing else "bubbleIn")
        box = QVBoxLayout(frame)
        box.setContentsMargins(14, 9, 14, 7)
        box.setSpacing(2)
        text = QLabel(content)
        text.setWordWrap(True)
        text.setTextInteractionFlags(
            Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        text.setFocusPolicy(Qt.ClickFocus)
        text.setContextMenuPolicy(Qt.CustomContextMenu)
        text.customContextMenuRequested.connect(
            lambda _pos, label=text: self._bubble_menu(label, label))
        text.setObjectName("bubbleText")
        box.addWidget(text)
        # v2.9.0：未配对来源的文本会被收下并标记 unverified（官方桌面端没有
        # 配对入口，拒收等于让用户的消息凭空消失）。**必须让人看得出来**：
        # 这条消息的来源不在配对表里，别把它当可信设备发的。
        if trust == "unverified" and not outgoing:
            badge = QLabel("未验证设备 · 这条消息的来源尚未配对")
            badge.setObjectName("bubbleTrust")
            badge.setWordWrap(True)
            box.addWidget(badge)
        stamp = QLabel(ts.strftime("%H:%M"))
        stamp.setObjectName("bubbleMeta")
        stamp.setAlignment(Qt.AlignRight)
        box.addWidget(stamp)
        frame.setMaximumWidth(520)
        return frame

    # ---------- actions ----------

    def send_message(self):
        text = self.composer.toPlainText().strip()
        if not text or not self.current or self.current["kind"] not in ("device", "group"):
            return
        path = "/api/send-text" if self.current["kind"] == "device" else "/api/groups/send"
        key = "to" if self.current["kind"] == "device" else "group"
        self.run_action(lambda: self.api.post(path, {key: self.current["key"], "text": text}),
                        lambda _result: self.composer.clear())

    def choose_files(self, images_only=False):
        if not self.current or self.current["kind"] != "device":
            self.statusBar().showMessage("请选择一台设备后发送附件")
            return
        filt = "图片 (*.png *.jpg *.jpeg *.gif *.webp);;所有文件 (*)" if images_only else "所有文件 (*)"
        paths, _ = QFileDialog.getOpenFileNames(self, "选择要发送的文件", "", filt)
        if paths:
            self.run_action(lambda: self.api.post("/api/send-files",
                                                  {"to": self.current["key"], "paths": paths}))

    def send_clipboard(self):
        if not self.current or self.current["kind"] != "device":
            return
        text = QApplication.clipboard().text()
        if not text:
            self.statusBar().showMessage("剪贴板中没有文本")
            return
        self.run_action(lambda: self.api.post("/api/send-clipboard",
                                              {"to": self.current["key"], "text": text}))

    def show_more(self):
        menu = QMenu(self)
        kind = (self.current or {}).get("kind")
        if kind == "group":
            menu.addAction("群设置…", self.group_settings_dialog)
            menu.addSeparator()
        elif kind == "device":
            key = (self.current or {}).get("key")
            paired = key in set(self.payload.get("paired") or [])
            action = menu.addAction("已配对 · 无需再配" if paired else "与这台设备配对",
                                    self.pair_selected_device)
            action.setEnabled(not paired)
            auto = menu.addAction("自动连接：这台设备免确认")
            auto.setCheckable(True)
            auto.setChecked(self._device_auto_connect_on(key))
            auto.toggled.connect(
                lambda on, fp=key: self.set_device_auto_connect(fp, on))
            # 配对只给 message；exec/screen/control 必须在这里点一次（同一张表）。
            menu.addAction("设备授权…", lambda: self.device_trust_dialog(key))
            menu.addSeparator()
        menu.addAction("刷新会话", self.refresh)
        menu.addAction("查看传输任务", lambda: self.set_mode("transfers"))
        menu.addAction("设置与状态", lambda: self.set_mode("settings"))
        menu.exec(self.cursor().pos())

    def pair_selected_device(self):
        key = (self.current or {}).get("key")
        device = next((d for d in self.payload.get("devices") or []
                       if d.get("fingerprint") == key), None)
        if device is None:
            self.statusBar().showMessage("先选一台设备", 3000)
            return
        label = device.get("alias") or key[:8]
        self.statusBar().showMessage(f"正在向 {label} 发起配对，请在对方设备上确认…", 8000)
        # The daemon waits up to PAIR_TIMEOUT (32s) for a peer that may only
        # answer from a notification; a 30s client timeout would report
        # failure while the pair still succeeded a moment later.
        self.run_action(
            lambda: self.api.post("/api/pair", {"to": key}, timeout=45),
            lambda _result: self.statusBar().showMessage(f"已与 {label} 配对", 6000))

    def device_trust_dialog(self, fingerprint: str = "") -> None:
        """设备授权入口：配对只给 message，exec/screen/control 在这里点一次。

        写库走 `Store.grant/revoke_grant`（和 `flix trust` 同一条路），撤销后
        服务端下一次请求就 403 —— 不需要重启守护进程，也不另开授权通道。
        """
        key = str(fingerprint or "")
        if not key and (self.current or {}).get("kind") == "device":
            key = str((self.current or {}).get("key") or "")
        dialog = DeviceTrustDialog(fingerprint=key, parent=self)
        dialog.changed.connect(
            lambda: self.statusBar().showMessage(
                "授权已更新（对端下一次请求立即生效）", 5000))
        dialog.exec()

    # ---------- group management ----------

    def _member_label(self, fingerprint: str) -> str:
        for device in self.payload.get("devices") or []:
            if device.get("fingerprint") == fingerprint:
                return f"{device.get('alias') or fingerprint[:8]} · {device.get('ip') or '离线'}"
        return fingerprint[:8] + "（未知设备）"

    def group_settings_dialog(self):
        group_id = (self.current or {}).get("key")
        group = next((g for g in self.payload.get("groups") or []
                      if g.get("id") == group_id), None)
        if group is None:
            self.statusBar().showMessage("先选一个群组", 3000)
            return
        dialog = QDialog(self)
        dialog.setObjectName("groupDialog")
        dialog.setWindowTitle("群设置")
        dialog.setFixedWidth(460)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(10)

        caption = QLabel("群名称")
        caption.setObjectName("muted")
        layout.addWidget(caption)
        name_edit = QLineEdit(group.get("name") or "")
        name_edit.setPlaceholderText("群聊名称")
        layout.addWidget(name_edit)

        caption = QLabel("成员")
        caption.setObjectName("muted")
        layout.addWidget(caption)
        member_list = QListWidget()
        member_list.setObjectName("memberList")
        member_list.setMinimumHeight(140)
        layout.addWidget(member_list, 1)

        removed: set[str] = set()
        added: set[str] = set()

        def refresh_members():
            member_list.clear()
            for fingerprint in list(group.get("members") or []) + list(added):
                if fingerprint in removed or fingerprint in added:
                    continue
                item = QListWidgetItem(self._member_label(fingerprint))
                item.setData(Qt.UserRole, fingerprint)
                member_list.addItem(item)
            for fingerprint in added:
                item = QListWidgetItem(self._member_label(fingerprint) + " · 待添加")
                item.setData(Qt.UserRole, fingerprint)
                member_list.addItem(item)

        refresh_members()

        row = QHBoxLayout()
        add_button = QPushButton("添加成员…")
        remove_button = QPushButton("移出所选")

        def add_member():
            mine = set(group.get("members") or []) | added
            candidates = [(d.get("fingerprint"), d.get("alias") or d.get("fingerprint", "")[:8])
                          for d in self.payload.get("devices") or []
                          if d.get("fingerprint") and d["fingerprint"] not in mine
                          and d.get("fingerprint") in set(self.payload.get("paired") or [])]
            if not candidates:
                self.statusBar().showMessage("没有可添加的已配对设备", 4000)
                return
            from PySide6.QtWidgets import QInputDialog
            labels = [f"{alias}" for _fp, alias in candidates]
            choice, ok = QInputDialog.getItem(self, "添加成员", "选择已配对设备", labels, 0, False)
            if ok and choice:
                fingerprint = candidates[labels.index(choice)][0]
                added.add(fingerprint)
                refresh_members()

        def remove_selected():
            item = member_list.currentItem()
            if item is None:
                return
            fingerprint = item.data(Qt.UserRole)
            added.discard(fingerprint)
            removed.add(fingerprint)
            refresh_members()

        add_button.clicked.connect(add_member)
        remove_button.clicked.connect(remove_selected)
        row.addWidget(add_button)
        row.addWidget(remove_button)
        row.addStretch()
        layout.addLayout(row)

        actions = QHBoxLayout()
        hint = QLabel("改动会推送给所有在线成员")
        hint.setObjectName("muted")
        actions.addWidget(hint)
        actions.addStretch()
        cancel = QPushButton("取消")
        save = QPushButton("保存")
        save.setObjectName("primary")
        cancel.clicked.connect(dialog.reject)
        save.clicked.connect(dialog.accept)
        actions.addWidget(cancel)
        actions.addWidget(save)
        layout.addLayout(actions)

        if dialog.exec() != QDialog.Accepted:
            return
        payload = {
            "group": group_id,
            "name": name_edit.text().strip(),
            "add": sorted(added),
            "remove": sorted(removed),
        }
        if not payload["name"] and not payload["add"] and not payload["remove"]:
            return
        self.run_action(lambda: self.api.post("/api/groups/update", payload))

    def show_add_menu(self):
        menu = QMenu(self)
        menu.addAction("新建群组…", self.create_group_dialog)
        menu.addAction("手动添加设备…", self.manual_add_dialog)
        menu.addAction("显示连接二维码…", self.show_connect_qr)
        menu.addAction("设备授权…", lambda: self.device_trust_dialog())
        menu.exec(self.cursor().pos())

    def adb_pair_qr(self):
        """Official ADB pairing QR: the phone scans, then we pair and connect."""
        from .adb_wireless import pairing_payload
        from .model_gateway import qr_png
        payload, service, password = pairing_payload()
        try:
            png = qr_png(payload, scale=8)
        except Exception as exc:  # noqa: BLE001 - segno missing
            toast_hint(self, f"二维码渲染失败：{exc}")
            return
        pixmap = QPixmap()
        pixmap.loadFromData(png)
        dialog = QDialog(self)
        dialog.setWindowTitle("扫码配对 ADB")
        layout = QVBoxLayout(dialog)
        image = QLabel()
        image.setPixmap(pixmap)
        image.setAlignment(Qt.AlignCenter)
        layout.addWidget(image)
        tip = QLabel("手机：开发者选项 → 无线调试 → 使用二维码配对设备 → 扫这张码\n"
                     "扫完请停留在该界面，电脑会自动完成配对与连接")
        tip.setWordWrap(True)
        layout.addWidget(tip)
        done = QPushButton("完成")
        done.setObjectName("primaryBtn")
        done.clicked.connect(dialog.accept)
        layout.addWidget(done)
        self.run_action(
            lambda: self.api.post("/api/adb/pair",
                                  {"service": service, "password": password}),
            lambda result: toast_hint(
                self, f"已配对并连接 {result.get('serial', 'ADB 设备')}".strip()))
        dialog.exec()

    def wireless_adb_connect(self):
        """Discover the phone and connect without a QR or a typed address."""
        self.run_action(
            lambda: self.api.post("/api/adb/connect", {}),
            lambda result: toast_hint(
                self, f"已连接 {result.get('serial', 'ADB 设备')}".strip()))

    def show_connect_qr(self):
        """One scan: pair the phone and hand it the model-gateway endpoint."""
        from .model_gateway import pair_text, qr_png
        link = ""
        model = None
        fallback_note = ""
        try:
            data = self.api.get("/api/pair-link") or {}
            link = data.get("link") or ""
            model = data.get("model")
            token_in_qr = bool(model and model.get("base"))
        except ApiError:
            data = {}
        if not link:
            # An older daemon has no /api/pair-link. Still show something
            # scannable instead of an error, and say why it is different.
            link = pair_text(self._model_cfg())
            token_in_qr = "?token=" in link
            if not link:
                toast_hint(self, "没有可用的配对链接或手机可访问的局域网地址")
                return
            fallback_note = ("当前连接的本机服务版本较旧：这是模型网关地址码，"
                             "不是配对码。退出并重开 RelayDesk 后再生成即可。")
        try:
            png = qr_png(link)
        except Exception as exc:  # noqa: BLE001 - segno missing or encoder failure
            toast_hint(self, f"二维码渲染失败：{exc}")
            return
        pixmap = QPixmap()
        pixmap.loadFromData(png)
        dialog = QDialog(self)
        dialog.setWindowTitle("扫码连接设备")
        layout = QVBoxLayout(dialog)
        image = QLabel()
        image.setPixmap(pixmap)
        image.setAlignment(Qt.AlignCenter)
        layout.addWidget(image)
        if fallback_note:
            model_text = fallback_note
        elif model and not model.get("base"):
            model_text = "模型共享已开启，但没有检测到手机可访问的局域网地址"
        elif model and not model.get("listening"):
            model_text = f"模型网关已开启但未监听：{model['base']}（先启动模型共享）"
        elif model:
            model_text = f"同时下发模型网关：{model['base']}"
        else:
            model_text = "模型共享未开启：这次只配对；开启模型共享后重新扫码即可下发地址与令牌"
        tip = QLabel("手机打开 RelayDesk → 扫码添加设备\n" + model_text +
                     ("\n⚠ 这张码含模型令牌，等同密码：勿拍照、勿转发；泄露后点「重置令牌」"
                      if token_in_qr else ""))
        tip.setWordWrap(True)
        layout.addWidget(tip)
        done = QPushButton("完成")
        done.setObjectName("primaryBtn")
        done.clicked.connect(dialog.accept)
        layout.addWidget(done)
        dialog.exec()

    def create_group_dialog(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("新建群组")
        dialog.setFixedWidth(460)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(10)
        caption = QLabel("群名称")
        caption.setObjectName("muted")
        layout.addWidget(caption)
        name_edit = QLineEdit()
        name_edit.setPlaceholderText("例如：研发群")
        layout.addWidget(name_edit)
        caption = QLabel("勾选成员（只列已配对设备）")
        caption.setObjectName("muted")
        layout.addWidget(caption)
        member_list = QListWidget()
        member_list.setObjectName("memberList")
        member_list.setMinimumHeight(150)
        paired = set(self.payload.get("paired") or [])
        for device in self.payload.get("devices") or []:
            fingerprint = device.get("fingerprint")
            if fingerprint not in paired:
                continue
            item = QListWidgetItem(f"{device.get('alias') or fingerprint[:8]} · "
                                   f"{device.get('ip') or '离线'}")
            item.setData(Qt.UserRole, fingerprint)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked)
            member_list.addItem(item)
        if member_list.count() == 0:
            empty = QLabel("还没有已配对设备。先到设备页完成配对，群才能在两端同步。")
            empty.setObjectName("muted")
            empty.setWordWrap(True)
            layout.addWidget(empty)
        layout.addWidget(member_list, 1)
        actions = QHBoxLayout()
        actions.addStretch()
        cancel = QPushButton("取消")
        create = QPushButton("创建")
        create.setObjectName("primary")
        cancel.clicked.connect(dialog.reject)
        create.clicked.connect(dialog.accept)
        actions.addWidget(cancel)
        actions.addWidget(create)
        layout.addLayout(actions)

        if dialog.exec() != QDialog.Accepted:
            return
        name = name_edit.text().strip()
        if not name:
            self.statusBar().showMessage("群名称不能为空", 4000)
            return
        members = [member_list.item(i).data(Qt.UserRole)
                   for i in range(member_list.count())
                   if member_list.item(i).checkState() == Qt.Checked]
        self.run_action(
            lambda: self.api.post("/api/groups/create", {"name": name, "members": members}),
            lambda _result: self.set_mode("groups"))

    def manual_add_dialog(self):
        from PySide6.QtWidgets import QDialog, QDialogButtonBox
        dialog = QDialog(self)
        dialog.setWindowTitle("手动添加设备")
        dialog.setFixedWidth(400)
        layout = QVBoxLayout(dialog)
        note = QLabel("探测对端是否在线。配对请对可达设备执行 flix pair <ip:port>。")
        note.setObjectName("muted")
        note.setWordWrap(True)
        input_edit = QLineEdit()
        input_edit.setPlaceholderText("192.168.1.23:8891")
        layout.addWidget(note)
        layout.addWidget(input_edit)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("探测")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.Accepted:
            return
        raw = input_edit.text().strip()
        if not raw:
            return
        head, _, tail = raw.rpartition(":")
        ip = head or raw
        port = int(tail) if is_port_text(tail) else 8891
        self.run_action(lambda: self._probe_peer(ip, port))

    def _probe_peer(self, ip: str, port: int) -> dict:
        import asyncio
        from .channel import ping_v2
        from .config import Store, load_or_create_identity

        async def run():
            store = Store()
            try:
                ident = load_or_create_identity(store)
                return await ping_v2(ip, ident, port=port)
            finally:
                store.close()

        modal = asyncio.run(run())
        return {"ok": True, "alias": modal.get("alias", ""),
                "fingerprint": modal.get("fingerprint", ""),
                "hint": "设备可达；执行 flix pair 完成配对"}

    def populate_transfers(self):
        self.transfer_list.clear()
        files = [b for b in self.payload.get("bubbles") or [] if isinstance(b.get("content"), dict)]
        for bubble in files:
            data = bubble["content"]
            item = QListWidgetItem(
                f"▤  {data.get('name', '文件')}\n    {self.format_size(data.get('size', 0))} · "
                f"{float(data.get('progress', 0)) * 100:.0f}%")
            self.transfer_list.addItem(item)
        if not files:
            self.transfer_list.addItem("暂无文件传输")

    def populate_adb(self):
        self.adb_list.clear()
        devices = (self.payload.get("adb") or {}).get("devices", [])
        for device in devices:
            self.adb_list.addItem(
                f"{'●' if device.get('authorized') else '○'}  {device.get('model') or 'Android'}\n"
                f"    {device.get('serial')} · {device.get('state')}")
        if not devices:
            self.adb_list.addItem("未检测到 ADB 设备")

    def populate_remote(self):
        selected = self.remote_sessions.currentItem().data(Qt.UserRole) if self.remote_sessions.currentItem() else None
        self.remote_sessions.clear()
        for session in (self.payload.get("media") or {}).get("sessions", []):
            peer = session.get("receiver") if session.get("initiator") == self.self_id else session.get("initiator")
            item = QListWidgetItem(
                f"{session.get('state')} · {str(peer)[:12]} · "
                f"{', '.join(session.get('approved') or session.get('requested', []))}\n"
                f"    {media_metrics_text(session)} · "
                f"{media_error_text(session.get('last_error'))}")
            item.setData(Qt.UserRole, session.get("callId"))
            self.remote_sessions.addItem(item)
            if item.data(Qt.UserRole) == selected:
                self.remote_sessions.setCurrentItem(item)
        self.update_remote_actions()

    def selected_remote(self):
        item = self.remote_sessions.currentItem()
        call_id = item.data(Qt.UserRole) if item else None
        return next((s for s in (self.payload.get("media") or {}).get("sessions", [])
                     if s.get("callId") == call_id), None)

    def request_remote(self):
        target = self.current["key"] if self.current and self.current["kind"] == "device" else None
        if not target:
            self.statusBar().showMessage("请选择一台设备")
            return
        caps = ["view"] + (["control"] if self.remote_control.isChecked() else [])
        self.workspace_stack.setCurrentIndex(self.PAGE_INDEX["remote"])
        self._set_page_header("远程会话", "只显示被批准观看的设备画面 · Esc 返回对话", "⌁")
        self._show_chat_actions(False)
        self.run_action(lambda: self.api.post("/api/media/request",
                                              {"deviceId": target, "capabilities": caps}))

    def decide_remote(self, caps):
        session = self.selected_remote()
        if session:
            caps = [cap for cap in caps if cap in session.get("requested", [])]
            self.run_action(lambda: self.api.post("/api/media/decision",
                                                  {"callId": session["callId"],
                                                   "approve": True, "capabilities": caps}))

    def deny_selected_remote(self):
        session = self.selected_remote()
        if session:
            self.run_action(lambda: self.api.post("/api/media/decision",
                                                  {"callId": session["callId"], "approve": False}))

    def connect_selected_remote(self):
        session = self.selected_remote()
        if session:
            self.run_action(lambda: self.api.post("/api/media/offer", {"callId": session["callId"]}))

    def revoke_selected_remote(self):
        session = self.selected_remote()
        if session:
            self.run_action(lambda: self.api.post("/api/media/revoke", {"callId": session["callId"]}))

    def update_remote_actions(self):
        session = self.selected_remote()
        pending = bool(session and session.get("state") == "pending" and session.get("receiver") == self.self_id)
        approved = bool(session and session.get("state") == "approved" and session.get("initiator") == self.self_id)
        active = bool(session and session.get("state") == "active")
        self.approve_view.setEnabled(pending)
        self.approve_control.setEnabled(pending and "control" in session.get("requested", []))
        self.deny_remote.setEnabled(pending)
        self.connect_remote.setEnabled(approved)
        self.revoke_remote.setEnabled(bool(session and session.get("state") not in ("closed", "denied", "expired")))
        if session:
            self.remote_status.setText(
                f"{session.get('state')} · 请求 {', '.join(session.get('requested', []))} · "
                f"批准 {', '.join(session.get('approved', [])) or '无'}\n"
                f"{media_metrics_text(session)} · "
                f"{media_error_text(session.get('last_error'))}")
            if active:
                self.load_snapshot(session["callId"])

    def load_snapshot(self, call_id):
        try:
            pixmap = QPixmap()
            if pixmap.loadFromData(self.api.bytes(f"/api/media/{call_id}/snapshot")):
                self.remote_preview.setPixmap(pixmap.scaled(
                    self.remote_preview.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))
        except ApiError:
            self.remote_preview.setText("正在等待远端画面…")

    def run_action(self, fn, on_success=None):
        if self.action_worker and self.action_worker.isRunning():
            self.statusBar().showMessage("上一项操作仍在进行")
            return
        self.action_worker = ApiThread(fn)
        self.action_worker.result.connect(lambda result: self.action_done(result, on_success))
        self.action_worker.failed.connect(self.fail)
        self.action_worker.start()

    def action_done(self, result, on_success):
        if getattr(self, "_closing", False):
            return  # 关窗后才到的排队结果：不许再弹框/停 daemon/改界面
        if isinstance(result, dict) and result.get("ok") is False:
            self.statusBar().showMessage(result.get("detail") or result.get("error", "操作失败"))
            return
        if on_success:
            on_success(result)
        self.statusBar().showMessage("操作已完成")
        self.refresh()

    def fail(self, detail):
        # 关窗之后到达的失败信号（排队连接 + 慢请求）不许再起探测线程：
        # 那时窗口正在销毁，新线程一起来就没人收了。
        if getattr(self, "_closing", False):
            return
        self.connection_dot.setProperty("online", False)
        self.connection_dot.style().unpolish(self.connection_dot)
        self.connection_dot.style().polish(self.connection_dot)
        # 8898 may be the OFFICIAL Flix Desktop API (it answers /api/self but
        # has no /api/overview). Before declaring offline, probe the candidate
        # ports for a real flixcli service.
        self.offline_mode = True
        self.statusBar().showMessage("无法连接 flixd：" + detail + "（正在探测候选端口…）")
        self._discovery_worker = ApiThread(lambda: LocalApi.discover(self.api_port))
        self._discovery_worker.result.connect(self._discovery_done)
        self._discovery_worker.start()

    def _discovery_done(self, found):
        if getattr(self, "_closing", False):
            return  # 关窗后才到的探测结果：既不复用也不自动拉起 daemon
        if found is not None:
            self.api = found
            self.api_port = int(found.base.rsplit(":", 1)[-1])
            self.offline_mode = False
            self.statusBar().showMessage(f"已连接本机服务 :{self.api_port}")
            self.refresh()
            return
        if not getattr(self, "_auto_start_tried", False):
            # One software = double-click and it works. Spawn the background
            # service once by itself; the offline page stays as the fallback
            # when that fails, with the manual button still there.
            self._auto_start_tried = True
            self.start_local_daemon()
            return
        self.workspace_stack.setCurrentIndex(6)
        self.statusBar().showMessage(
            "未连接本机服务，可从下方一键启动（与原生 Flix 端口共存）")

    def eventFilter(self, watched, event):
        timeline = getattr(self, "timeline", None)
        if timeline is not None and watched in (
                timeline, timeline.viewport(), timeline.verticalScrollBar()):
            if event.type() in (QEvent.Wheel, QEvent.KeyPress) or (
                    event.type() in (QEvent.MouseButtonPress, QEvent.MouseMove)
                    and event.buttons()):
                self._user_scrolled = True
        if watched is self.composer and event.type() == QEvent.KeyPress:
            if event.key() in (Qt.Key_Return, Qt.Key_Enter):
                # 回车直接发送；Shift+回车换行。Ctrl+回车保留为发送的旧习惯。
                # 输入法组词时的回车由 IME 自己消费，不会走到这里。
                if not (event.modifiers() & Qt.ShiftModifier):
                    self.send_message(); return True
        if watched is self.composer and event.type() in (QEvent.FocusIn, QEvent.FocusOut):
            # QSS has no :focus-within, so the composer shell is flagged by hand.
            frame = getattr(self, "composer_frame", None)
            if frame is not None:
                frame.setProperty("active", event.type() == QEvent.FocusIn)
                frame.style().unpolish(frame)
                frame.style().polish(frame)
        if watched is getattr(self, "remote_preview", None):
            session = self.selected_remote()
            allowed = bool(session and session.get("state") == "active" and
                           "control" in session.get("approved", []))
            if not allowed:
                return False
            payload = self.control_event(event)
            if payload:
                self.run_action(lambda: self.api.post("/api/media/control",
                                                       {"callId": session["callId"], "event": payload}))
                return True
        return super().eventFilter(watched, event)

    def control_event(self, event):
        self.media_seq += 1
        base = {"v": 1, "seq": self.media_seq}
        if event.type() == QEvent.MouseMove:
            pos = event.position()
            return {**base, "kind": "pointer",
                    "x": max(0.0, min(1.0, pos.x() / max(1, self.remote_preview.width()))),
                    "y": max(0.0, min(1.0, pos.y() / max(1, self.remote_preview.height())))}
        if event.type() in (QEvent.MouseButtonPress, QEvent.MouseButtonRelease):
            names = {Qt.LeftButton: "left", Qt.RightButton: "right", Qt.MiddleButton: "middle"}
            if event.button() in names:
                return {**base, "kind": "button", "button": names[event.button()],
                        "action": "down" if event.type() == QEvent.MouseButtonPress else "up"}
        if event.type() == QEvent.Wheel:
            return {**base, "kind": "wheel", "delta": max(-1200, min(1200, event.angleDelta().y()))}
        if event.type() in (QEvent.KeyPress, QEvent.KeyRelease):
            if event.modifiers() != Qt.NoModifier or event.isAutoRepeat():
                return None
            names = {Qt.Key_Backspace: "backspace", Qt.Key_Tab: "tab", Qt.Key_Return: "enter",
                     Qt.Key_Enter: "enter", Qt.Key_Escape: "escape", Qt.Key_Space: "space",
                     Qt.Key_PageUp: "pageup", Qt.Key_PageDown: "pagedown", Qt.Key_End: "end",
                     Qt.Key_Home: "home", Qt.Key_Left: "left", Qt.Key_Up: "up",
                     Qt.Key_Right: "right", Qt.Key_Down: "down", Qt.Key_Insert: "insert",
                     Qt.Key_Delete: "delete"}
            key = names.get(event.key())
            if key is None and Qt.Key_A <= event.key() <= Qt.Key_Z:
                key = chr(event.key()).lower()
            if key is None and Qt.Key_0 <= event.key() <= Qt.Key_9:
                key = chr(event.key())
            if key is None and Qt.Key_F1 <= event.key() <= Qt.Key_F12:
                key = f"f{event.key() - Qt.Key_F1 + 1}"
            if key:
                return {**base, "kind": "key", "key": key,
                        "action": "down" if event.type() == QEvent.KeyPress else "up"}
        return None

    @staticmethod
    def format_size(value):
        size = float(value or 0)
        for unit in ("B", "KB", "MB", "GB"):
            if size < 1024 or unit == "GB":
                return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
            size /= 1024


def toast_hint(parent, text: str):
    parent.statusBar().showMessage(text)


def main(argv: list[str] | None = None, *, api_port: int = 8898) -> int:
    # 无控制台启动（pythonw / PyInstaller --noconsole）时 stdout/stderr 是 None：
    # 先补一个黑洞 sink，后面所有 print/flush 都不会再崩（2026-11-30 现场崩溃）。
    ensure_std_streams()
    app = QApplication(argv or sys.argv)
    app.setApplicationName("RelayDesk")
    app.setWindowIcon(logo_icon())
    app.setStyle("Fusion")
    app.setFont(QFont("Microsoft YaHei UI", 9))
    # Snapshot before the window maps, or the material would contain itself.
    # macOS re-grabs it on a timer afterwards (see _refresh_glass_source).
    snapshot = desktop_snapshot() if sys.platform in ("win32", "darwin") else None
    window = MainWindow(api_port, snapshot=snapshot)
    window.setWindowIcon(logo_icon())
    window.show()
    # After the window is on screen, never before: the launch check must not
    # delay first paint, and tests that construct MainWindow directly stay
    # offline (the check only lives here, not in __init__).
    QTimer.singleShot(3000, window.auto_check_updates)
    # Sharing switched on in a previous run must come back by itself: a
    # restart used to leave the gateway down until the user toggled the box,
    # and the peer's "cannot connect" then had no visible cause.
    QTimer.singleShot(6000, window.auto_start_model_gateway)
    # A window with no material used to fail silently. Set RELAYDESK_GLASS_DIAG
    # to a file path to dump why; only diagnostics, never product behaviour.
    diag = os.environ.get("RELAYDESK_GLASS_DIAG")
    if diag:
        def _dump():
            root = window.glass_root
            try:
                with open(diag, "w", encoding="utf-8") as fh:
                    fh.write(f"snapshot={snapshot is not None}\n")
                    fh.write(f"platform={sys.platform}\n")
                    fh.write(f"has_source={root.has_source()}\n")
                    fh.write(f"enabled={root._enabled}\n")
                    fh.write(f"glass={window.glass}\n")
                    fh.write(f"visible={window._glass_visible()}\n")
                    fh.write(f"size={root.size().width()}x{root.size().height()}\n")
                    fh.write(f"cache={root._cache}\n")
                    fh.write(f"error={getattr(root, '_last_error', None)}\n")
                    fh.write(f"native={getattr(window, '_native_glass', None)}\n")
            except OSError:
                pass
        QTimer.singleShot(2500, _dump)
    code = app.exec()
    # Qt aborts (SIGABRT "QThread: Destroyed while thread is still running")
    # when an interpreter-teardown destroys a QThread wrapper that is still
    # alive — quitting during the launch update check hit exactly that.
    # Join what we can within ONE shared deadline (per-thread waits used to add
    # up to tens of seconds), then leave without running those destructors.
    _join_threads_bounded(window.live_threads(), budget=2.0)
    _join_threads_bounded(list(_LINGERING_WORKERS), budget=1.0)
    # 无控制台启动（pythonw / --noconsole）时 sys.stdout 是 None，
    # 这里以前只吞 OSError，于是退出时抛 AttributeError 崩在最后一帧。
    # flush_quietly 同时容忍 None 与任意异常（退出路径绝不能再抛）。
    flush_quietly(sys.stdout, sys.stderr)
    os._exit(int(code))


PREFS_FILE = Path.home() / ".relaydesk_gui.json"


PALETTES = {
    # Restrained jade-tinted neutrals with a five-step depth ladder
    # (bg -> bg_side -> surface -> surface_hi -> surface_2). Text tones are
    # chosen so every QSS pair clears WCAG AA; tests/test_gui_theme.py holds
    # that line.
    "dark": {
        "bg": "#0b0f0e", "bg_deep": "#070b0a",
        "bg_rail": "#0e1312", "bg_side": "#101615",
        "surface": "#161d1b", "surface_hi": "#1c2422",
        "surface_2": "#212a27", "surface_3": "#263230",
        "border": "#232d2a", "border_soft": "#1b2321", "border_hi": "#33403b",
        "text": "#edf3f0", "text_dim": "#bcc9c3", "muted": "#94a49d",
        "accent": "#35b98d", "accent_hi": "#43cfa0", "accent_press": "#2aa17a",
        "bubble_end": "#31b087",
        "accent_soft": "rgba(53,185,141,0.13)",
        "accent_line": "rgba(53,185,141,0.34)",
        "accent_edge": "rgba(255,255,255,0.09)",
        "on_accent": "#05130e", "on_accent_meta": "rgba(5,19,14,0.76)",
        "danger": "#e2665b", "danger_hi": "#ef7b70",
        "online": "#4fd3a3", "offline": "#61716a",
        "menu_bg": "#18201e", "header_bg": "rgba(11,15,14,0.88)",
        "scroll": "#2d3a35", "scroll_hi": "#3f4e48",
        "icon": "#93a69d", "glow": "rgba(53,185,141,0.38)",
        "shadow": "#000000", "shadow_alpha": "70",
    },
    "light": {
        "bg": "#f3f2ee", "bg_deep": "#eae8e2",
        "bg_rail": "#eeece7", "bg_side": "#f8f7f3",
        "surface": "#ffffff", "surface_hi": "#f5f3ee",
        "surface_2": "#ece9e2", "surface_3": "#e4e0d8",
        "border": "#dedad1", "border_soft": "#eae7df", "border_hi": "#c8c3b7",
        "text": "#191f1c", "text_dim": "#3f4c46", "muted": "#5d6a64",
        "accent": "#12795b", "accent_hi": "#0f6b50", "accent_press": "#0a5a43",
        "bubble_end": "#117556",
        "accent_soft": "rgba(18,121,91,0.10)",
        "accent_line": "rgba(18,121,91,0.26)",
        "accent_edge": "rgba(0,0,0,0.05)",
        "on_accent": "#ffffff", "on_accent_meta": "rgba(255,255,255,0.90)",
        "danger": "#b44a41", "danger_hi": "#a03e36",
        "online": "#12795b", "offline": "#79837d",
        "menu_bg": "#ffffff", "header_bg": "rgba(243,242,238,0.90)",
        "scroll": "#cfcac0", "scroll_hi": "#b4afa2",
        "icon": "#5d6a64", "glow": "rgba(18,121,91,0.22)",
        "shadow": "#3a3a2e", "shadow_alpha": "46",
    },
}

# Radius and type ramps: QSS has no variables, so styles_for() injects these.
SCALE = {
    "r_xs": "6px", "r_sm": "8px", "r_md": "10px", "r_lg": "14px",
    "r_xl": "18px", "r_pill": "999px",
    "fs_xs": "10.5px", "fs_sm": "11.5px", "fs_md": "12.5px",
    "fs_base": "13px", "fs_lg": "15px", "fs_display": "19px",
    "fs_xl": "20px",
}


def palette_for(theme: str) -> QPalette:
    """Qt palette for the parts QSS does not reach (menus, dialogs, tooltips)."""
    t = PALETTES["light" if theme == "light" else "dark"]
    pal = QPalette()
    pal.setColor(QPalette.Window, QColor(t["bg"]))
    pal.setColor(QPalette.WindowText, QColor(t["text"]))
    pal.setColor(QPalette.Base, QColor(t["surface"]))
    pal.setColor(QPalette.AlternateBase, QColor(t["bg_side"]))
    pal.setColor(QPalette.Text, QColor(t["text"]))
    pal.setColor(QPalette.Button, QColor(t["surface"]))
    pal.setColor(QPalette.ButtonText, QColor(t["text"]))
    pal.setColor(QPalette.ToolTipBase, QColor(t["menu_bg"]))
    pal.setColor(QPalette.ToolTipText, QColor(t["text"]))
    pal.setColor(QPalette.PlaceholderText, QColor(t["muted"]))
    pal.setColor(QPalette.Highlight, QColor(t["accent"]))
    pal.setColor(QPalette.HighlightedText, QColor(t["on_accent"]))
    pal.setColor(QPalette.Link, QColor(t["accent"]))
    pal.setColor(QPalette.BrightText, QColor(t["danger"]))
    pal.setColor(QPalette.Disabled, QPalette.Text, QColor(t["muted"]))
    pal.setColor(QPalette.Disabled, QPalette.WindowText, QColor(t["muted"]))
    pal.setColor(QPalette.Disabled, QPalette.ButtonText, QColor(t["muted"]))
    return pal


def apply_shadow(widget: QWidget, *, blur: int = 22, dy: int = 6,
                 alpha: int | None = None, theme: str = "dark") -> None:
    """Soft elevation for surfaces QSS cannot shade.

    Qt stylesheets have no box-shadow, which is why flat QSS apps read as
    "unfinished"; a large, low-alpha blur under the raised surfaces gives the
    depth ladder something to sit on. Keep this to a handful of widgets —
    every effect forces an offscreen paint pass.
    """
    t = PALETTES["light" if theme == "light" else "dark"]
    effect = QGraphicsDropShadowEffect(widget)
    effect.setBlurRadius(blur)
    effect.setOffset(0, dy)
    shadow = QColor(t["shadow"])
    shadow.setAlpha(int(t["shadow_alpha"]) if alpha is None else alpha)
    effect.setColor(shadow)
    widget.setGraphicsEffect(effect)


def _check_icon_rule(theme: str) -> str:
    """Tick glyph for QCheckBox::indicator:checked.

    QSS cannot draw a checkmark and the frozen build ships no Qt resource, so
    the glyph is rendered once into the temp dir and referenced by absolute
    path. A failure is non-fatal: the indicator still fills with the accent
    colour, just without the tick.
    """
    if QApplication.instance() is None:
        return ""
    color = PALETTES["light" if theme == "light" else "dark"]["on_accent"]
    path = Path(tempfile.gettempdir()) / "relaydesk-ui" / f"check-{color.lstrip('#')}.png"
    try:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            pixmap = QPixmap(16, 16)
            pixmap.fill(Qt.transparent)
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.Antialiasing)
            pen = QPen(QColor(color))
            pen.setWidthF(2.0)
            pen.setCapStyle(Qt.RoundCap)
            pen.setJoinStyle(Qt.RoundJoin)
            painter.setPen(pen)
            painter.drawPolyline([QPointF(3.4, 8.3), QPointF(6.6, 11.5),
                                  QPointF(12.6, 4.7)])
            painter.end()
            pixmap.save(str(path), "PNG")
        return f"image: url({path.as_posix()});"
    except Exception:  # noqa: BLE001 - a missing tick must not break the theme
        return ""


# Liquid-glass layering is applied to the whole window, not just the
# functional rail: the reference look (macOS 26 / Windows 11 Mica) puts the
# same material behind message lists, cards and the composer. Depth comes from
# alpha, not from opaque sheets — the rail is lightest, content sits at a
# heavier fill so 10-11 px body text keeps its contrast over a bright desktop.
GLASS_ALPHA = {
    "dark": {"bg_rail": 88, "bg_side": 128, "bg_content": 104},
    "light": {"bg_rail": 132, "bg_side": 168, "bg_content": 142},
}
# With the DWM Acrylic surface the blur and tint already come from the system,
# so the panes only need enough fill to keep text legible — anything heavier
# hides the material the user asked for.
GLASS_ALPHA_NATIVE = {
    "dark": {"bg_rail": 64, "bg_side": 118, "bg_content": 92},
    "light": {"bg_rail": 96, "bg_side": 148, "bg_content": 124},
}
# Vibrancy tint. The material composites translucent tint over the desktop, so
# a bright window behind a dark sidebar used to lift secondary text to ~3:1.
# Tinting the dark layer near-black (as macOS does) keeps 10-11 px text above
# 4.5:1; the light layer goes white for the same reason against dark windows.
GLASS_TINT = {
    "dark": {"bg_rail": "#000000", "bg_side": "#000000",
             "bg_content": "#000000"},
    "light": {"bg_rail": "#ffffff", "bg_side": "#ffffff",
              "bg_content": "#ffffff"},
}


def _rgba(color: str, alpha: int) -> str:
    value = QColor(color)
    return (f"rgba({value.red()}, {value.green()}, {value.blue()}, "
            f"{max(0, min(255, alpha)) / 255:.3f})")


def _glass_sheet(theme: str, native: bool = False) -> str:
    name = "light" if theme == "light" else "dark"
    tint = GLASS_TINT[name]
    alpha = (GLASS_ALPHA_NATIVE if native else GLASS_ALPHA)[name]
    rail = _rgba(tint["bg_rail"], alpha["bg_rail"])
    side = _rgba(tint["bg_side"], alpha["bg_side"])
    content = _rgba(tint["bg_content"], alpha["bg_content"])
    return f"""
QFrame#rail {{ background: {rail}; }}
QFrame#sidebar {{ background: {side}; }}
QFrame#titleBar {{ background: {rail}; }}
QStatusBar {{ background: {rail}; }}
/* The content plane carries the same material: the window and each page stop
   painting an opaque sheet, while the workspace keeps one translucent fill so
   the blurred desktop stays visible behind message lists and settings without
   washing out body text. Card-like surfaces use the heavier fill. */
QWidget#rootWindow, QWidget#page {{ background: transparent; }}
QFrame#workspace {{ background: {content}; }}
QFrame#sessionHeader {{ background: {rail}; }}
QFrame#composer, QFrame#settingsCard {{ background: {side}; }}
QListWidget#contentList {{ background: {rail}; }}
QLabel#mediaPreview {{ background: {content}; }}
"""


def styles_for(theme: str, glass: bool = False, native: bool = False) -> str:
    """One authored sheet for both themes, filled from explicit tokens.

    With ``glass`` the panes that sit over the blurred backdrop turn
    translucent; ``native`` means DWM draws the blur, so the panes stay lighter.
    """
    tokens = dict(PALETTES["light" if theme == "light" else "dark"])
    tokens.update(SCALE)
    tokens["font_stack"] = FONT_STACK
    tokens["check_rule"] = _check_icon_rule(theme)
    sheet = Template(STYLES).substitute(tokens)
    return sheet + _glass_sheet(theme, native) if glass else sheet


STYLES = """
* { font-family: $font_stack; }

/* ---------------------------------------------------------------- window */
QWidget#glassRoot { background: transparent; }
QWidget#rootWindow, QWidget#page {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                                stop:0 $bg, stop:1 $bg_deep);
    color: $text;
}
QDialog { background: $bg; color: $text; }

/* -------------------------------------------------------------- titlebar */
QFrame#titleBar { background: $bg_rail; border-bottom: 1px solid $border; }
QLabel#titleName { color: $text_dim; font-size: $fs_sm; font-weight: 600; }
QPushButton#winBtn, QPushButton#closeBtn {
    background: transparent; border: 0; border-radius: 0;
}
QPushButton#winBtn:hover { background: $surface_hi; }
QPushButton#winBtn:pressed { background: $surface_2; }
QPushButton#closeBtn:hover { background: $danger; }
QPushButton#closeBtn:pressed { background: $danger_hi; }

/* ----------------------------------------------------------- update banner */
QFrame#updateBanner {
    background: $accent_soft;
    border-bottom: 1px solid $accent_line;
}
QLabel#updateBannerMark { color: $accent; font-size: $fs_lg; font-weight: 700; }
QLabel#updateBannerText { color: $text; font-size: $fs_md; }

/* ------------------------------------------------------------------ rail */
QFrame#rail { background: $bg_rail; border-right: 1px solid $border; }
QPushButton#railButton {
    background: transparent; border: 1px solid transparent; border-radius: $r_md;
}
QPushButton#railButton:hover { background: $surface_hi; border-color: $border; }
QPushButton#railButton:checked {
    background: $accent_soft; border-color: $accent_line;
}
QPushButton#railButton:focus { border-color: $accent; }
QLabel#connectionDot { color: $offline; font-size: $fs_xs; }
QLabel#connectionDot[online="true"] { color: $online; }

/* --------------------------------------------------------------- sidebar */
QFrame#sidebar { background: $bg_side; border-right: 1px solid $border; }
QLabel#brand { color: $text; font-size: $fs_lg; font-weight: 700; }
QLabel#brandSub { color: $muted; font-size: $fs_sm; }
QLabel#sidebarTitle {
    color: $muted; font-size: $fs_xs; font-weight: 700; padding: 6px 2px 0 2px;
}
QPushButton#roundBtn {
    background: $surface; border: 1px solid $border; border-radius: $r_sm;
}
QPushButton#roundBtn:hover { background: $surface_hi; border-color: $border_hi; }
QPushButton#roundBtn:pressed { background: $surface_2; }
QPushButton#roundBtn:focus { border-color: $accent; }
QPushButton#roundBtn:disabled { background: transparent; border-color: $border_soft; }

QLineEdit#search, QLineEdit#sessionSearch {
    background: $surface; color: $text; border: 1px solid $border;
    border-radius: $r_sm; padding: 7px 10px; font-size: $fs_md;
    selection-background-color: $accent; selection-color: $on_accent;
}
QLineEdit#search:hover, QLineEdit#sessionSearch:hover { border-color: $border_hi; }
QLineEdit#search:focus, QLineEdit#sessionSearch:focus {
    border-color: $accent; background: $surface;
}
QLineEdit#search:disabled, QLineEdit#sessionSearch:disabled { color: $muted; }

QListWidget#entityList { background: transparent; border: 0; outline: 0; }
QListWidget#entityList::item {
    color: $text; margin: 2px 0; border-radius: $r_md;
    border: 1px solid transparent;
}
QListWidget#entityList::item:hover { background: $surface_hi; border-color: $border; }
QListWidget#entityList::item:selected {
    background: $accent_soft; border-color: $accent_line;
}
QFrame#entityCard { background: transparent; }
QLabel#entityName { color: $text; font-size: $fs_base; font-weight: 600; }
QLabel#entitySub { color: $muted; font-size: $fs_sm; }
QLabel#onlineDot { color: $online; font-size: $fs_xs; }
QLabel#offlineDot { color: $offline; font-size: $fs_xs; }

/* ------------------------------------------------------------- workspace */
QFrame#workspace { background: $bg; }
QFrame#sessionHeader { background: $bg; border-bottom: 1px solid $border; }
QLabel#sessionTitle { color: $text; font-size: $fs_lg; font-weight: 600; }
QLabel#muted { color: $muted; font-size: $fs_sm; }
QLabel#pageTitle { color: $text; font-size: $fs_xl; font-weight: 700; }
QLabel#emptyTitle { color: $text; font-size: $fs_display; font-weight: 600; }
QLabel#emptyNote { color: $muted; font-size: $fs_md; }
QFrame#haloBadge {
    background: qradialgradient(cx:0.5, cy:0.5, radius:0.72, fx:0.5, fy:0.5,
                                stop:0 $glow, stop:1 transparent);
    border: 1px solid $border; border-radius: $r_pill;
}
QFrame#headerToolbar {
    background: $surface; border: 1px solid $border; border-radius: $r_md;
}
QPushButton#headerBtn {
    background: transparent; border: 1px solid transparent; border-radius: $r_sm;
}
QPushButton#headerBtn:hover { background: $surface_hi; border-color: $border; }
QPushButton#headerBtn:pressed { background: $surface_2; }
QPushButton#headerBtn:focus { border-color: $accent; }

/* -------------------------------------------------------------- timeline */
QScrollArea#timeline { background: transparent; border: 0; }
QWidget#timelineCanvas { background: transparent; }
QFrame#dayRule { background: $border_soft; border: 0; max-height: 1px; }
QLabel#daySeparator {
    color: $muted; font-size: $fs_xs; font-weight: 600;
    background: $surface; border: 1px solid $border; border-radius: $r_pill;
    padding: 3px 12px;
}
QLabel#timelineEmpty { color: $muted; font-size: $fs_base; padding: 48px 0; }

QFrame#bubbleOut {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                                stop:0 $accent, stop:1 $bubble_end);
    border: 1px solid $accent_edge; border-radius: $r_lg;
    border-bottom-right-radius: 5px;
}
QFrame#bubbleIn {
    background: $surface; border: 1px solid $border; border-radius: $r_lg;
    border-bottom-left-radius: 5px;
}
QLabel#bubbleText { color: $text; font-size: $fs_base; }
QFrame#bubbleOut QLabel#bubbleText { color: $on_accent; }
QLabel#bubbleMeta { color: $muted; font-size: $fs_xs; }
QFrame#bubbleOut QLabel#bubbleMeta { color: $on_accent_meta; }

/* -------------------------------------------------------------- composer */
QFrame#composer {
    background: $surface; border: 1px solid $border; border-radius: $r_lg;
}
QFrame#composer[active="true"] { border-color: $accent; }
QTextEdit#composerEdit {
    background: transparent; border: 0; color: $text; font-size: $fs_base;
    selection-background-color: $accent; selection-color: $on_accent;
}
QPushButton#chipBtn {
    background: transparent; border: 1px solid $border; border-radius: $r_sm;
}
QPushButton#chipBtn:hover { background: $surface_hi; border-color: $border_hi; }
QPushButton#chipBtn:pressed { background: $surface_2; }
QPushButton#chipBtn:focus { border-color: $accent; }
QPushButton#newMsgPill {
    background: $accent; color: $on_accent; border: 1px solid $accent_edge;
    border-radius: $r_pill; padding: 5px 14px;
    font-size: $fs_sm; font-weight: 600;
}
QPushButton#newMsgPill:hover { background: $accent_hi; }
QPushButton#newMsgPill:focus { border-color: $on_accent; }

/* --------------------------------------------------------------- buttons */
QPushButton {
    background: $surface; color: $text; border: 1px solid $border;
    border-radius: $r_sm; padding: 7px 12px; font-size: $fs_md;
}
QPushButton:hover { background: $surface_hi; border-color: $border_hi; }
QPushButton:pressed { background: $surface_2; }
QPushButton:disabled { color: $muted; border-color: $border_soft; background: transparent; }
QPushButton:focus { border-color: $accent; }

QPushButton#sendButton, QPushButton#primaryBtn {
    background: $accent; color: $on_accent; border: 1px solid $accent_edge;
    border-radius: $r_sm; font-weight: 600;
}
QPushButton#sendButton { padding: 8px 18px; font-size: $fs_md; }
QPushButton#primaryBtn { padding: 9px 18px; font-size: $fs_md; }
QPushButton#sendButton:hover, QPushButton#primaryBtn:hover { background: $accent_hi; }
QPushButton#sendButton:pressed, QPushButton#primaryBtn:pressed { background: $accent_press; }
QPushButton#sendButton:disabled, QPushButton#primaryBtn:disabled {
    background: $surface_2; color: $muted; border-color: $border;
}
QPushButton#sendButton:focus, QPushButton#primaryBtn:focus { border-color: $on_accent; }
QPushButton#secondaryButton {
    background: transparent; color: $text_dim; border: 1px solid $border;
    border-radius: $r_sm; padding: 8px 14px; font-size: $fs_md;
}
QPushButton#secondaryButton:hover {
    background: $surface_hi; border-color: $border_hi; color: $text;
}
QPushButton#secondaryButton:pressed { background: $surface_2; }
QPushButton#secondaryButton:disabled { color: $muted; border-color: $border_soft; }

/* ----------------------------------------------------------------- lists */
QListWidget#contentList {
    background: $surface; color: $text; border: 1px solid $border;
    border-radius: $r_md; padding: 6px; outline: 0;
}
QListWidget#contentList::item {
    padding: 10px 12px; border-radius: $r_sm; color: $text;
}
QListWidget#contentList::item:hover { background: $surface_hi; }
QListWidget#contentList::item:selected { background: $accent_soft; color: $text; }

/* ------------------------------------------------------- cards and forms */
QFrame#settingsCard {
    background: $surface; border: 1px solid $border; border-radius: $r_md;
}
QLabel#settingsText { color: $text_dim; font-size: $fs_md; }
QLabel#mediaPreview {
    background: $bg_rail; color: $muted; border: 1px solid $border;
    border-radius: $r_md;
}
QCheckBox { color: $text_dim; spacing: 8px; font-size: $fs_md; }
QCheckBox:hover { color: $text; }
QCheckBox:disabled { color: $muted; }
QCheckBox::indicator {
    width: 16px; height: 16px; border-radius: 5px;
    border: 1px solid $border_hi; background: $surface;
}
QCheckBox::indicator:hover { border-color: $accent; }
QCheckBox::indicator:checked {
    background: $accent; border-color: $accent; $check_rule
}
QCheckBox::indicator:checked:hover { background: $accent_hi; border-color: $accent_hi; }

/* -------------------------------------------------- menus, tips, statusbar */
QMenu {
    background: $menu_bg; color: $text; border: 1px solid $border;
    border-radius: $r_sm; padding: 6px;
}
QMenu::item { padding: 8px 16px; border-radius: $r_xs; font-size: $fs_md; }
QMenu::item:selected { background: $accent_soft; color: $text; }
QMenu::item:disabled { color: $muted; }
QMenu::separator { height: 1px; background: $border; margin: 6px 8px; }
QToolTip {
    background: $menu_bg; color: $text; border: 1px solid $border_hi;
    border-radius: $r_xs; padding: 6px 9px; font-size: $fs_sm;
}
QStatusBar {
    background: $bg_rail; color: $muted; border-top: 1px solid $border;
    font-size: $fs_sm;
}
QStatusBar::item { border: 0; }

/* ------------------------------------------------------------ scrollbars */
QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
QScrollBar::handle:vertical {
    background: $scroll; border-radius: 4px; min-height: 40px;
}
QScrollBar::handle:vertical:hover { background: $scroll_hi; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
QScrollBar:horizontal { background: transparent; height: 10px; margin: 2px; }
QScrollBar::handle:horizontal {
    background: $scroll; border-radius: 4px; min-width: 40px;
}
QScrollBar::handle:horizontal:hover { background: $scroll_hi; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal { background: transparent; }
"""
