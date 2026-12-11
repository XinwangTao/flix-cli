"""远程会话（屏幕共享/控制）验收脚本：指标 + 四条清理路径。

用法：
    python tests/integration/media_loopback.py              # 伪 transport，无需 aiortc
    python tests/integration/media_loopback.py --with-media  # 真 aiortc 回环（需 [media] extra）

为什么单独一个脚本：真 aiortc 回环要装可选依赖、在 Windows 上还得避开 Proactor
事件循环，不适合塞进 4 分钟的全量回归。同样的断言在 pytest 里也有
（tests/test_media_session.py::SessionTeardownTests /
 tests/test_media_http.py::MediaSessionApiTests），这里提供的是**一条可复现命令**
和一份不同实现的交叉验证（伪 transport vs 真 PeerConnection）。

退出码：0 = 全 PASS，1 = 有 FAIL。
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import gc
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from flixcli.config import Store                    # noqa: E402
from flixcli.media_session import SessionManager     # noqa: E402
from flixcli.media_transport import (                # noqa: E402
    MediaRuntime, PeerMedia, available,
)

A = "a" * 36
B = "b" * 36
IPS = {A: "127.0.0.1", B: "127.0.0.1"}
CONTRACT_INT_FIELDS = ("frames_sent", "frames_received", "bytes_sent",
                       "bytes_received", "started_at")

checks: list[tuple[str, bool, str]] = []


def record(name: str, ok: bool, detail: str = "") -> None:
    checks.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name:<32} {detail[:110]}")


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakePeer:
    """伪 transport：有内部任务 + 异步 close（和 PeerMedia 同形状）。"""

    def __init__(self):
        self.close_calls = 0
        self.worker = asyncio.create_task(asyncio.sleep(60))

    async def close(self):
        self.close_calls += 1
        self.worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.worker


def paired(fp: str) -> bool:
    return fp in IPS


def live_session(manager: SessionManager, caps=("view",), peer=B, handle=None):
    request = manager.request(peer, list(caps), incoming=True,
                              peer_public_key=SessionManager._new_key()[1])
    call_id = request["callId"]
    manager.approve(call_id, list(caps))
    manager.media[call_id] = handle or FakePeer()
    manager.mark_media(call_id, "active", event="media-connected")
    return call_id, manager.media[call_id]


async def check_metrics(manager) -> None:
    call_id, _handle = live_session(manager)
    row = manager.describe(call_id)
    missing = [key for key in CONTRACT_INT_FIELDS if not isinstance(row.get(key), int)]
    record("metrics: 契约字段类型", not missing,
           f"callId={call_id[:8]} 缺/类型错={missing or '无'}")
    ok = (row["last_error"] is None and row["ended_at"] is None
          and row["frames_sent"] == 0 and row["bytes_received"] == 0)
    manager.note_frame(call_id, "sent", 100)
    manager.note_frame(call_id, "received", 250)
    after = manager.describe(call_id)
    ok = ok and after["frames_sent"] == 1 and after["bytes_sent"] == 100
    ok = ok and after["frames_received"] == 1 and after["bytes_received"] == 250
    record("metrics: 初值与计数", ok, f"{after['framesSent']}/{after['framesReceived']} 帧")


async def check_hangup(manager) -> None:
    call_id, handle = live_session(manager)
    manager.revoke(call_id, "peer hangup")
    await manager.drain()
    row = manager.describe(call_id)
    ok = (call_id not in manager.live and row["last_error"] == "peer-hangup"
          and row["ended_at"] is not None and handle.close_calls == 1
          and handle.worker.cancelled() and call_id not in manager.media)
    record("清理①: 对端 hangup", ok,
           f"state={row['state']} last_error={row['last_error']}")


async def check_frame_timeout() -> None:
    clock = Clock()
    manager = SessionManager(A, paired, IPS.__getitem__, clock, frame_timeout=2.0)
    try:
        call_id, handle = live_session(manager)
        manager.note_frame(call_id, "received", 10)
        clock.now += 1.5
        early = manager.enforce(call_id)          # 还没到阈值
        clock.now += 1.0
        ended = manager.enforce(call_id)          # 过了阈值
        await manager.drain()                     # 等传输层 close 真正跑完
        row = manager.describe(call_id)
        ok = (early == [] and ended == [call_id]
              and row["last_error"] == "frame-timeout"
              and call_id not in manager.live and handle.close_calls == 1
              and call_id not in manager.media)
        record("清理②: 无帧超时", ok,
               f"last_error={row['last_error']} 句柄关闭={handle.close_calls}")
    finally:
        await manager.close()


async def check_capability_revoke(root: Path) -> None:
    store = Store(root / "grants.db")
    manager = SessionManager(A, store.is_paired, IPS.__getitem__, Clock(),
                             store.has_grant, frame_timeout=0)
    try:
        store.upsert_device(B, ip="127.0.0.1")
        store.add_pair(B, "0000")
        store.grant(B, "screen")
        store.grant(B, "control")
        call_id, handle = live_session(manager, caps=("view", "control"))
        store.revoke_grant(B, "control")
        from flixcli.media_session import SessionError
        try:
            manager.handle_control(call_id, {"v": 1, "seq": 1, "kind": "pointer",
                                             "x": 0.1, "y": 0.2})
            denied = ""
        except SessionError as exc:
            denied = exc.kind
        await manager.drain()
        row = manager.describe(call_id)
        ok = (denied == "capability-not-granted"
              and row["last_error"] == "capability-revoked"
              and call_id not in manager.live and handle.close_calls == 1
              and call_id not in manager.media)
        record("清理③: 能力中途撤销", ok,
               f"403={denied} last_error={row['last_error']}")
    finally:
        await manager.close()
        store.close()


async def check_daemon_close() -> None:
    manager = SessionManager(A, paired, IPS.__getitem__, frame_timeout=30.0,
                             frame_poll=0.01)
    first, first_handle = live_session(manager)
    second, second_handle = live_session(manager, caps=("view", "control"))
    watchdog_alive = first in manager._watchdogs
    await manager.close()
    gc.collect()
    await asyncio.sleep(0)
    stray = [task for task in asyncio.all_tasks()
             if task is not asyncio.current_task()]
    ok = (manager.live == {} and manager.media == {} and manager.sessions == {}
          and manager._tasks == {} and manager.closed
          and first_handle.worker.cancelled() and second_handle.worker.cancelled()
          and not stray and watchdog_alive)
    record("清理④: daemon 退出", ok,
           f"残留任务={len(stray)} 看门狗={watchdog_alive}")


async def check_real_media(root: Path) -> None:
    """真 aiortc：offer/answer + close 后会话与句柄都干净。"""
    manager_a = SessionManager(A, paired, IPS.__getitem__, frame_timeout=5.0)
    manager_b = SessionManager(B, paired, IPS.__getitem__, frame_timeout=5.0)
    request = manager_a.request(B, ["view"])
    incoming = manager_b.request(A, ["view"], incoming=True,
                                 call_id=request["callId"],
                                 source_ip="127.0.0.1",
                                 peer_public_key=request["publicKey"])
    decision = manager_b.approve(incoming["callId"], ["view"])
    manager_a.accept_decision(request["callId"], decision["approved"],
                              decision["publicKey"], decision["expiresAt"] / 1000)
    runtime_a = MediaRuntime(manager_a, root / "frames-a")
    runtime_b = MediaRuntime(manager_b, root / "frames-b")
    offer_peer = runtime_a.create(request["callId"])
    answer_peer = runtime_b.create(request["callId"])
    offer_peer.add_control_channel()
    offer = await offer_peer.offer()
    answer = await answer_peer.answer(offer, share_screen=False)
    await offer_peer.apply_answer(answer)
    await asyncio.sleep(0.3)
    state = manager_a.require(request["callId"]).state
    await manager_a.close()
    await manager_b.close()
    await runtime_a.close()
    await runtime_b.close()
    ok = (state in ("connecting", "active")
          and manager_a.live == {} and manager_a.media == {}
          and manager_b.live == {} and manager_b.media == {}
          and runtime_a.peers == {} and runtime_b.peers == {})
    record("真 aiortc 回环 + 关闭", ok, f"state={state}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--with-media", action="store_true",
                        help="再跑一遍真 aiortc 回环（需要 [media] extra）")
    args = parser.parse_args()

    async def run() -> None:
        manager = SessionManager(A, paired, IPS.__getitem__, frame_timeout=0)
        try:
            await check_metrics(manager)
            await check_hangup(manager)
        finally:
            await manager.close()
        await check_frame_timeout()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            await check_capability_revoke(root)
            await check_daemon_close()
            if args.with_media:
                if available():
                    await check_real_media(root)
                else:
                    record("真 aiortc 回环 + 关闭", False,
                           "media extra 未安装（pip install -e .[media]）")

    asyncio.run(run())
    failed = [name for name, ok, _ in checks if not ok]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} PASS"
          + (f"；失败：{', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
