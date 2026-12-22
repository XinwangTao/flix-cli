"""Cached, non-blocking ADB device snapshots for ``/api/overview``.

``/api/overview`` is a GUI heartbeat (``gui.py`` polls it every 2.5 s), but its
``adb`` block used to run ``adb devices -l`` on every poll. That couples a
cheap status heartbeat to ADB's latency: the first call may have to start the
ADB server (seconds), a wedged device stalls it for the adapter's own 10 s
subprocess timeout, and every poll forks another subprocess for a list that
barely changes.

This module keeps one snapshot per app instance:

* **TTL** on a monotonic clock (``ttl``, default 5 s ≈ two GUI polls). Once a
  snapshot exists, an expired one is returned immediately as ``stale`` while a
  background refresh fills the cache (stale-while-revalidate): a heartbeat must
  not wait for a slow ``adb devices``. Only a cache-less call waits, bounded by
  ``deadline``.
* **Single-flight**: at most one refresh runs at a time. Same lesson as
  ``desktop_api._device_port_state``: a deadline expiry must only end *this*
  wait, never cancel or reset the refresh — the next poll joins the running
  refresh instead of spawning another loader.
* **Blocking loaders run outside the event loop** (``run_in_executor``); a
  coroutine loader (``AdbClient.devices``) is simply awaited and relies on the
  adapter's own subprocess timeout.
* **No faked success**: a refresh that is slow or failing yields the previous
  rows marked ``stale`` (with the error attached); with no previous snapshot
  the caller gets the error itself.

State lives on the ``AdbSnapshotCache`` instance and ``make_desktop_app``
creates exactly one per app, so two apps (or two event loops in tests) never
share a snapshot.
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import time
from dataclasses import dataclass
from typing import Any, Callable

__all__ = [
    "AdbSnapshot",
    "AdbSnapshotCache",
    "SNAPSHOT_DEADLINE_S",
    "SNAPSHOT_TTL_S",
    "SnapshotClosedError",
]

# 5 s ≈ 两个 GUI 轮询周期：设备列表在这个尺度上基本不变，但插拔/授权状态
# 仍能在下一次心跳前可见。
SNAPSHOT_TTL_S = 5.0

# 单次等待的上限。GUI 首轮身份核对给 ``/api/overview`` 的窗口是 7 s
# （``gui.py: LocalApi.IDENTITY_TIMEOUT``），端口探测的 deadline 是 6 s；
# 两者在 overview 里并发执行，所以这里取 3 s：比 adb server 冷启动的常见
# 耗时（1~2 s）宽，又不把最坏情况推到首轮窗口之外。超时只是这次回答用旧值，
# 刷新会继续跑完并回填。
SNAPSHOT_DEADLINE_S = 3.0


class SnapshotClosedError(RuntimeError):
    """缓存已 ``close()``：这是终态，不会再有任何刷新（预览/关停路径的答案）。"""

    kind = "closed"

    def __init__(self, detail: str = "adb device snapshot cache is closed"):
        super().__init__(detail)
        self.detail = detail


@dataclass(frozen=True)
class AdbSnapshot:

    """一次读取的结果。

    ``devices is None`` 表示「没有任何可用快照」（首次就失败/超时）；
    ``stale`` 只表示「这次复用了上一次成功的快照」；``error`` 是这次刷新
    失败/超时的原因（即使复用了旧值也保留，便于运维看到刷新在坏）。
    """

    devices: list | None
    age: float
    stale: bool
    error: BaseException | None = None


class AdbSnapshotCache:
    """App-scoped ADB device snapshot cache (see the module docstring)."""

    def __init__(self, loader: Callable[[], Any], *,
                 ttl: float = SNAPSHOT_TTL_S,
                 deadline: float = SNAPSHOT_DEADLINE_S,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.ttl = float(ttl)
        self.deadline = float(deadline)
        self._loader = loader
        self._clock = clock
        self._async_loader = inspect.iscoroutinefunction(loader)
        self._devices: list | None = None
        self._at = 0.0
        self._last_error: BaseException | None = None
        self._inflight: asyncio.Task | None = None
        self._token: object | None = None
        self._closed = False

    # -- public ---------------------------------------------------------
    async def snapshot(self, *, refresh: bool = False) -> AdbSnapshot:
        """Return the current snapshot, refreshing at most once at a time.

        ``refresh=True`` bypasses the TTL (explicit user semantics, e.g. a
        "reload devices" button); it still joins an in-flight refresh.

        After ``close()`` this is a terminal state: no loader is ever started
        again — you get the last snapshot marked ``stale`` with a
        ``SnapshotClosedError``, or (with no snapshot at all) just the error.
        """
        if self._closed:
            return self._closed_answer()
        now = self._clock()
        age = max(0.0, now - self._at)
        if (not refresh and self._devices is not None
                and age < self.ttl):
            if self._last_error is None:
                return AdbSnapshot(list(self._devices), age, False, None)
            # 上一次刷新失败了但还没被新结论取代：数据「没过 TTL」不等于「刷新
            # 健康」，必须继续标 stale 并带上原因，直到下一次成功。
            return AdbSnapshot(list(self._devices), age, True,
                               self._last_error)

        # 先登记/加入刷新：即使这次回答立刻用旧值，后台也一定有一次刷新在跑。
        task = self._start_or_join()
        if self._closed:  # 登记与关停的竞态：不再等它
            return self._closed_answer()
        if self._devices is not None and not refresh:
            # stale-while-revalidate：/api/overview 是 GUI 心跳，拿着 5 秒前的
            # 设备列表就够用了；等一次慢 adb 会把整个轮询拖住（v2.10 F6）。
            # 上一次刷新失败的原因一起带上，运维才看得出「有列表但在坏」。
            return AdbSnapshot(list(self._devices), age, True,
                               self._last_error)

        done, _pending = await asyncio.wait({task}, timeout=self.deadline)
        if self._closed:  # 等待期间被关停：取消/超时的结果都不该冒充刷新失败
            return self._closed_answer()
        if task in done:
            try:
                value = task.result()
            except BaseException as exc:  # noqa: BLE001 - 刷新失败/被取消如实上报
                return self._degraded(exc)
            return AdbSnapshot(list(value), 0.0, False, None)
        # 超时只结束「等待」：task 还在跑，下一次请求会加入它。
        return self._degraded(
            TimeoutError("adb device snapshot refresh timed out"))

    def close(self) -> None:
        """Cancel any in-flight refresh and make the cache terminal.

        Idempotent. After this no loader is started again, and a cancelled
        refresh is consumed here (its ``_settle`` callback runs when the
        cancellation lands) so nothing is left "never retrieved".
        """
        self._closed = True
        task, self._inflight = self._inflight, None
        self._token = None
        if task is not None and not task.done():
            task.cancel()
            # 立刻消费一次：调用方可能已经走了，取消异常不能留在任务里。
            task.add_done_callback(self._consume)

    # -- internals ------------------------------------------------------
    def _closed_answer(self) -> AdbSnapshot:
        error = SnapshotClosedError()
        if self._devices is None:
            return AdbSnapshot(None, 0.0, False, error)
        age = max(0.0, self._clock() - self._at)
        return AdbSnapshot(list(self._devices), age, True, error)

    @staticmethod
    def _consume(done: asyncio.Future) -> None:
        if not done.cancelled():
            with contextlib.suppress(BaseException):
                done.exception()

    def _degraded(self, error: BaseException) -> AdbSnapshot:
        now = self._clock()
        if self._devices is None:
            return AdbSnapshot(None, 0.0, False, error)
        return AdbSnapshot(list(self._devices), max(0.0, now - self._at),
                           True, error)

    def _start_or_join(self) -> asyncio.Task:
        loop = asyncio.get_running_loop()
        current = self._inflight
        # 只复用绑在当前事件循环上的刷新：常驻 daemon 只有一个 loop，测试里
        # 每个用例一个新 loop，跨 loop 等 Future 会直接炸。
        if (current is not None and not current.done()
                and current.get_loop() is loop):
            return current
        token = object()
        self._token = token
        task = loop.create_task(self._refresh(token))
        self._inflight = task
        task.add_done_callback(lambda done: self._settle(token, done))
        return task

    def _settle(self, token: object, done: asyncio.Future) -> None:
        if self._token is token:
            self._inflight = None
        # 没人 await 的失败/取消不能留下 "exception was never retrieved" 噪音。
        if not done.cancelled():
            with contextlib.suppress(BaseException):
                done.exception()

    async def _refresh(self, token: object) -> list:
        try:
            devices = await self._call_loader()
        except BaseException as exc:  # noqa: BLE001 - 失败原因给下一次 stale 回答
            if self._token is token:
                self._last_error = exc
            raise
        if self._token is token:
            self._devices = list(devices)
            self._at = self._clock()
            self._last_error = None
        return list(devices)

    async def _call_loader(self) -> list:
        if self._async_loader:
            return await self._loader()
        loop = asyncio.get_running_loop()
        value = await loop.run_in_executor(None, self._loader)
        if inspect.isawaitable(value):
            value = await value
        return value
