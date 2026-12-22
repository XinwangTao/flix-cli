"""地址自愈（``persistence_devices.ip`` 写回）的限频与失败退避。

为什么需要这一层：``server._identify_peer`` 在身份成立后会把来源地址写回设备表
（``_heal_peer_ip``）。写回本身只是**路由缓存刷新**，但它是一个能被反复触发的
状态变更 —— 同网段主机只要知道公开的 fingerprint（announce / ping_v2 上就有），
就能持续抖动某台设备的记录地址：后续基础通道流量被引到攻击者地址，或者干脆让
那台设备长期不可达。README 曾写「每小时最多自愈 3 次」，而代码里没有任何限制；
本模块就是那句话的实现（对应审计 R1）。

安全边界（不可让步，见 ``tests/test_heal_limiter.py`` 的安全回归用例）：
本模块**只决定要不要写库**，绝不参与验签 / 身份判定。限频器没有「放行」能力，
只有「少写一次库」；被拦下时调用方必须按原逻辑继续（验签已通过 = 身份已成立，
地址没刷新只意味着路由缓存暂时不准，业务不能因此变成 403）。

状态是纯内存的（进程重启即清零）：
  * 每个**通道 + 指纹**一份（``limiter_for``）—— 一个进程只有一本库，按库隔离主要
    是让测试用例之间互不污染，不改变线上语义；
  * 线程安全：aiohttp handler 会并发调用，所有状态都在 ``threading.Lock`` 内变更；
  * 时钟可注入（``clock=time.monotonic``）：测试用假时钟推进时间，绝不用 sleep。

**为什么按通道隔离（审计缺陷 R1-b）**：自愈有两条路，攻击面完全不同 ——
``CHANNEL_SIGNED`` 要求对方真持共享密钥（HMAC 通过才算），``CHANNEL_PAIRED``
只要求「已配对 + 私有网段来源」，而 fingerprint 在 announce / ``ping_v2`` 上本就
公开，所以同网段任何主机都能反复触发后者。两条路共用一本额度时，攻击者只要把
``CHANNEL_PAIRED`` 刷光，合法设备真换地址时 ``CHANNEL_SIGNED`` 也修不回来 ——
限频器反过来成了**针对修复能力的拒绝服务工具**。隔离后每条通道各自 3 次/小时：
攻击者能烧掉的只有他自己那条路，验签修复的额度永远留给真持密钥的对端。
"""
from __future__ import annotations

import threading
import time
import weakref
from typing import Any, Callable

# 小时窗口（秒）：额度是「滚动 1 小时窗口内的获准次数」，不是整点清零。
WINDOW_S = 3600.0

# 自愈通道：额度和退避都按通道隔离（见模块 docstring）。
#   CHANNEL_SIGNED —— 验签通过（``secure_channel.OK``）后的地址写回，是主路径；
#   CHANNEL_PAIRED —— 仅配对 / 无签名兼容路径（官方客户端与旧配对走这条），
#                     只要「已配对 + 私有来源」就能触发，因此不能被前者买单。
CHANNEL_SIGNED = "signed"
CHANNEL_PAIRED = "paired"

# allow() 的三种结论。调用方只应比较，不要自己拼字符串。
OK = "ok"
COOLDOWN = "cooldown"
HOURLY_CAP = "hourly_cap"


class HealLimiter:
    """单个（通道, 指纹）的地址写回限频器（纯内存、线程安全、时钟可注入）。

    一个实例只服务**一条通道**：通道由 ``limiter_for(channel=...)`` 决定，实例
    本身看不到也管不到另一条通道的配额（隔离靠注册表，不靠这里的分支）。

    语义：
      * ``allow()`` 每**获准**一次就消耗一次小时配额，并保证 ``min_interval_s``
        内不再获准；
      * ``record(False)`` 让下一次获准额外等待 ``min_interval_s * 2**(n-1)``，
        封顶 ``backoff_cap_s``（60 -> 120 -> 240 -> 480 -> 900）；
      * ``record(True)`` 清零失败退避，但**不**清小时窗口 —— 成功写库同样占配额，
        否则「先失败几次再成功」就能把窗口计数洗掉。

    被拦下的尝试**不**消耗小时配额（只累加 ``suppressed``）：否则攻击者刷几次就能
    让合法设备在这一小时里永远等不到写回，限频器反过来成了拒绝服务工具。
    """

    def __init__(self, *, max_per_hour: int = 3, min_interval_s: float = 60.0,
                 backoff_cap_s: float = 900.0,
                 clock: Callable[[], float] = time.monotonic):
        if max_per_hour < 1:
            raise ValueError("max_per_hour must be >= 1")
        if min_interval_s < 0:
            raise ValueError("min_interval_s must be >= 0")
        if backoff_cap_s < min_interval_s:
            raise ValueError("backoff_cap_s must be >= min_interval_s")
        self._lock = threading.Lock()
        self._clock = clock
        self._max_per_hour = int(max_per_hour)
        self._min_interval_s = float(min_interval_s)
        self._backoff_cap_s = float(backoff_cap_s)
        self._grants: list[float] = []      # 小时窗口内获准的写库时刻（递增）
        self._attempts = 0                  # 累计获准次数（不随窗口滑出而减少）
        self._suppressed = 0                # 累计拦截次数
        self._failures = 0                  # 连续失败次数
        self._backoff_s = 0.0               # 当前失败退避（0 = 没有退避）
        self._last_grant: float | None = None

    # -- 判定 -------------------------------------------------------------
    def allow(self) -> tuple[bool, str]:
        """这次能不能写库？返回 ``(是否获准, 结论)``。

        结论：``ok`` / ``cooldown``（距上次获准太近或正在退避）/
        ``hourly_cap``（本小时配额已用尽）。**获准即消耗配额**，调用方随后必须
        用 ``record()`` 报告这次写库的真实结果，退避才生效。
        """
        with self._lock:
            now = float(self._clock())
            self._prune(now)
            if len(self._grants) >= self._max_per_hour:
                self._suppressed += 1
                return False, HOURLY_CAP
            if self._last_grant is not None and now < self._last_grant + self._gap():
                self._suppressed += 1
                return False, COOLDOWN
            self._grants.append(now)
            self._last_grant = now
            self._attempts += 1
            return True, OK

    def record(self, success: bool) -> None:
        """报告刚获准那次写库的结果：失败退避倍增，成功清零退避。"""
        with self._lock:
            if success:
                self._failures = 0
                self._backoff_s = 0.0
                return
            self._failures += 1
            # 第一次失败即 min_interval（默认 60s），之后翻倍，900s 封顶。
            self._backoff_s = min(
                self._backoff_cap_s,
                self._min_interval_s * (2 ** (self._failures - 1)))

    def snapshot(self) -> dict[str, Any]:
        """给日志 / 自检用的快照。

        ``next_allowed_at_s`` 是**距下次允许还要多少秒**（0 表示现在就可以），
        不是绝对时间戳 —— 调用方是人和日志，他们只关心「还要等多久」。

        两个约束取较晚的那个：冷却 / 失败退避，以及**小时配额**。只看前者会在
        配额用尽、冷却早已过去时谎报 0（「马上就好」），而真实情况是要等最早一条
        获准滑出 1 小时窗口 —— 运维视图据此就会把「配额用尽」误判成「没拦住」。
        """
        with self._lock:
            now = float(self._clock())
            self._prune(now)
            return {
                "attempts": self._attempts,
                "suppressed": self._suppressed,
                "next_allowed_at_s": max(0.0, self._next_allowed_at(now) - now),
            }

    # -- 内部（调用方必须已持锁） ------------------------------------------
    def _gap(self) -> float:
        """两次获准之间的最小间隔：退避不会比 ``min_interval_s`` 更短。"""
        return max(self._min_interval_s, self._backoff_s)

    def _next_allowed_at(self, now: float) -> float:
        """下次可写库的时刻：冷却 / 退避与小时配额两个门里更晚的那个。"""
        wait = 0.0
        if self._last_grant is not None:
            wait = self._last_grant + self._gap() - now
        if len(self._grants) >= self._max_per_hour:
            # 名额已满：要等**最早**那条获准滑出窗口（调用方已先 _prune）。
            wait = max(wait, self._grants[0] + WINDOW_S - now)
        return now + max(0.0, wait)

    def _prune(self, now: float) -> None:
        """丢掉滑出小时窗口的获准记录（保留顺序，直接从头弹）。"""
        cutoff = now - WINDOW_S
        while self._grants and self._grants[0] <= cutoff:
            self._grants.pop(0)


# --- 进程级注册表：按「库 + 通道 + 指纹」取限频器 ---------------------------------
_REGISTRY_LOCK = threading.Lock()
# 用弱引用键：库被回收时它的限频状态一起消失，测试里几百个临时库不会堆积。
_BY_STORE: "weakref.WeakKeyDictionary[Any, dict[str, HealLimiter]]" = (
    weakref.WeakKeyDictionary())


def _limiter_key(fingerprint: str, channel: str) -> str:
    """注册表键：验签通道保持裸指纹，其余通道加 ``<channel>:`` 前缀。

    裸指纹是刻意的向后兼容：旧调用方（``limiter_for(store, fp)``）和
    ``GET /api/overview`` 的 ``heal.byFingerprint`` 一直按指纹取键，主路径
    （验签）不该因为它们不认得通道就换一套键名。
    """
    name = str(fingerprint or "")
    channel = str(channel or "")
    if not channel or channel == CHANNEL_SIGNED:
        return name
    return f"{channel}:{name}"


def limiter_for(store: Any, fingerprint: str, *,
                channel: str = CHANNEL_SIGNED,
                clock: Callable[[], float] = time.monotonic,
                **overrides: Any) -> HealLimiter:
    """取（必要时创建）某本库 + 某条通道 + 某个指纹的限频器。

    键里带库是刻意的：限频状态属于**这台守护进程的记录表**，不属于进程本身。
    生产上只有一本库，语义就是「按通道 + 指纹限频」；测试里每个用例一本临时库，
    于是各用例的限频状态天然隔离 —— 否则「前一个用例把配额用光、后一个用例的
    自愈被静默拦下」会变成随用例顺序变化的假失败。

    ``channel`` 默认 ``CHANNEL_SIGNED``（主路径）。挂错通道的后果是两条路又共用了
    额度，所以调用点必须显式写清楚：验签通过的分支传 ``CHANNEL_SIGNED``，
    「仅配对 / 无签名」的兼容分支传 ``CHANNEL_PAIRED``。

    ``overrides``（``max_per_hour`` / ``min_interval_s`` / ``backoff_cap_s``）只在
    **首次创建**时生效，之后调用返回同一个实例。
    """
    key = _limiter_key(fingerprint, channel)
    with _REGISTRY_LOCK:
        per_store = _BY_STORE.get(store)
        if per_store is None:
            per_store = {}
            _BY_STORE[store] = per_store
        limiter = per_store.get(key)
        if limiter is None:
            limiter = HealLimiter(clock=clock, **overrides)
            per_store[key] = limiter
        return limiter


def summary(store: Any) -> dict[str, Any]:
    """某个库上所有（通道, 指纹）的限频汇总，给运维视图（``/api/overview``）用。

    用途很具体：用户报「对方换了 IP 但我这边设备表没更新」时，要能一眼分出是
    **限频拦住了**（``suppressed > 0``）还是**真的没发生漂移**。没有这个视图的话，
    只能去翻 stderr 日志。

    ``byFingerprint`` 的键：验签通道是裸指纹（与旧版一致），兼容通道是
    ``paired:<fingerprint>`` —— 键里带通道，运维才看得出是哪条路的额度用光了。
    """
    with _REGISTRY_LOCK:
        per_store = dict(_BY_STORE.get(store) or {})
    by_fp = {key: limiter.snapshot() for key, limiter in per_store.items()}
    return {
        "tracked": len(by_fp),
        "suppressed": sum(int(row.get("suppressed", 0))
                          for row in by_fp.values()),
        "byFingerprint": by_fp,
    }


def reset(store: Any | None = None) -> None:
    """丢弃限频状态（测试 / 自检用，生产不需要）。``store=None`` 清全部。"""
    with _REGISTRY_LOCK:
        if store is None:
            _BY_STORE.clear()
        else:
            _BY_STORE.pop(store, None)
