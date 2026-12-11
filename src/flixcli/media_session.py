"""Authenticated, approval-gated LAN media sessions.

The signaling envelope is flixcli-specific. Official Flix media compatibility
is not claimed. A session is bound to two fingerprints, expires, rejects replay
and only gains capabilities explicitly approved on the receiving machine.

v2.9 adds per-session observability and deterministic teardown. See
``docs/media-v2.9.md`` for the wire contract; the short version:

* every session carries ``frames_sent`` / ``frames_received`` / ``bytes_sent``
  / ``bytes_received`` / ``last_error`` / ``started_at`` / ``ended_at`` (ms);
* ``SessionManager.live`` is the *active* registry — a session leaves it the
  moment it reaches a terminal state, and its transport handle plus helper
  tasks are released in the same step;
* ``SessionManager.sessions`` keeps a bounded history (last ``MAX_HISTORY``
  terminal sessions) so the desktop API/GUI can show *why* a call ended;
* four teardown paths are exercised by tests: peer hangup, no-frame timeout
  (``last_error="frame-timeout"``), mid-session capability revocation and
  daemon shutdown (``await SessionManager.close()``).
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .config import capability_detail
from .control import ControlError, RateGate, apply_event, validate_event

VALID_CAPABILITIES = frozenset({"view", "audio", "control"})
VALID_SIGNAL_TYPES = frozenset({"offer", "answer", "ice", "hangup"})
MAX_SIGNAL_BYTES = 64 * 1024
PENDING_TTL = 60.0
ACTIVE_TTL = 2 * 60 * 60.0

# 会话进入 connecting/active 之后，超过这么久既没发出、也没收到任何一帧，
# 就判定「无帧超时」：结束会话、归还传输层句柄，并把 last_error 记成
# ``frame-timeout``。阈值可配（SessionManager(frame_timeout=...)），0/None 关闭。
DEFAULT_FRAME_TIMEOUT = 15.0
FRAME_POLL_INTERVAL = 1.0

# 终态：会话不再属于活动注册表，也不再持有 token/句柄。
TERMINAL_STATES = frozenset({"closed", "denied", "expired", "failed"})
# 媒体正在建立或已经建立 —— 只有这些状态会参与无帧超时判定。
MEDIA_STATES = ("connecting", "active")
# ``sessions`` 里最多保留多少条终态历史（桌面 API / GUI 用来解释「为什么断了」）。
MAX_HISTORY = 50

# 媒体能力 → 本机需要授予的能力。**配对 ≠ 授权**：看屏幕要 screen，注入鼠标
# 键盘要 control；只看不控不会顺带拿到 control。授权由本机（被访问的一方）显式
# 授予，默认拒绝（见 config.capability_grants）。
MEDIA_CAPABILITY_GRANTS = {"view": "screen", "audio": "screen",
                           "control": "control"}


def required_grants(capabilities) -> list[str]:
    """这组媒体能力需要本机授予哪些能力（去重、保持发现顺序）。"""
    need: list[str] = []
    for capability in capabilities or ():
        grant = MEDIA_CAPABILITY_GRANTS.get(str(capability))
        if grant and grant not in need:
            need.append(grant)
    return need


class SessionError(ValueError):
    def __init__(self, kind: str, detail: str = ""):
        self.kind = kind
        self.detail = detail or kind
        super().__init__(f"{kind}: {self.detail}")


@dataclass
class MediaSession:
    call_id: str
    initiator: str
    receiver: str
    requested: frozenset[str]
    created_at: float
    state: str = "pending"
    approved: frozenset[str] = field(default_factory=frozenset)
    token: str = ""
    private_key: object | None = None
    peer_public_key: str = ""
    expires_at: float = 0.0
    last_seq: dict[str, int] = field(default_factory=dict)
    outbound_seq: int = 0
    nonces: set[str] = field(default_factory=set)
    control_seq: int = -1
    control_gate: RateGate = field(default_factory=RateGate)
    reason: str = ""
    # ---- v2.9 会话指标（契约见 docs/media-v2.9.md）----
    frames_sent: int = 0
    frames_received: int = 0
    bytes_sent: int = 0
    bytes_received: int = 0
    last_error: str | None = None
    started_at: int = 0            # 会话创建时刻（毫秒，UTC epoch）
    ended_at: int | None = None    # 进入终态的时刻（毫秒），进行中为 None
    last_frame_at: float = 0.0     # 最近一帧的时刻（SessionManager.clock 的秒）
    media_started_at: float = 0.0  # 媒体开始建立（connecting）的时刻（秒）

    def metrics(self) -> dict:
        """会话指标的规范形状（snake_case，见 docs/media-v2.9.md）。"""
        return {
            "frames_sent": int(self.frames_sent),
            "frames_received": int(self.frames_received),
            "bytes_sent": int(self.bytes_sent),
            "bytes_received": int(self.bytes_received),
            "last_error": self.last_error,
            "started_at": int(self.started_at),
            "ended_at": int(self.ended_at) if self.ended_at is not None else None,
            "last_frame_at": (int(self.last_frame_at * 1000)
                              if self.last_frame_at else None),
        }

    def public(self) -> dict:
        payload = {
            "callId": self.call_id, "initiator": self.initiator,
            "receiver": self.receiver, "requested": sorted(self.requested),
            "approved": sorted(self.approved), "state": self.state,
            "createdAt": int(self.created_at * 1000),
            "expiresAt": int(self.expires_at * 1000) if self.expires_at else None,
            "reason": self.reason or None,
            "live": self.state not in TERMINAL_STATES,
        }
        payload.update(self.metrics())
        # camelCase 镜像：沿用既有 callId/createdAt 的写法，方便 JS 版桌面端
        # 直接消费；契约以 snake_case 为准（docs/media-v2.9.md）。
        payload.update({
            "framesSent": payload["frames_sent"],
            "framesReceived": payload["frames_received"],
            "bytesSent": payload["bytes_sent"],
            "bytesReceived": payload["bytes_received"],
            "lastError": payload["last_error"],
            "startedAt": payload["started_at"],
            "endedAt": payload["ended_at"],
        })
        return payload


class SessionManager:
    def __init__(self, own_fp: str, is_paired: Callable[[str], bool],
                 peer_address: Callable[[str], str | None] | None = None,
                 clock: Callable[[], float] = time.time,
                 has_grant: Callable[[str, str], bool] | None = None,
                 frame_timeout: float = DEFAULT_FRAME_TIMEOUT,
                 frame_poll: float = FRAME_POLL_INTERVAL):
        self.own_fp = own_fp
        self.is_paired = is_paired
        self.peer_address = peer_address or (lambda _fp: None)
        self.clock = clock
        # 能力授权回调：``has_grant(fingerprint, capability) -> bool``。
        # 为 None 表示「这层没接授权表」（纯会话单测）；生产路径由
        # ``server.make_app`` 调 :meth:`configure_grants` 接上，HTTP 边界另有
        # 一道同样的检查 —— 两道都查，撤销授权能立刻掐断正在进行的远程控制。
        self.has_grant = has_grant
        # 无帧超时阈值（秒）。0 / None = 关闭看门狗（例如纯信令单测）。
        self.frame_timeout = frame_timeout
        self.frame_poll = frame_poll
        # 全部会话（含刚结束的终态历史，最多 MAX_HISTORY 条终态）。
        self.sessions: dict[str, MediaSession] = {}
        # 活动注册表：只放非终态会话。终态即移除 —— 这是「清理」的判定点。
        self.live: dict[str, MediaSession] = {}
        self.listeners: list[Callable[[dict], None]] = []
        # callId -> 传输层句柄（PeerMedia / 测试用伪 transport）。
        self.media: dict[str, object] = {}
        # MediaRuntime 会把自己挂上来，会话结束时同步摘掉它的 peers 表。
        self.media_runtime = None
        self.audit: list[dict] = []
        self.closed = False
        self._tasks: dict[str, set[asyncio.Task]] = {}
        self._watchdogs: dict[str, asyncio.Task] = {}
        self._deferred: list = []

    def configure_grants(self, store) -> None:
        """把本机能力授权表接到会话层（``make_app`` 里调用一次）。"""
        callback = getattr(store, "has_grant", None)
        if callable(callback):
            self.has_grant = callback

    def _missing_grants(self, peer: str, capabilities) -> str:
        """第一个缺失的能力的 403 detail；全都授予了返回空串。"""
        if self.has_grant is None:
            return ""
        for capability in required_grants(capabilities):
            try:
                granted = bool(self.has_grant(str(peer), capability))
            except Exception:  # noqa: BLE001 - 授权表读不了 = 不授权
                granted = False
            if not granted:
                return capability_detail(capability, str(peer))
        return ""

    def on_event(self, fn: Callable[[dict], None]) -> None:
        self.listeners.append(fn)

    def _emit(self, session: MediaSession, event: str) -> None:
        payload = {"type": "mediaSessionChanged", "event": event,
                   "session": session.public()}
        self.audit.append({"time": int(self.clock() * 1000), "event": event,
                           "callId": session.call_id, "peer": self.peer(session),
                           "state": session.state,
                           "capabilities": sorted(session.approved),
                           "reason": session.reason or None,
                           "lastError": session.last_error,
                           "framesSent": int(session.frames_sent),
                           "framesReceived": int(session.frames_received)})
        self.audit[:] = self.audit[-200:]
        for listener in self.listeners:
            try:
                listener(payload)
            except Exception:
                pass

    def peer(self, session: MediaSession) -> str:
        return session.receiver if session.initiator == self.own_fp else session.initiator

    # ------------------------------------------------------------------
    # 注册表 / 生命周期
    # ------------------------------------------------------------------

    def lookup(self, call_id: str) -> MediaSession | None:
        """按 callId 找会话（含刚结束的终态历史）。"""
        return self.sessions.get(str(call_id))

    def is_live(self, call_id: str) -> bool:
        return str(call_id) in self.live

    def describe(self, call_id: str) -> dict:
        """桌面 API 用：单个会话的完整契约字段（含 live 标记）。"""
        session = self.lookup(call_id)
        if session is None:
            raise SessionError("no-session", "unknown callId")
        return session.public()

    def _trim_history(self) -> None:
        """终态历史只留 MAX_HISTORY 条，避免常驻 daemon 无限增长。"""
        ended = [s for s in self.sessions.values()
                 if s.state in TERMINAL_STATES]
        for session in ended[:-MAX_HISTORY] if len(ended) > MAX_HISTORY else ():
            self.sessions.pop(session.call_id, None)

    def _end(self, session: MediaSession, state: str, reason: str = "",
             *, error: str | None = None, event: str | None = None) -> dict:
        """把会话推进到终态：清 token、出活动注册表、放任务、还句柄。

        幂等：同一个会话重复 revoke/close 不会重发事件，也不会覆盖 ended_at。
        """
        if session.state in TERMINAL_STATES and session.call_id not in self.live:
            if error and not session.last_error:
                session.last_error = error
            return session.public()
        session.state = state
        session.reason = str(reason or session.reason or state)[:160]
        if error:
            session.last_error = error
        session.token = ""
        if session.ended_at is None:
            session.ended_at = int(round(self.clock() * 1000))
        self.live.pop(session.call_id, None)
        self._cancel_tasks(session.call_id)
        self._watchdogs.pop(session.call_id, None)
        self._release_media(session.call_id)
        self._emit(session, event or ("closed" if state == "closed" else state))
        self._trim_history()
        return session.public()

    def _cancel_tasks(self, call_id: str) -> None:
        """取消这个会话名下的辅助任务（看门狗 / 传输层关闭任务）。

        不取消「当前正在执行的任务」—— 看门狗自己触发超时时就是这种情况。
        """
        current = None
        with contextlib.suppress(RuntimeError):
            current = asyncio.current_task()
        for task in list(self._tasks.get(call_id, ())):
            if task is current or task.done():
                continue
            task.cancel()

    def _release_media(self, call_id: str) -> None:
        """摘掉传输层句柄并关闭它；协程式 close 交给事件循环排空。"""
        handle = self.media.pop(call_id, None)
        runtime = self.media_runtime
        if runtime is not None:
            with contextlib.suppress(Exception):
                runtime.forget(call_id)
        if handle is None:
            return
        close = getattr(handle, "close", None)
        if not callable(close):
            return
        try:
            result = close()
        except Exception:  # noqa: BLE001 - 关闭失败不能拖垮状态机
            return
        if asyncio.iscoroutine(result):
            self._spawn(call_id, result)

    def _spawn(self, call_id: str, coro) -> asyncio.Task | None:
        """在运行中的事件循环里创建一个**受管理**的任务。

        没有事件循环时（纯同步 CLI 路径）先存到 _deferred，等
        ``await close()`` 再跑 —— 直接丢弃会让传输层句柄永远关不掉。
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._deferred.append(coro)
            return None
        task = loop.create_task(coro)
        self._tasks.setdefault(call_id, set()).add(task)
        task.add_done_callback(lambda done, cid=call_id: self._forget(cid, done))
        return task

    def _forget(self, call_id: str, task: asyncio.Task) -> None:
        group = self._tasks.get(call_id)
        if group is not None:
            group.discard(task)
            if not group:
                self._tasks.pop(call_id, None)
        if not task.cancelled():
            # 取一次异常，避免 asyncio 打 "Task exception was never retrieved"。
            with contextlib.suppress(BaseException):
                task.exception()

    async def drain(self, call_id: str | None = None) -> None:
        """等待这个会话（或全部会话）名下的任务真正结束。"""
        if call_id is None:
            tasks = [task for group in self._tasks.values() for task in group]
        else:
            tasks = list(self._tasks.get(str(call_id), ()))
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        # 让 done callback 把已结束的任务从 _tasks 摘掉。
        await asyncio.sleep(0)

    async def close(self, reason: str = "daemon shutdown") -> None:
        """daemon 退出：结束所有会话，取消任务，归还所有传输层句柄。

        幂等；关闭之后 :meth:`request` 不再接新会话。
        """
        for session in list(self.live.values()):
            self._end(session, "closed", reason, error="daemon-shutdown")
        # 终态但仍有句柄（例如上一轮没有循环可排空的关闭）也一并归还。
        for call_id in list(self.media):
            self._release_media(call_id)
        deferred, self._deferred = self._deferred, []
        for coro in deferred:
            try:
                await coro
            except Exception:  # noqa: BLE001
                pass
        await self.drain()
        self.live.clear()
        self.media.clear()
        self._watchdogs.clear()
        self._tasks.clear()
        self.sessions.clear()
        self.closed = True

    # ------------------------------------------------------------------
    # 指标 / 看门狗
    # ------------------------------------------------------------------

    def note_frame(self, call_id: str, direction: str = "received",
                   size: int = 0) -> None:
        """传输层每采到/收到一帧就调一次（size = 该帧负载字节数）。"""
        session = self.lookup(call_id)
        if session is None or session.state in TERMINAL_STATES:
            return
        try:
            octets = max(0, int(size or 0))
        except (TypeError, ValueError):
            octets = 0
        if str(direction) == "sent":
            session.frames_sent += 1
            session.bytes_sent += octets
        else:
            session.frames_received += 1
            session.bytes_received += octets
        session.last_frame_at = self.clock()

    def mark_media(self, call_id: str, state: str,
                   event: str | None = None) -> MediaSession | None:
        """传输层状态回调：connecting / active / failed / closed / disconnected。"""
        session = self.lookup(call_id)
        if session is None:
            return None
        if state in MEDIA_STATES:
            if session.state in TERMINAL_STATES:
                return session
            if not session.media_started_at:
                session.media_started_at = self.clock()
            session.state = state
            self._start_watchdog(session)
            self._emit(session, event or ("media-connected" if state == "active"
                                          else "media-connecting"))
            return session
        if state in ("failed", "closed", "disconnected"):
            self._end(session, "closed" if state == "closed" else "failed",
                      f"media {state}", error=f"media-{state}",
                      event=event or f"media-{state}")
        return session

    def _start_watchdog(self, session: MediaSession) -> None:
        try:
            timeout = float(self.frame_timeout or 0)
        except (TypeError, ValueError):
            timeout = 0.0
        if timeout <= 0:
            return
        if session.call_id in self._watchdogs:
            return
        task = self._spawn(session.call_id, self._watch_frames(session.call_id))
        if task is not None:
            self._watchdogs[session.call_id] = task

    async def _watch_frames(self, call_id: str) -> None:
        interval = max(0.01, float(self.frame_poll or FRAME_POLL_INTERVAL))
        while True:
            await asyncio.sleep(interval)
            if call_id not in self.live:
                return
            self.enforce(call_id)
            if call_id not in self.live:
                return

    def enforce(self, call_id: str | None = None) -> list[str]:
        """立刻检查「授权被撤销」与「无帧超时」，返回被掐断的 callId。

        与看门狗解耦，便于用假时钟做确定性测试；看门狗只是定时调它。
        """
        ended: list[str] = []
        targets = [str(call_id)] if call_id else list(self.live)
        for cid in targets:
            session = self.live.get(cid)
            if session is None:
                continue
            revoked = self._revoked_grant(session)
            if revoked:
                self._end(session, "closed", revoked, error="capability-revoked")
                ended.append(cid)
                continue
            if self._frame_expired(session):
                self._end(session, "closed",
                          f"remote sent no frame within {float(self.frame_timeout):g}s",
                          error="frame-timeout")
                ended.append(cid)
        return ended

    def _revoked_grant(self, session: MediaSession) -> str:
        """本机授权表里不再有这项能力时返回 403 detail（否则空串）。

        只有「本机允许谁访问我」这一侧才有授权表：我们主动发起的会话由对端
        按它自己的授权表检查。
        """
        if self.has_grant is None or session.initiator == self.own_fp:
            return ""
        if session.state in TERMINAL_STATES:
            return ""
        return self._missing_grants(session.initiator,
                                    session.approved or session.requested)

    def _frame_expired(self, session: MediaSession) -> bool:
        try:
            timeout = float(self.frame_timeout or 0)
        except (TypeError, ValueError):
            timeout = 0.0
        if timeout <= 0 or session.state not in MEDIA_STATES:
            return False
        baseline = (session.last_frame_at or session.media_started_at
                    or session.created_at)
        return (self.clock() - baseline) > timeout

    # ------------------------------------------------------------------
    # 会话协议
    # ------------------------------------------------------------------

    def _purge(self) -> None:
        now = self.clock()
        for session in list(self.live.values()):
            limit = session.expires_at or session.created_at + PENDING_TTL
            if now > limit:
                self._end(session, "expired", "session expired", error="expired",
                          event="expired")
        for call_id, task in list(self._watchdogs.items()):
            if call_id not in self.live and task.done():
                self._watchdogs.pop(call_id, None)

    @staticmethod
    def _new_key() -> tuple[object, str]:
        private = X25519PrivateKey.generate()
        public = base64.urlsafe_b64encode(private.public_key().public_bytes_raw()).decode().rstrip("=")
        return private, public

    @staticmethod
    def _derive(private, peer_public: str, call_id: str) -> str:
        try:
            raw = base64.urlsafe_b64decode(peer_public + "=" * (-len(peer_public) % 4))
            shared = private.exchange(X25519PublicKey.from_public_bytes(raw))
        except (ValueError, TypeError) as exc:
            raise SessionError("bad-public-key") from exc
        key = HKDF(algorithm=hashes.SHA256(), length=32,
                   salt=call_id.encode("utf-8"), info=b"flix-media-v1").derive(shared)
        return base64.urlsafe_b64encode(key).decode().rstrip("=")

    def request(self, peer: str, capabilities: list[str], *, incoming: bool = False,
                call_id: str | None = None, source_ip: str | None = None,
                peer_public_key: str = "") -> dict:
        if self.closed:
            raise SessionError("manager-closed", "session manager is shutting down")
        self._purge()
        if not peer or not self.is_paired(peer):
            raise SessionError("not-paired", "remote media requires a paired peer")
        expected_ip = self.peer_address(peer)
        if incoming and expected_ip and source_ip and expected_ip != source_ip:
            raise SessionError("source-mismatch", "source IP does not match paired device")
        requested = frozenset(capabilities)
        if not requested or not requested <= VALID_CAPABILITIES or "view" not in requested:
            raise SessionError("bad-capabilities", "view is required; capabilities are view/audio/control")
        # 配对只说明「我认识它」；看屏幕 / 远程控制必须本机显式授予（默认拒绝）。
        # 只检查 incoming（我们是被访问的一方）；我们主动发起的会话由对端按它
        # 自己的授权表检查 —— 授权永远是「本机允许谁访问我」。
        if incoming:
            missing = self._missing_grants(peer, requested)
            if missing:
                raise SessionError("capability-not-granted", missing)
        if call_id is not None:
            try:
                call_id = str(uuid.UUID(str(call_id)))
            except (ValueError, TypeError, AttributeError) as exc:
                # call_id becomes a filename in the snapshot directory; a
                # caller-supplied "../../x" used to escape it.
                raise SessionError("bad-call-id",
                                   "callId must be a UUID") from exc
        call_id = call_id or str(uuid.uuid4())
        if call_id in self.sessions:
            raise SessionError("duplicate-call", "callId already exists")
        initiator, receiver = (peer, self.own_fp) if incoming else (self.own_fp, peer)
        private_key, public_key = self._new_key()
        created = self.clock()
        session = MediaSession(call_id, initiator, receiver, requested, created,
                               private_key=private_key, peer_public_key=peer_public_key,
                               started_at=int(round(created * 1000)))
        if peer_public_key:
            session.token = self._derive(private_key, peer_public_key, call_id)
        self.sessions[call_id] = session
        self.live[call_id] = session
        self._emit(session, "requested")
        session_public = session.public()
        session_public["publicKey"] = public_key
        return session_public

    def approve(self, call_id: str, capabilities: list[str]) -> dict:
        session = self.require(call_id)
        if session.receiver != self.own_fp or session.state != "pending":
            raise SessionError("not-approvable", "only the local receiver can approve a pending call")
        approved = frozenset(capabilities)
        if not approved <= session.requested or "view" not in approved:
            raise SessionError("bad-capabilities", "approval must include view and be requested")
        # 本机是接收方：批准前再查一次授权表 —— 请求到达后被用户撤销授权的情况
        # 必须在这里挡住，否则「先发请求、再让用户撤销」就是绕过。
        missing = self._missing_grants(session.initiator, approved)
        if missing:
            raise SessionError("capability-not-granted", missing)
        if not session.peer_public_key:
            raise SessionError("bad-public-key", "request did not carry a public key")
        session.approved = approved
        session.state = "approved"
        session.token = self._derive(session.private_key, session.peer_public_key, call_id)
        session.expires_at = self.clock() + ACTIVE_TTL
        self._emit(session, "approved")
        response = session.public()
        response["publicKey"] = base64.urlsafe_b64encode(
            session.private_key.public_key().public_bytes_raw()).decode().rstrip("=")
        return response

    def accept_decision(self, call_id: str, approved: list[str], peer_public_key: str,
                        expires_at: float) -> dict:
        session = self.require(call_id)
        if session.initiator != self.own_fp or session.state != "pending":
            raise SessionError("bad-decision", "only the local initiator accepts a pending decision")
        capabilities = frozenset(approved)
        if not capabilities <= session.requested or "view" not in capabilities:
            raise SessionError("bad-capabilities")
        if not isinstance(peer_public_key, str) or not peer_public_key:
            raise SessionError("bad-public-key")
        if expires_at <= self.clock() or expires_at > self.clock() + ACTIVE_TTL + 60:
            raise SessionError("bad-expiry")
        session.peer_public_key = peer_public_key
        session.token = self._derive(session.private_key, peer_public_key, call_id)
        session.approved = capabilities
        session.expires_at = expires_at
        session.state = "approved"
        self._emit(session, "decision-accepted")
        return session.public()

    def accept_denial(self, call_id: str, reason: str = "denied by peer") -> dict:
        session = self.require(call_id)
        if session.initiator != self.own_fp or session.state != "pending":
            raise SessionError("bad-decision")
        return self._end(session, "denied", reason[:160] or "denied by peer",
                         error="denied", event="decision-denied")

    def deny(self, call_id: str, reason: str = "denied by user") -> dict:
        session = self.require(call_id)
        if session.receiver != self.own_fp or session.state != "pending":
            raise SessionError("not-deniable", "only the local receiver can deny a pending call")
        return self._end(session, "denied", reason[:160] or "denied by user",
                         error="denied", event="denied")

    def revoke(self, call_id: str, reason: str = "revoked") -> dict:
        """关闭会话（server 的 hangup 信号也走这里：``revoke(id, "peer hangup")``）。"""
        session = self.require(call_id)
        reason = str(reason or "revoked")
        lowered = reason.lower()
        if "hangup" in lowered:
            error = "peer-hangup"
        elif "fail" in lowered:
            # 例如 desktop_api 的 "request delivery failed"：会话没建立起来，
            # last_error 要能在桌面 API / GUI 里看到原因。
            error = "request-failed"
        else:
            error = None
        return self._end(session, "closed", reason, error=error)

    async def aclose(self, call_id: str, reason: str = "revoked", *,
                     error: str | None = None) -> dict:
        """revoke 的异步版本：结束后等待传输层句柄真正关闭。"""
        session = self.require(call_id)
        public = self._end(session, "closed", str(reason or "revoked"), error=error)
        await self.drain(str(call_id))
        return public

    async def hangup(self, call_id: str) -> dict:
        """对端 hangup（= revoke + 等资源归还）。"""
        return await self.aclose(call_id, "peer hangup", error="peer-hangup")

    def require(self, call_id: str) -> MediaSession:
        self._purge()
        session = self.sessions.get(str(call_id))
        if session is None:
            raise SessionError("no-session", "unknown callId")
        return session

    def list(self) -> list[dict]:
        """活动会话在前，随后是终态历史（供桌面 API / GUI 展示 last_error）。"""
        self._purge()
        sessions = sorted(self.sessions.values(),
                          key=lambda s: (s.state in TERMINAL_STATES,
                                         -s.created_at))
        return [s.public() for s in sessions]

    @staticmethod
    def _canonical(envelope: dict) -> bytes:
        body = {k: envelope.get(k) for k in
                ("v", "callId", "from", "to", "type", "seq", "nonce", "payload")}
        return json.dumps(body, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False).encode("utf-8")

    def next_signal(self, call_id: str, signal_type: str, payload: dict) -> dict:
        session = self.require(call_id)
        session.outbound_seq += 1
        return self.sign(call_id, self.own_fp, self.peer(session), signal_type,
                         payload, session.outbound_seq)

    def sign(self, call_id: str, sender: str, receiver: str, signal_type: str,
             payload: dict, seq: int, nonce: str | None = None) -> dict:
        session = self.require(call_id)
        if not session.token:
            raise SessionError("not-approved", "session has no active token")
        envelope = {"v": 1, "callId": call_id, "from": sender, "to": receiver,
                    "type": signal_type, "seq": seq,
                    "nonce": nonce or secrets.token_urlsafe(12), "payload": payload}
        envelope["auth"] = hmac.new(session.token.encode(), self._canonical(envelope),
                                      hashlib.sha256).hexdigest()
        return envelope

    def verify_signal(self, envelope: dict, source_ip: str | None = None) -> MediaSession:
        if len(json.dumps(envelope, ensure_ascii=False).encode("utf-8")) > MAX_SIGNAL_BYTES:
            raise SessionError("signal-too-large")
        session = self.require(str(envelope.get("callId", "")))
        if session.state not in ("approved", "connecting", "active") or not session.token:
            raise SessionError("not-approved")
        sender, receiver = envelope.get("from"), envelope.get("to")
        if {sender, receiver} != {session.initiator, session.receiver} or receiver != self.own_fp:
            raise SessionError("peer-mismatch")
        expected_ip = self.peer_address(str(sender))
        if expected_ip and source_ip and expected_ip != source_ip:
            raise SessionError("source-mismatch", "source IP does not match paired device")
        if envelope.get("v") != 1 or envelope.get("type") not in VALID_SIGNAL_TYPES:
            raise SessionError("bad-signal", "unsupported signal version or type")
        seq, nonce = envelope.get("seq"), envelope.get("nonce")
        if not isinstance(nonce, str) or not nonce:
            raise SessionError("bad-nonce", "nonce is required")
        if nonce in session.nonces:
            raise SessionError("replay", "nonce was already accepted")
        if not isinstance(seq, int) or seq <= session.last_seq.get(str(sender), -1):
            raise SessionError("bad-sequence", "signal sequence must increase")
        supplied = str(envelope.get("auth", ""))
        expected = hmac.new(session.token.encode(), self._canonical(envelope),
                            hashlib.sha256).hexdigest()
        if not hmac.compare_digest(supplied, expected):
            raise SessionError("bad-auth")
        session.last_seq[str(sender)] = seq
        session.nonces.add(nonce)
        if len(session.nonces) > 512:
            session.nonces = set(list(session.nonces)[-256:])
        return session

    def handle_control(self, call_id: str, event: dict) -> dict:
        session = self.require(call_id)
        if session.state != "active" or "control" not in session.approved:
            raise SessionError("control-not-approved")
        # 远程控制是**持续**能力：每个事件都要重新对照授权表。撤销授权必须
        # 立刻生效（不能等会话自然超时），否则「撤销」只是界面上的一个假动作。
        # 只有我们是被控方（incoming 会话）时才有「本机授权了谁」这回事。
        if session.initiator != self.own_fp:
            missing = self._missing_grants(session.initiator, ("control",))
            if missing:
                # 403 语义不变（capability-not-granted），同时**掐断**会话并
                # 归还句柄 —— 只回一个 403 会让正在跑的会话继续占着通道。
                self._end(session, "closed", missing,
                          error="capability-revoked")
                raise SessionError("capability-not-granted", missing)
        if not session.control_gate.allow():
            raise SessionError("control-rate-limit")
        try:
            clean = validate_event(event, session.control_seq)
            apply_event(clean)
        except ControlError as exc:
            raise SessionError("control-rejected", str(exc)) from exc
        session.control_seq = clean["seq"]
        return {"ok": True, "seq": clean["seq"]}
