"""Async runtime shared by flixd and `flix serve`."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

# The daemon runs inside the windowed exe (no console). Windows gives every
# console child (clip.exe) a brand-new visible terminal unless suppressed;
# 0 on non-Windows keeps Popen happy there.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

from . import DEVICE_PORT, PROBE_PORTS, is_port_text, local_ip, model
from .adb import AdbClient
from .media_session import SessionManager
from .media_transport import MediaRuntime
from .channel import PeerError, ping_v2, post_bubble, post_intent
from .desktop_api import serve_desktop_api
from .discovery import Discovery
from .server import serve_channel


def probe_ports(device_port: int = DEVICE_PORT) -> tuple[int, ...]:
    """LAN 扫描的候选端口：:data:`flixcli.PROBE_PORTS` 的顺序优先。

    PROBE_PORTS 是 8891 → 18991 → 8892（官方 Android 的真实端口放最后），
    末尾再补当前实例真正监听的 ``device_port``（隔离实例/高端口测试用）。
    去重保证同一个端口不会被探测两次。
    """
    try:
        own = int(device_port or 0)
    except (TypeError, ValueError):
        own = 0
    return tuple(dict.fromkeys((*PROBE_PORTS, own) if own else PROBE_PORTS))


class AutoPairBackoff:
    """发起侧「发现即自动配对」的重发节奏：1s → 2s → 4s → … 上限 300s。

    三件互相独立的事：
      * 去重：同一指纹从 ``begin`` 到 ``succeed``/``fail`` 期间算「在途」，
        不会并发出第二次 askPairDevice；
      * 退避：每失败一次延迟翻倍，封顶 :data:`MAX_DELAY_S`（5 分钟），
        不会每秒重打对端，也不会因为失败把事件循环刷爆；
      * 复位：配对成功后清空记录；已配对设备由调用方直接跳过，不再发起。
    ``clock`` 可注入（测试用假时钟推进时间，不用真的 sleep）。
    """

    BASE_DELAY_S = 1.0
    MAX_DELAY_S = 300.0

    def __init__(self, clock: Callable[[], float] | None = None):
        self._clock = clock or time.monotonic
        self._failures: dict[str, int] = {}
        self._next_at: dict[str, float] = {}
        self._busy: set[str] = set()

    def should_attempt(self, fp: str) -> bool:
        if not fp or fp in self._busy:
            return False
        return self._clock() >= self._next_at.get(fp, 0.0)

    def begin(self, fp: str) -> None:
        self._busy.add(fp)

    def release(self, fp: str) -> None:
        self._busy.discard(fp)

    def succeed(self, fp: str) -> None:
        self._busy.discard(fp)
        self._failures.pop(fp, None)
        self._next_at.pop(fp, None)

    def fail(self, fp: str) -> float:
        """记一次失败，返回到下次允许重试的秒数（指数退避，封顶 5 分钟）。"""
        count = self._failures.get(fp, 0)
        delay = min(self.BASE_DELAY_S * (2 ** min(count, 16)), self.MAX_DELAY_S)
        self._failures[fp] = count + 1
        self._busy.discard(fp)
        self._next_at[fp] = self._clock() + delay
        return delay

    def attempts(self, fp: str) -> int:
        return self._failures.get(fp, 0)


async def auto_pair_once(store, ident: dict, dev: dict, *,
                         device_port: int = DEVICE_PORT,
                         pair=None, ping=None) -> str:
    """发起侧「发现即自动配对」的单次尝试；返回状态码，不抛异常。

    流程：askPairDevice（extra.auto=true，码给空 —— 官方不校验，我们接收侧
    对私有网段也已放宽）→ 对端回 ``{0: success}`` → 用 /ping_v2 反证该地址
    确实自称这个指纹（announce 未签名，只凭它说自己是谁不可信）→ 写库。

    状态码：
      skip         无需发起（没有指纹/地址，或已经配对）
      disabled     autoPairLan 总开关关闭，或该设备的 autoConnect 被关
      paired       配对成功并已写库
      refused      对端拒绝（非 0 应答）
      unreachable  请求没到对端/超时
      unverifiable 对端回了成功，但 ping_v2 无法反证指纹
      mismatch     反证时对方自称的是别的指纹
    """
    from .channel import pair_device as _pair_device
    from .channel import ping_v2 as _ping_v2

    fp = str(dev.get("fingerprint") or "")
    ip = str(dev.get("ip") or "")
    if not fp or not ip or store.is_paired(fp):
        return "skip"
    # 关闭开关：autoPairLan 是「局域网自动配对」总开关（接收侧用同一个）；
    # autoConnect 保留按设备的覆盖能力，两个都打开才发起。
    if not store.auto_pair_lan_enabled() or not store.auto_connect_enabled(fp):
        return "disabled"
    try:
        port = int(dev.get("port") or DEVICE_PORT)
    except (TypeError, ValueError):
        port = DEVICE_PORT
    pair = pair or _pair_device
    ping = ping or _ping_v2
    try:
        code, message = await pair(ip, ident["fingerprint"], fp, "",
                                   port=port, auto=True)
    except Exception:  # noqa: BLE001 - 网络失败是常态，交给调用方退避
        return "unreachable"
    if code != 0:
        print(f"[pair] auto-connect {fp[:8]} refused: {message}",
              file=sys.stderr, flush=True)
        return "refused"
    # `{0: success}` 只说明对端接受了某个来源；announce 未签名，必须反证
    # 这个地址上的服务确实自称是 fp，否则等于把配对写给冒充者。
    try:
        modal = await ping(ip, ident, port=port,
                           device_port=device_port, timeout=3.0)
    except Exception:  # noqa: BLE001
        return "unverifiable"
    if not modal or modal.get("fingerprint") != fp:
        return "mismatch"
    store.add_pair(fp, store.own_pair_key())
    return "paired"


async def set_clipboard_text(text: str) -> None:
    """Best-effort clipboard write; clip.exe understands UTF-16LE with BOM."""
    if not sys.platform.startswith("win"):
        return
    proc = await asyncio.create_subprocess_exec(
        "clip", stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        creationflags=NO_WINDOW)
    data = text.encode("utf-16-le")
    try:
        await asyncio.wait_for(proc.communicate(b"\xff\xfe" + data), timeout=3)
    except (asyncio.TimeoutError, Exception):
        with contextlib.suppress(Exception):
            proc.kill()


def read_clipboard() -> str | None:
    """Local clipboard text via user32 (CF_UNICODETEXT); None if empty/error."""
    if not sys.platform.startswith("win"):
        return None
    import ctypes
    from ctypes import wintypes
    u32 = ctypes.windll.user32
    k32 = ctypes.windll.kernel32
    CF_UNICODETEXT = 13
    # Handles/pointers come back as 64-bit values; without explicit restypes
    # ctypes truncates them to 32-bit c_int and reads garbage -- observed as
    # random access violations in wstring_at (0x7F591B90-style addresses).
    u32.GetClipboardData.argtypes = [wintypes.UINT]
    u32.GetClipboardData.restype = wintypes.HANDLE
    k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    k32.GlobalLock.restype = wintypes.LPVOID
    k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    if not u32.OpenClipboard(0):
        return None
    try:
        h = u32.GetClipboardData(CF_UNICODETEXT)
        if not h:
            return None
        p = k32.GlobalLock(h)
        if not p:
            return None
        try:
            return ctypes.wstring_at(p)
        finally:
            k32.GlobalUnlock(h)
    finally:
        u32.CloseClipboard()


async def clip_sync_loop(store, ident: dict, state: dict,
                         interval: float = 1.5) -> None:
    """Official sendClipboard semantics [RT 22:23]: on local clipboard change,
    broadcast a clipboard intent to every paired device. Echoes of our own
    writes (from a remote peer) are suppressed via the shared clip_state."""
    last_sent: str | None = None
    while True:
        await asyncio.sleep(interval)
        text = await asyncio.to_thread(read_clipboard)
        if not text:
            continue
        # clip.exe keeps its UTF-16LE BOM inside the clipboard text; strip it
        # so it never loops back through peers (official echo grew 7 BOMs).
        text = text.lstrip("﻿")
        if not text or text == state.get("last_set") or text == last_sent:
            continue
        h = hashlib.sha1(text.encode("utf-8", "replace"),
                         usedforsecurity=False).hexdigest()[:12]
        intent = model.clipboard_intent(ident["fingerprint"], text)
        sent = 0
        for fp, ip, port in store.paired_targets():
            if fp == ident["fingerprint"]:
                continue
            try:
                await post_intent(ip, intent, port=port)
                sent += 1
            except (PeerError, Exception):
                continue
        if sent:
            # Only mark as sent after a success: previously last_sent was set
            # before the loop, so a clipboard change made while every peer was
            # offline was silently dropped forever.
            last_sent = text
            print(f"[clip-sync] {h} -> {sent} paired device(s)",
                  file=sys.stderr, flush=True)


def start_periodic_announce(tasks: list[asyncio.Task], announce: bool,
                            disc, ident: dict, device_port: int,
                            interval: float = 30.0) -> bool:
    """按开关创建周期公告任务；`--no-announce` 时什么都不建、返回 False。

    隔离实例（`flix serve --no-announce`）以前只跳过启动时那几次公告，30 秒
    循环仍无条件 create_task，于是照样往生产局域网广播、把设备行漏写进生产库。
    把「建不建」和「建什么」放在一起，单测可以直接断言「没建任务、没广播」。
    """
    if not announce:
        return False

    async def announce_loop() -> None:
        # Official clients only announce at startup; peers that come online
        # later (fresh app installs, replugged machines) would never learn us.
        # A short re-burst every 30s keeps discovery symmetric at zero cost.
        try:
            while True:
                await asyncio.sleep(interval)
                await asyncio.to_thread(disc.announce, ident, 2, device_port)
        except asyncio.CancelledError:
            pass

    tasks.append(asyncio.create_task(announce_loop()))
    return True


async def run_daemon(store, ident, device_port: int, api_port: int,
                     announce: bool = True, clip_sync: bool = True,
                     web_port: int = 0, multicast_if: str | None = None,
                     model_port: int = 0,
                     listen_announce: bool = False) -> int:
    # --- v2.9.0 P0-3：`--no-announce` 必须真的是「不参与发现」 -------------
    # v2.8.1 的 `--no-announce` 只跳过了「启动时发 3 次 announce」和周期广播，
    # 监听 UDP 8891、自动配对、剪贴板外发、每 60 秒主动扫 /24 全都还在。现场后果
    # 见 docs/interop-v2.9-baseline.md §6.1：一个只想做隔离实验的实例收到了真实
    # 局域网 announce、自动配对 THEWANG(192.168.237.7) 并把本机剪贴板发了一次。
    #
    # 现在的语义矩阵（也写在 docs/interop-v2.9.md）：
    #   * 默认（announce=True）           ：发 + 收 + 自动配对 + 主动扫网段（旧行为，不变）
    #   * --no-announce                   ：不发 + 不收 + 不自动配对 + 不扫网段
    #   * --no-announce --listen-announce ：不发 + 收（只记设备表）+ 不自动配对 + 不扫网段
    # 入站服务（/bubble、/intent、/file、Desktop API）在任何模式下都照常可达，
    # 手动 `flix pair` / `flix ping` 也照常可用 —— 被关掉的只有「主动参与发现」。
    listen = bool(announce or listen_announce)
    auto_pair_enabled = bool(announce)
    scan_enabled = bool(announce)
    devices: dict[str, dict] = {}
    verify_pending: set[str] = set()

    async def _verify_moved_device(dev: dict) -> None:
        """An announce may not move an already-known peer on its own.

        Announce datagrams are unsigned: anyone can claim a paired
        fingerprint and redirect routing (and outbox retries) to themselves.
        A new address is accepted only after ping_v2 proves the fingerprint
        really answers there.
        """
        fp = dev["fingerprint"]
        ip = dev.get("ip", "")
        port = int(dev.get("port") or DEVICE_PORT)
        try:
            modal = await ping_v2(ip, ident, port=port,
                                  device_port=device_port, timeout=3.0)
        except Exception:
            return
        finally:
            verify_pending.discard(fp)
        if modal.get("fingerprint") != fp:
            print(f"[discover] ignored IP move for {fp[:8]}: identity mismatch",
                  file=sys.stderr, flush=True)
            return
        devices[fp] = dev
        _record_device(store, dev, fp, ip=ip)
        print(f"[discover] {dev.get('alias')} ({fp[:8]}) moved to "
              f"{ip}:{port}", file=sys.stderr, flush=True)

    def _record_device(store, dev: dict, fp: str, *, ip: str | None = None) -> None:
        """把一台设备的身份写进设备表，并清掉同地址上的旧身份。

        一个 `(ip, port)` 只可能有一个服务在听，所以刚收到的 announce 就是该地址
        的权威身份。表里其它指向同一 `(ip, port)` 的指纹全是过期的：换过 state
        目录留下的旧指纹、别人伪造的 announce、历史测试数据。

        不清掉它们会出两类问题：
          * 界面长出「同名 · 幽灵端口」，用户点到就发不出去；
          * `resolve_target()` 可能选中那条旧的，接收方认不出 deviceId（403）。
        """
        record_ip = ip if ip is not None else dev.get("ip", "")
        store.upsert_device(fp, alias=dev.get("alias", ""),
                            device_model=dev.get("deviceModel", ""),
                            port=dev.get("port"), version=dev.get("version"),
                            ip=record_ip, os_name=dev.get("os", ""))
        try:
            device_port = int(dev.get("port") or 0)
        except (TypeError, ValueError):
            device_port = 0
        address = (record_ip or "").strip()
        if not (address and device_port):
            return
        removed = store.con.execute(
            "DELETE FROM persistence_devices"
            " WHERE ip=? AND port=? AND fingerprint<>?",
            (address, device_port, fp)).rowcount
        if removed:
            store.con.commit()
            print(f"[discover] dropped {removed} stale identity row(s) for "
                  f"{address}:{device_port}", file=sys.stderr, flush=True)

    def on_device(dev: dict) -> None:
        fp = dev.get("fingerprint")
        if not fp or fp == ident["fingerprint"]:
            return
        if not listen:
            # `--no-announce` 的硬边界：**收到的 announce 一律不处理**。正常
            # 情况下这个回调根本不会被调用（监听 socket 都没开），这里再挡一层
            # 是为了防止将来有人把 on_device 接到别的来源（扫描、GUI 刷新）上。
            return

        def _key(row: dict) -> tuple:
            # `source`/`from` differ between an announce and a scan probe;
            # comparing them caused a redundant upsert and log line on every
            # sweep for a device that had not moved.
            return (row.get("ip"), row.get("port"), row.get("alias"),
                    row.get("deviceModel"), row.get("os"), row.get("version"))

        old_dev = devices.get(fp)
        if old_dev is not None and _key(old_dev) == _key(dev):
            # Still worth a look: a peer that refused the last auto-connect
            # ask (or was offline) only gets retried on the next event for
            # this device, and an unchanged announce IS that event.
            _maybe_auto_connect(dev)
            return
        old_ip = store.device_ip(fp)[0]
        new_ip = dev.get("ip", "")
        if old_ip and new_ip and old_ip != new_ip:
            if fp not in verify_pending:
                verify_pending.add(fp)
                try:
                    asyncio.get_running_loop().create_task(
                        _verify_moved_device(dev))
                except RuntimeError:  # callback outside the loop
                    verify_pending.discard(fp)
                    devices[fp] = dev
            return
        devices[fp] = dev
        try:
            _record_device(store, dev, fp)
        except Exception as e:
            print(f"[store] {e}", file=sys.stderr, flush=True)
            return
        # 一个 (ip, port) 只有一个服务在听，所以刚刚收到的这条 announce 就是
        # 该地址的**权威**身份（冲突清理在 _record_device 里做）。
        if api_publish:
            api_publish({"type": "devicesChanged",
                         "payload": list(devices.values())})
        print(f"[discover] {dev.get('alias')} ({fp[:8]}) at "
              f"{dev.get('ip')}:{dev.get('port')}", file=sys.stderr, flush=True)
        _maybe_auto_connect(dev)

    # -- auto-connect ------------------------------------------------------
    # 发现即配对（发起侧）：新出现且未配对的设备会自动收到一次 askPairDevice
    # （extra.auto=true）。接收侧（server.py）对私有网段直接回 {0: success}，
    # 所以同网段两台机器无需人工点击；USB/adb reverse 的来源是 127.0.0.1，
    # 接收侧同样视为私有地址，因此 USB 场景也能自动配对。
    # 重发节奏由 AutoPairBackoff 管：失败 1s/2s/4s… 封顶 5 分钟，成功即复位；
    # 同一指纹在请求在途时不并发重发，已配对设备直接跳过。
    auto_pair_backoff = AutoPairBackoff()

    async def _auto_pair(dev: dict) -> None:
        fp = dev.get("fingerprint") or ""
        try:
            outcome = await auto_pair_once(store, ident, dev,
                                           device_port=device_port)
        except Exception as error:  # noqa: BLE001 - 一次失败不能拖垮发现循环
            outcome = "error"
            print(f"[pair] auto-connect {fp[:8]} crashed: {error}",
                  file=sys.stderr, flush=True)
        if outcome == "paired":
            auto_pair_backoff.succeed(fp)
            if api_publish:
                api_publish({"type": "pairChanged",
                             "payload": {"fingerprint": fp, "auto": True}})
            print(f"[pair] auto-connected {dev.get('alias')} ({fp[:8]})",
                  file=sys.stderr, flush=True)
        elif outcome in ("skip", "disabled"):
            # 不需要/不允许发起：清掉在途标记与退避记录，用户随后手动打开
            # 开关时下一次发现可以立即重试。
            auto_pair_backoff.succeed(fp)
        else:
            delay = auto_pair_backoff.fail(fp)
            print(f"[pair] auto-connect {fp[:8]} {outcome}; retry in "
                  f"{delay:.0f}s", file=sys.stderr, flush=True)

    def _maybe_auto_connect(dev: dict) -> None:
        fp = dev.get("fingerprint") or ""
        if not auto_pair_enabled:
            # --no-announce：自动配对是「写对端设备表 + 建立信任」的动作，
            # 隔离模式下必须完全不发生（§6.1 的起点就是这一行）。
            return
        if not fp or not dev.get("ip") or store.is_paired(fp):
            return
        if not store.auto_pair_lan_enabled() or not store.auto_connect_enabled(fp):
            return
        if not auto_pair_backoff.should_attempt(fp):
            return
        auto_pair_backoff.begin(fp)
        try:
            asyncio.get_running_loop().create_task(_auto_pair(dev))
        except RuntimeError:  # 回调不在事件循环里（测试/CLI 一次性路径）
            auto_pair_backoff.release(fp)

    def resolve(to: str) -> tuple[str | None, int, str]:
        """fingerprint (exact/prefix) or ip[:port] -> (ip, port, fingerprint)."""
        port = DEVICE_PORT
        target = to
        head, _, tail = to.rpartition(":")
        if is_port_text(tail):
            target, port = head, int(tail)
        dev = devices.get(to) or devices.get(target) or {}
        if not dev:
            for row in store.devices():
                if row["fingerprint"].startswith(target) and row.get("ip"):
                    dev = {"ip": row["ip"], "fingerprint": row["fingerprint"],
                           "port": row.get("port") or port}
                    break
        ip = dev.get("ip") or target
        fp = dev.get("fingerprint", to)
        p = dev.get("port") or port
        if not (ip and is_port_text(ip.replace(".", ""))):
            return None, p, fp
        return ip, p, fp

    async def send_text(to: str, text: str) -> dict:
        from .outbox import send_text as durable_send
        result = await durable_send(store, ident, to, text)
        bubble = result.pop("bubble", None)
        if bubble and result.get("state") in ("delivered", "queued"):
            # Echo locally so the transcript shows the message either way; the
            # outbox row carries the real delivery state.
            store.add_text_bubble(bubble["id"], bubble["from"], bubble["to"],
                                  bubble["content"], bubble["time"],
                                  bubble.get("groupId") or "")
            if api_publish:
                api_publish({"type": "bubbleChanged",
                             "payload": {"bubbleId": bubble["id"], "type": "text"}})
        return result

    clip_state = {"last_set": None}

    async def _set_clipboard(text: str) -> None:
        await set_clipboard_text(text)
        clip_state["last_set"] = text   # suppress our own echo in clip_sync

    from .webrtc import SignalHub, make_signal_app
    hub = SignalHub()
    adb_client = AdbClient()

    def peer_ip(fp: str) -> str | None:
        row = store.con.execute(
            "SELECT COALESCE(ip, '') FROM persistence_devices WHERE fingerprint=?", (fp,)
        ).fetchone()
        return row[0] if row and row[0] else None

    api_publish = None
    media_manager = SessionManager(ident["fingerprint"], store.is_paired, peer_ip)
    media_manager.on_event(lambda event: api_publish(event) if api_publish else None)
    media_dir = Path(store.prefs().get("mediaSnapshotDir") or
                     (Path(store.path).parent / "media_snapshots"))
    media_runtime = MediaRuntime(media_manager, media_dir)

    channel_runner, publish = await serve_channel(store, ident, device_port,
                                                  clipboard_setter=_set_clipboard,
                                                  signal_hub=hub,
                                                  media_manager=media_manager,
                                                  media_runtime=media_runtime)
    async def scan_now() -> list[dict]:
        """Active LAN sweep, then a unicast announce round.

        The sweep finds peers whose port answers (ours by ping_v2, official by
        a bare TCP connect). The unicast announce then hands our modal to
        every candidate IP, because official clients never answer a probe but
        do parse a valid announce arriving on UDP 8891 — that is what makes
        them show us without restarting.

        扫描端口取 probe_ports(device_port)：8891 → 18991 → 8892（官方
        Android Flix 2.0.7 只监听 8892），末尾再补本实例端口。
        """
        from .discovery import local_hosts, scan_lan
        hosts = local_hosts(disc.iface)
        found = await scan_lan(
            on_device, ident, device_port,
            hosts=hosts or None,
            ports=probe_ports(device_port))
        try:
            await asyncio.to_thread(disc.announce_unicast, ident, hosts)
        except Exception as exc:  # announce is best effort, never fatal
            print(f"[scan] unicast announce failed: {exc}",
                  file=sys.stderr, flush=True)
        return found

    api_runner, api_publish = await serve_desktop_api(store, ident, send_text,
                                                      api_port,
                                                      channel_port=device_port,
                                                      webrtc_hub=hub,
                                                      adb_client=adb_client,
                                                      media_manager=media_manager,
                                                      media_runtime=media_runtime,
                                                      scan_fn=(scan_now
                                                               if scan_enabled
                                                               else None))

    web_runner = None
    if web_port:
        from .webapp import make_web_app
        from aiohttp import web as _web

        def _save_dir() -> str:
            p = store.prefs()
            import os
            d = p.get("saveDir") or os.path.join(
                os.path.expanduser("~"), "Downloads")
            os.makedirs(d, exist_ok=True)
            return d

        def _on_web_text(text: str) -> None:
            from .model import text_bubble
            b = text_bubble("web-visitor", ident["fingerprint"], text)
            store.add_text_bubble(b["id"], b["from"], b["to"], text,
                                  b["time"], "")
            if api_publish:
                api_publish({"type": "bubbleChanged",
                             "payload": {"bubbleId": b["id"], "type": "text"}})

        wapp, _push = make_web_app(store, ident, _on_web_text, _save_dir,
                                   channel_port=device_port,
                                   send_text_fn=send_text)
        wr = _web.AppRunner(wapp)
        await wr.setup()
        await _web.TCPSite(wr, "0.0.0.0", web_port).start()
        web_runner = wr
        pin = store.own_web_pin()
        print(f"[flixd] web send page on http://0.0.0.0:{web_port}  PIN: {pin}",
              file=sys.stderr)
    model_runner = None
    # The model gateway is a side channel: whatever happens to it (bad config,
    # port taken by a standalone `flix models start`) must never take the
    # device channel and the desktop API down with it.
    if not model_port:
        # The GUI toggle persists "enabled", so a plain restart keeps sharing.
        try:
            from .model_gateway import load_config as _load_model_gw
            _gw = _load_model_gw(store)
            if _gw.get("enabled"):
                model_port = int(_gw["port"])
        except (OSError, ValueError, TypeError) as e:
            print(f"[flixd] model gateway config ignored: {e}",
                  file=sys.stderr, flush=True)
            model_port = 0
    if model_port:
        try:
            from aiohttp import web as _webgw
            from .model_gateway import load_config as _load_model_cfg
            from .model_gateway import make_model_app
            mcfg = _load_model_cfg(store)
            mcfg["port"] = model_port
            mr = _webgw.AppRunner(make_model_app(store, mcfg))
            await mr.setup()
            await _webgw.TCPSite(mr, "0.0.0.0", model_port).start()
            model_runner = mr
            print(f"[flixd] model gateway on http://0.0.0.0:{model_port} -> "
                  f"{mcfg['upstream']}", file=sys.stderr, flush=True)
        except (OSError, ValueError, TypeError) as e:
            print(f"[flixd] model gateway unavailable on port {model_port}: "
                  f"{e} (device channel keeps running)", file=sys.stderr,
                  flush=True)
            model_runner = None
    disc = Discovery(on_device, multicast_if)
    bound = False
    if listen:
        bound = await disc.start()
        if bound:
            print(f"[flixd] discovery multicast via "
                  f"{disc.iface or 'default interface'}",
                  file=sys.stderr, flush=True)
    else:
        # v2.9.0 P0-3：`--no-announce` 不再打开监听 socket。这一条就是 §6.1
        # 事故的入口 —— 只要 socket 开着，真实局域网的 announce 就会进
        # `on_device`，接下来就该自动配对 + 剪贴板外发了。
        print("[flixd] discovery disabled (--no-announce): not sending, not "
              "listening, not auto-pairing, not scanning", file=sys.stderr,
              flush=True)
    if announce:
        # Sending has its own socket and must not depend on the listen bind:
        # when another process owns UDP 8891 we can still be discovered by
        # phones and official clients, even though we cannot hear announces.
        disc.announce(ident, port=device_port)
        await asyncio.sleep(0.5)
        disc.announce(ident, times=3, port=device_port)
        if not bound:
            print("[flixd] discovery listen unavailable; announcing send-only "
                  "and falling back to active LAN scan", file=sys.stderr,
                  flush=True)

    tasks: list[asyncio.Task] = []
    if clip_sync:
        tasks.append(asyncio.create_task(clip_sync_loop(store, ident, clip_state)))
        print("[flixd] clipboard sync enabled for paired devices",
              file=sys.stderr)
        if not listen:
            # 隔离实验最常见的踩坑点：只加 --no-announce 就以为「什么都不会
            # 发出去」，但剪贴板仍会推给 store 里已有的已配对设备（本轮
            # §6.1 就是这条路径把剪贴板推给了 192.168.237.7）。不改变行为，
            # 但把风险说到脸上。
            print("[flixd] WARNING --no-announce does not disable clipboard "
                  "sync: already-paired devices still receive your clipboard. "
                  "Add --no-clip-sync for an isolated experiment.",
                  file=sys.stderr, flush=True)

    # --no-announce / 隔离实例：连周期广播任务一起不建（以前只跳过了启动那几次，
    # 30 秒循环照常广播，于是 `--no-announce` 是个空开关）。
    if start_periodic_announce(tasks, announce, disc, ident, device_port):
        print("[flixd] periodic announce every 30s", file=sys.stderr, flush=True)

    async def startup_scan() -> None:
        # 常驻扫描：官方客户端只在启动时公告一次，且不回答任何探测；只扫
        # 一次的话，比我们先开机、或中途换网络的设备永远发现不了。每 60 秒
        # 主动扫一遍 /24（TCP 连接 8891），再单播一轮公告，版本无关。
        first = True
        while True:
            try:
                if first:
                    await asyncio.sleep(2)
                    first = False
                else:
                    await asyncio.sleep(60)
                found = await scan_now()
                if found:
                    names = ", ".join(
                        f"{d.get('alias') or d['fingerprint'][:8]}"
                        f"@{d.get('ip')}:{d.get('port')}" for d in found)
                    print(f"[scan] discovered {names}", file=sys.stderr, flush=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[scan] {exc}", file=sys.stderr, flush=True)

    if scan_enabled:
        # 主动扫描常驻：每 60 秒一次，配合 /api/discover/scan 手动触发。
        tasks.append(asyncio.create_task(startup_scan()))
        print("[flixd] active LAN scan every 60s; on-demand via /api/discover/scan",
              file=sys.stderr, flush=True)

    async def agent_outbox_loop() -> None:
        # An agent envelope queued while the peer was offline must still land
        # when it comes back; the sender's tool call already returned "queued".
        from .agentlink import flush_outbox
        try:
            while True:
                await asyncio.sleep(30)
                try:
                    result = await flush_outbox(store, ident)
                except Exception as exc:  # never let one bad peer kill the loop
                    print(f"[flixd] agent outbox: {exc}", file=sys.stderr, flush=True)
                    continue
                if result.get("sent"):
                    print(f"[flixd] agent outbox delivered {result['sent']}",
                          file=sys.stderr, flush=True)
        except asyncio.CancelledError:
            pass

    tasks.append(asyncio.create_task(agent_outbox_loop()))

    async def outbox_loop() -> None:
        # Text bubbles are persisted before the first attempt, so a peer that is
        # only briefly offline gets them on a later pass (30 s, TTL 7 days).
        from .outbox import flush as flush_text_outbox
        try:
            while True:
                await asyncio.sleep(30)
                try:
                    result = await flush_text_outbox(store)
                except Exception as exc:  # never let one bad row kill the loop
                    print(f"[flixd] outbox: {exc}", file=sys.stderr, flush=True)
                    continue
                if result.get("sent") or result.get("failed"):
                    print(f"[flixd] outbox delivered {result['sent']} "
                          f"failed {result['failed']} pending {result['pending']}",
                          file=sys.stderr, flush=True)
        except asyncio.CancelledError:
            pass

    tasks.append(asyncio.create_task(outbox_loop()))

    async def presence_probe_loop() -> None:
        # Official clients only announce at startup, so their seenAt would fall
        # outside the 90s presence TTL. Probe each known device with the normal
        # /ping_v2 handshake and refresh seenAt on success. Failures leave the
        # stored timestamp untouched (the device simply reads as offline).
        try:
            while True:
                await asyncio.sleep(3)
                peers = [row for row in store.devices()
                         if row.get("fingerprint") and row.get("ip")
                         and row.get("port")
                         and row.get("fingerprint") != ident["fingerprint"]]
                # Probes used to run serially (3 s each): with ~10 unreachable
                # history rows one pass exceeded the 90 s presence TTL and
                # flipped *online* devices to offline. Bound concurrency so a
                # large table cannot stall the loop or the event loop.
                sem = asyncio.Semaphore(8)

                async def probe(row, sem=sem) -> bool:
                    async with sem:
                        fp = row["fingerprint"]
                        ip = row["ip"]
                        port = int(row["port"])
                        try:
                            modal = await ping_v2(ip, ident, port=port,
                                                  device_port=device_port,
                                                  timeout=3.0)
                        except Exception:
                            return False
                        try:
                            store.upsert_device(
                                fp, alias=modal.get("alias", ""),
                                device_model=modal.get("deviceModel", ""),
                                port=modal.get("port") or port,
                                version=modal.get("version"), ip=ip,
                                os_name=modal.get("os", ""))
                            return True
                        except Exception as e:
                            print(f"[presence] {e}", file=sys.stderr, flush=True)
                            return False

                refreshed = sum(await asyncio.gather(
                    *(probe(row) for row in peers))) if peers else 0
                if refreshed:
                    print(f"[presence] refreshed {refreshed} device(s)",
                          file=sys.stderr, flush=True)
                await asyncio.sleep(60)
        except asyncio.CancelledError:
            pass

    if scan_enabled:
        # presence 探测每 60 秒对**设备表里的每一条**发一次 /ping_v2。它在隔离
        # 模式下必须一起停：ping_v2 的官方语义是「把请求体里的 deviceModal 写进
        # 对端设备表」，也就是一条**出站写操作**（G4 的现场就是这么暴露的）。
        tasks.append(asyncio.create_task(presence_probe_loop()))
        print("[flixd] presence probe every 60s", file=sys.stderr, flush=True)
    else:
        print("[flixd] presence probe disabled (isolation mode): no outbound "
              "ping_v2 to known devices", file=sys.stderr, flush=True)

    print(f"[flixd] identity {ident['fingerprint']} alias {ident['alias']} "
          f"ip {local_ip()}", file=sys.stderr)
    print(f"[flixd] device channel on 0.0.0.0:{device_port}; "
          f"desktop API on 127.0.0.1:{api_port}", file=sys.stderr)
    try:
        while True:
            await asyncio.sleep(3600)
    except asyncio.CancelledError:
        pass
    finally:
        for t in tasks:
            t.cancel()
        await disc.close()
        if web_runner:
            with contextlib.suppress(Exception):
                await web_runner.cleanup()
        if model_runner:
            with contextlib.suppress(Exception):
                await model_runner.cleanup()
        # 退出前把远程会话收拾干净：结束每个活动会话（last_error=
        # daemon-shutdown）、取消看门狗/接收任务、关掉 PeerConnection。
        # 少了这一步，daemon 停下时 asyncio 会打一片 "Task was destroyed but it
        # is pending"，aiortc 的 UDP 句柄也要等进程退完才释放。
        with contextlib.suppress(Exception):
            await media_manager.close()
        with contextlib.suppress(Exception):
            await media_runtime.close()
        with contextlib.suppress(Exception):
            await channel_runner.cleanup()
        with contextlib.suppress(Exception):
            await api_runner.cleanup()
    return 0
