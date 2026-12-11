"""Optional aiortc transport for approved flixcli LAN sessions.

Importing this module does not require media dependencies. `available()` reports
whether the `media` extra is installed. Screen capture is primary-monitor only,
12 fps, scaled to at most 1280 px on the longest edge. No STUN/TURN servers are
configured, so only host ICE candidates are used.

v2.9: the transport reports every frame to ``SessionManager.note_frame`` so the session
carries live ``frames_*`` / ``bytes_*`` metrics even when aiortc is missing
(``MediaRuntime`` then refuses to create a peer and the session stays
diagnosable — see docs/media-v2.9.md「aiortc 缺失时的降级」).
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import time
import uuid
from fractions import Fraction
from pathlib import Path
from typing import Awaitable, Callable

from .control import ControlError
from .media_session import SessionError, SessionManager

try:
    import av
    import mss
    import numpy as np
    from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription, VideoStreamTrack
    from aiortc.mediastreams import MediaStreamError
    MEDIA_IMPORT_ERROR = None
except ImportError as exc:  # optional dependency
    av = mss = np = RTCConfiguration = RTCPeerConnection = RTCSessionDescription = VideoStreamTrack = None
    MediaStreamError = None
    MEDIA_IMPORT_ERROR = str(exc)


def available() -> bool:
    return MEDIA_IMPORT_ERROR is None


def frame_bytes(frame) -> int:
    """一帧的负载字节数（估算，用于 ``bytes_sent`` / ``bytes_received``）。

    aiortc/av 不暴露 RTP 线上字节；这里数的是**解码帧**的 I420 负载
    （``planes`` 的 buffer_size 之和，退化时用 ``width*height*3/2``）。
    因此指标的含义是「画面体积」，不是「网线上的字节」—— 契约里写明这一点，
    免得排障时把它当成流量计。
    """
    planes = getattr(frame, "planes", None)
    total = 0
    if planes:
        try:
            for plane in planes:
                total += int(getattr(plane, "buffer_size", 0) or 0)
        except (TypeError, ValueError):
            total = 0
        if total > 0:
            return total
    try:
        width = int(getattr(frame, "width", 0) or 0)
        height = int(getattr(frame, "height", 0) or 0)
    except (TypeError, ValueError):
        return 0
    if width <= 0 or height <= 0:
        return 0
    return width * height * 3 // 2


class ScreenTrack(VideoStreamTrack if VideoStreamTrack is not None else object):
    def __init__(self, fps: int = 12, max_edge: int = 1280, on_frame=None):
        if not available():
            raise RuntimeError(MEDIA_IMPORT_ERROR)
        super().__init__()
        self.fps = fps
        self.max_edge = max_edge
        # on_frame(frame)：每产生一帧就回调一次（会话指标计数用）。
        self.on_frame = on_frame
        self._started = time.monotonic()
        self._frame = 0
        with mss.MSS() as grabber:
            self._monitor = dict(grabber.monitors[1])

    async def recv(self):
        target = self._started + self._frame / self.fps
        await asyncio.sleep(max(0, target - time.monotonic()))
        self._frame += 1
        def grab():
            with mss.MSS() as grabber:
                return grabber.grab(self._monitor)
        try:
            # A locked or disconnected Windows session can make the GDI capture
            # block indefinitely. Bound it: a wedged grab would otherwise keep
            # the worker thread and the whole PeerConnection close waiting.
            image = await asyncio.wait_for(asyncio.to_thread(grab), timeout=3.0)
        except asyncio.TimeoutError:
            raise MediaStreamError("screen capture timed out") from None
        frame = av.VideoFrame.from_ndarray(np.asarray(image), format="bgra")
        longest = max(frame.width, frame.height)
        if longest > self.max_edge:
            scale = self.max_edge / longest
            frame = frame.reformat(width=round(frame.width * scale),
                                   height=round(frame.height * scale), format="yuv420p")
        else:
            frame = frame.reformat(format="yuv420p")
        frame.pts = self._frame
        frame.time_base = Fraction(1, self.fps)
        if self.on_frame is not None:
            with contextlib.suppress(Exception):
                self.on_frame(frame)
        return frame

    def stop(self):
        super().stop()


class PeerMedia:
    def __init__(self, call_id: str, manager: SessionManager,
                 frame_callback: Callable[[str, bytes], Awaitable[None]] | None = None):
        if not available():
            raise SessionError("media-unavailable", MEDIA_IMPORT_ERROR or "media extra missing")
        self.call_id = call_id
        self.manager = manager
        self.pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        self.frame_callback = frame_callback
        self.screen_track = None
        self.receive_task: asyncio.Task | None = None
        self.signal_seq = 0
        self.control_channel = None
        self._closed = False
        self._wire_events()

    def _wire_events(self):
        @self.pc.on("connectionstatechange")
        async def on_state():
            state = self.pc.connectionState
            if state == "connected":
                self.manager.mark_media(self.call_id, "active",
                                        event="media-connected")
            elif state in ("failed", "closed", "disconnected"):
                # 传输层掉线也要走会话状态机：只改字段会让会话永远留在活动
                # 注册表里（看门狗和句柄都跟着泄漏）。
                self.manager.mark_media(self.call_id, state,
                                        event=f"media-{state}")

        @self.pc.on("track")
        def on_track(track):
            if track.kind == "video":
                self.receive_task = asyncio.create_task(self._receive_video(track))

        @self.pc.on("datachannel")
        def on_channel(channel):
            if channel.label != "flix-control-v1":
                channel.close()
                return

            @channel.on("message")
            def on_message(message):
                if not isinstance(message, str) or len(message) > 2048:
                    return
                try:
                    self.manager.handle_control(self.call_id, json.loads(message))
                except (ValueError, ControlError, SessionError, json.JSONDecodeError):
                    return

    def _note_sent_frame(self, frame) -> None:
        self.manager.note_frame(self.call_id, "sent", frame_bytes(frame))

    async def _receive_video(self, track):
        while True:
            try:
                frame = await track.recv()
            except Exception:
                return
            self.manager.note_frame(self.call_id, "received", frame_bytes(frame))
            if self.frame_callback is None:
                continue
            image = frame.to_image()
            buf = io.BytesIO()
            image.save(buf, format="JPEG", quality=75)
            await self.frame_callback(self.call_id, buf.getvalue())

    def add_screen(self):
        self.screen_track = ScreenTrack(on_frame=self._note_sent_frame)
        self.pc.addTrack(self.screen_track)

    def add_control_channel(self):
        self.control_channel = self.pc.createDataChannel("flix-control-v1", ordered=True)
        return self.control_channel

    def send_control(self, event: dict) -> None:
        if self.control_channel is None or self.control_channel.readyState != "open":
            raise SessionError("control-unavailable", "control data channel is not open")
        self.control_channel.send(json.dumps(event, separators=(",", ":")))

    async def offer(self) -> dict:
        self.pc.addTransceiver("video", direction="recvonly")
        offer = await self.pc.createOffer()
        await self.pc.setLocalDescription(offer)
        self.manager.mark_media(self.call_id, "connecting",
                                 event="offer-created")
        return {"type": self.pc.localDescription.type, "sdp": self.pc.localDescription.sdp}

    async def answer(self, offer: dict, share_screen: bool = True) -> dict:
        await self.pc.setRemoteDescription(RTCSessionDescription(sdp=offer["sdp"],
                                                                 type=offer["type"]))
        if share_screen:
            self.add_screen()
        answer = await self.pc.createAnswer()
        await self.pc.setLocalDescription(answer)
        self.manager.mark_media(self.call_id, "connecting",
                                 event="answer-created")
        return {"type": self.pc.localDescription.type, "sdp": self.pc.localDescription.sdp}

    async def apply_answer(self, answer: dict) -> None:
        await self.pc.setRemoteDescription(RTCSessionDescription(sdp=answer["sdp"],
                                                                 type=answer["type"]))

    async def close(self):
        """幂等关闭：取消接收任务、停采集轨、关数据通道、关 PeerConnection。"""
        if self._closed:
            return
        self._closed = True
        task, self.receive_task = self.receive_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        track, self.screen_track = self.screen_track, None
        if track is not None:
            with contextlib.suppress(Exception):
                track.stop()
        channel, self.control_channel = self.control_channel, None
        if channel is not None:
            with contextlib.suppress(Exception):
                channel.close()
        with contextlib.suppress(Exception):
            await self.pc.close()


class MediaRuntime:
    def __init__(self, manager: SessionManager, snapshot_dir: Path):
        self.manager = manager
        self.snapshot_dir = snapshot_dir
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        self.peers: dict[str, PeerMedia] = {}
        # 会话结束时会话管理器要能同步摘掉这里的 peers 表。
        manager.media_runtime = self

    async def _save_frame(self, call_id: str, data: bytes) -> None:
        try:
            safe = str(uuid.UUID(str(call_id)))
        except (ValueError, TypeError, AttributeError):
            return
        path = (self.snapshot_dir / f"{safe}.jpg").resolve()
        if path.parent != self.snapshot_dir.resolve():
            return
        tmp = path.with_suffix(".jpg.tmp")
        await asyncio.to_thread(tmp.write_bytes, data)
        await asyncio.to_thread(tmp.replace, path)

    def require_available(self) -> None:
        if not available():
            raise SessionError("media-unavailable",
                               "install the media extra: pip install -e .[media]")

    def create(self, call_id: str) -> PeerMedia:
        self.require_available()
        # Repeated offers used to build a fresh RTCPeerConnection every time
        # and orphan the previous one (sockets/tasks leaking until revoke).
        existing = self.peers.get(call_id)
        if existing is not None:
            return existing
        peer = PeerMedia(call_id, self.manager, self._save_frame)
        self.peers[call_id] = peer
        self.manager.media[call_id] = peer
        return peer

    def forget(self, call_id: str) -> None:
        """会话管理器已经释放了这个 callId 的句柄 —— 摘掉本地索引。"""
        self.peers.pop(str(call_id), None)

    def get(self, call_id: str) -> PeerMedia:
        peer = self.peers.get(call_id)
        if peer is None:
            raise SessionError("no-media", "media transport not created")
        return peer

    async def close(self) -> None:
        """关闭全部 PeerConnection（daemon 退出 / 会话管理器 close 之后）。"""
        peers, self.peers = dict(self.peers), {}
        for call_id, peer in peers.items():
            self.manager.media.pop(call_id, None)
            with contextlib.suppress(Exception):
                await peer.close()
        if getattr(self.manager, "media_runtime", None) is self:
            self.manager.media_runtime = None

    def snapshot(self, call_id: str) -> Path | None:
        try:
            safe = str(uuid.UUID(str(call_id)))
        except (ValueError, TypeError, AttributeError):
            return None
        path = (self.snapshot_dir / f"{safe}.jpg").resolve()
        if path.parent != self.snapshot_dir.resolve():
            return None
        return path if path.is_file() else None
