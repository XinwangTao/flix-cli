"""Device channel HTTP server (TCP 8891 by default) mirroring official semantics.

Confirmed official behaviors (reverse/protocol.md §2-§3, §8):
- POST /bubble  -> 200 "received bubble" (plain text); text stored, file
                   bubbles (type=3, content={state:int, meta:{...}}) recorded
                   as pending transfers.
- POST /intent  -> 200 literal "{0: success}" on clipboard intent;
                   500 "receive intent failed" on decode failure.
- POST /file?share_id=<rid>&file_name=<name> -> raw chunked body written to
                   the save dir when a pending file bubble has that rid; 200.
- unknown route -> 404 "Route not found" (plain text).
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import ipaddress
import json
import os
import sys
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

from aiohttp import web

from . import DEVICE_PORT, model
from .media_session import SessionError
from . import ptyshell
from .remoteshell import DEFAULT_TIMEOUT_S, run_command


# rdShell gets its own worker pool. It used to share asyncio's default
# executor, so a burst of remote commands competed with PTY reads and media
# work; a dedicated pool keeps LAN SSH independent of everything else.
_SHELL_POOL = ThreadPoolExecutor(
    max_workers=max(1, int(os.environ.get("FLIX_RD_SHELL_MAX", "16")
                           or 16)),
    thread_name_prefix="rd-shell")


def _log_shell_failure(sid: str, sender: str, command: str, exc: BaseException) -> None:
    """Leave a trace behind when an rdShell request dies.

    Without this the daemon answered a bare aiohttp 500, which looks the same
    from the peer as a crashed process and left the operator nothing to grep
    for.
    """
    who = str(sender)[:8] if sender else "?"
    row_id = str(sid)[:8] if sid else "?"
    shown = command if isinstance(command, str) else repr(command)
    print(f"[shell] {who} failed: {type(exc).__name__}: {exc} "
          f"cmd={shown[:120]!r} id={row_id}", file=sys.stderr, flush=True)
    traceback.print_exception(type(exc), exc, exc.__traceback__, file=sys.stderr)
    sys.stderr.flush()


def _to_int(v, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _to_float(v, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


DEFAULT_MAX_FILE_BYTES = 4 * 1024 * 1024 * 1024


def _save_dir(store) -> str:
    p = store.prefs()
    d = p.get("saveDir") or os.path.join(os.path.expanduser("~"), "Downloads")
    os.makedirs(d, exist_ok=True)
    return d


def _max_file_bytes(store) -> int:
    value = store.prefs().get("max_receive_bytes", DEFAULT_MAX_FILE_BYTES)
    try:
        declared = int(value)
    except (TypeError, ValueError):
        return DEFAULT_MAX_FILE_BYTES
    # 0 (or a negative) must mean "no explicit cap". Clamping it to 1 byte made
    # every incoming file fail on the receiving side with no visible error.
    if declared <= 0:
        return DEFAULT_MAX_FILE_BYTES
    return min(declared, DEFAULT_MAX_FILE_BYTES)


def _is_private_remote(remote: str) -> bool:
    """来源是否在同一私有网段（用于「局域网自动配对」的准入判断）。

    只放行 RFC1918 与链路本地地址：公网来源永远不自动配对，未知/非法的
    remote 也不放行（宁可让人手工点一下，也不给公网开自动信任的口子）。
    """
    try:
        addr = ipaddress.ip_address((remote or "").strip())
    except ValueError:
        return False
    return bool(addr.is_private or addr.is_link_local)


def _device_ip(store, fingerprint: str) -> str:
    row = store.con.execute(
        "SELECT COALESCE(ip,'') FROM persistence_devices WHERE fingerprint=?",
        (fingerprint,)).fetchone()
    return row[0] if row else ""


def _record_peer_ip(store, fingerprint: str, ip: str) -> None:
    """Remember where a paired peer lives; sensitive routes compare against it.

    Never clobbers an existing address: a stale announce must not be able to
    redirect an established peer (discovery poisoning).
    """
    if not fingerprint or not ip:
        return
    had = store.con.execute(
        "SELECT 1 FROM persistence_devices WHERE fingerprint=?",
        (fingerprint,)).fetchone()
    if had:
        store.con.execute(
            "UPDATE persistence_devices SET ip=? WHERE fingerprint=?"
            " AND COALESCE(ip,'')=''", (ip, fingerprint))
    else:
        store.upsert_device(fingerprint, ip=ip, port=DEVICE_PORT)
    store.con.commit()


# 地址漂移自愈的限流：IP 只是缓存的位置，配对身份才是 fingerprint，但「来源变了」
# 不能无条件改写设备表，否则任何知道某设备 fingerprint 的局域网主机都能把它的地址
# 挪走（后续的「来源 IP 一致」校验就形同虚设）。这里按 fingerprint 计次数，且计数
# 发生在探测**之前**——被拒的尝试也计入，避免伪造来源无限触发对局域网的 ping_v2。
ADDRESS_HEAL_LIMIT = 3
ADDRESS_HEAL_WINDOW_S = 3600.0
_address_heal_marks: dict[str, list[float]] = {}


def _address_heal_allowed(fingerprint: str, now: float | None = None) -> bool:
    """同一 fingerprint 每小时最多 ADDRESS_HEAL_LIMIT 次自愈尝试（进程内）。"""
    now = time.monotonic() if now is None else now
    marks = [t for t in _address_heal_marks.get(fingerprint, [])
             if now - t < ADDRESS_HEAL_WINDOW_S]
    if len(marks) >= ADDRESS_HEAL_LIMIT:
        _address_heal_marks[fingerprint] = marks
        return False
    marks.append(now)
    _address_heal_marks[fingerprint] = marks
    return True


def _heal_peer_ip(store, fingerprint: str, ip: str) -> str:
    """地址自愈：把 ping_v2 已证实的来源地址写回设备表，返回旧地址。

    与 `_record_peer_ip` 不同，这里**必须**覆盖旧值：地址漂移的语义就是旧地址
    已经失效。调用点必须先完成 ping_v2 指纹自证。
    """
    row = store.con.execute(
        "SELECT COALESCE(ip,'') FROM persistence_devices WHERE fingerprint=?",
        (fingerprint,)).fetchone()
    old = row[0] if row else ""
    if row:
        store.con.execute(
            "UPDATE persistence_devices SET ip=? WHERE fingerprint=?",
            (ip, fingerprint))
        store.con.commit()
    else:
        store.upsert_device(fingerprint, ip=ip, port=DEVICE_PORT)
    return old


def _candidate_ports(ports) -> list[int]:
    """去重并丢掉非法端口，保持调用方给的优先级。"""
    tried: list[int] = []
    for port in ports:
        try:
            port = int(port or 0)
        except (TypeError, ValueError):
            continue
        if port and 0 < port < 65536 and port not in tried:
            tried.append(port)
    return tried


async def _ping_peer_modals(ip: str, ports, ident: dict, device_port: int,
                            timeout: float = 2.0) -> list[dict]:
    """向候选端口并发 /ping_v2，返回所有正常应答的 deviceModal。"""
    from .channel import ping_v2
    tried = _candidate_ports(ports)
    if not tried:
        return []

    async def probe(port: int):
        try:
            return await ping_v2(ip, ident, port=port,
                                 device_port=device_port, timeout=timeout)
        except Exception:
            return None

    modals = await asyncio.gather(*(probe(port) for port in tried))
    return [m for m in modals if isinstance(m, dict)]


async def _prove_peer_at(fingerprint: str, ip: str, ports, ident: dict,
                         device_port: int, timeout: float = 2.0) -> tuple[bool, str]:
    """让 `ip` 上的对端用 /ping_v2 自报 fingerprint，并核对是否一致。

    返回 (是否通过, 诊断说明)：说明里区分「没人应答」与「应答的 fingerprint
    不是它」，前者是网络问题，后者是身份不符，用户看到的处理方式不同。
    """
    modals = await _ping_peer_modals(ip, ports, ident, device_port, timeout)
    tried = _candidate_ports(ports)
    if not modals:
        return False, (f"no ping_v2 answer at {ip} on port(s) "
                       f"{','.join(str(p) for p in tried)}")
    seen = sorted({str(m.get("fingerprint") or "") for m in modals} - {""})
    if fingerprint in seen:
        return True, "verified"
    return False, (f"ping_v2 at {ip} answered fingerprint(s) {seen or ['<none>']},"
                   f" not {fingerprint}")


async def _peer_answered_at(fingerprint: str, ip: str, ports,
                            ident: dict, device_port: int) -> bool:
    """Does `fingerprint` really answer /ping_v2 at `ip` on any candidate port?

    Auto-connect writes a pair without asking a human, so the pairing decision
    must rest on proof of identity rather than on a claim in the intent body:
    the fingerprint is public on the wire and anyone could send it.
    """
    ok, _why = await _prove_peer_at(fingerprint, ip, ports, ident, device_port)
    return ok


async def _heal_source_address(store, sender: str, remote: str, expected_ip: str,
                               ident: dict, device_port: int) -> tuple[bool, str]:
    """来源地址与设备表不一致时：先自证身份，再自愈；返回 (是否放行, 失败原因)。

    旧行为是直接 403 `source mismatch`：DHCP 换址、手机从 Wi-Fi 切到 USB 桥或 NAT
    之后，手机端只看到 upload-failed/sendfile failed，桌面日志也看不出「其实是
    地址漂移」。这里把「来源 IP 相等」换成「对端在 ping_v2 里自报同一个
    fingerprint」——身份证明从地址变成指纹；/bubble、/intent、/shell/pty、/file
    所有入口共用这一套。
    """
    if not _address_heal_allowed(sender):
        print(f"[trust] address heal rate-limited fp={sender} "
              f"(>{ADDRESS_HEAL_LIMIT}/h) expected={expected_ip} "
              f"remote={remote}", file=sys.stderr, flush=True)
        return False, (f"address drift self-heal limit reached "
                       f"({ADDRESS_HEAL_LIMIT}/h); refusing to move "
                       f"{expected_ip} -> {remote}")
    row = store.con.execute(
        "SELECT COALESCE(port, 0) FROM persistence_devices WHERE fingerprint=?",
        (sender,)).fetchone()
    stored_port = int(row[0]) if row and row[0] else DEVICE_PORT
    # 先试该 peer 存储的端口，再试两个常规设备端口（8891 首选 / 18991 备选）。
    ports = [stored_port, DEVICE_PORT, 18991]
    ok, why = await _prove_peer_at(sender, remote, ports, ident, device_port)
    if not ok:
        print(f"[trust] address heal rejected fp={sender} expected={expected_ip} "
              f"remote={remote} reason={why}", file=sys.stderr, flush=True)
        return False, why
    old = _heal_peer_ip(store, sender, remote)
    print(f"[trust] address self-healed fp={sender} old={old or '?'} "
          f"new={remote} port={device_port}", file=sys.stderr, flush=True)
    return True, ""


def _trusted_sender(store, sender, remote) -> bool:
    """Pairing alone is not identity: the fingerprint is public on the wire.

    Sensitive routes require the request to also come from the address we
    learned for that paired device. This is the strict, no-network fast path;
    request entry points use `_trusted_sender_async`, which adds the address
    drift self-heal on top of exactly this rule.
    """
    if not isinstance(sender, str) or not sender or not store.is_paired(sender):
        return False
    expected = _device_ip(store, sender)
    return bool(expected) and bool(remote) and expected == remote


async def _trusted_sender_async(store, sender, remote, *, ident: dict,
                                device_port: int = DEVICE_PORT
                                ) -> tuple[bool, str]:
    """请求入口的身份校验：已配对 + 来源地址一致，地址漂移时自证后自愈。

    热路径（地址一致）零网络开销：/bubble 每来一条消息都会走这里，不能每次
    ping。只有「已配对但来源地址与记录不一致」这一种情况才向来源主机发
    /ping_v2，对端自报同一个 fingerprint 才把 persistence_devices.ip 写回新
    来源并放行。未配对、无来源地址、无记录地址、自证失败、超限流一律拒绝。

    返回 (是否可信, 可诊断 detail)；detail 可直接放进 403 响应体。
    """
    if _trusted_sender(store, sender, remote):
        return True, ""
    if not isinstance(sender, str) or not sender:
        return False, "sender fingerprint missing"
    if not store.is_paired(sender):
        return False, f"sender {sender} is not paired"
    expected = _device_ip(store, sender)
    if not remote:
        return False, f"paired sender {sender} has no source address"
    if not expected:
        return False, (f"paired sender {sender} has no learned address; "
                       f"cannot verify source {remote}")
    # 唯一放行分支：已配对 + 地址漂移 + 对端 ping_v2 自证同一个 fingerprint。
    healed, why = await _heal_source_address(
        store, sender, remote, expected, ident, device_port)
    if not healed:
        return False, (f"source mismatch: expected={expected} remote={remote}; "
                       f"address drift not verified: {why}")
    return True, f"address self-healed {expected} -> {remote}"


def _offer_first_contact_pair(store, sender, remote, publish, pair_gate,
                              ident, device_port=DEVICE_PORT) -> None:
    """Ask the operator to pair a discovered device that just messaged us.

    The official Android app accepts a first bubble from an unpaired peer,
    while our inbound gate rejects it. Rather than weakening the gate, surface
    a one-tap request for a device we already discovered at this exact address.
    A forged `from` cannot trigger a prompt: the fingerprint must answer
    ping_v2 at the source address before the operator is asked.
    """
    if not isinstance(sender, str) or not sender or store.is_paired(sender):
        return
    known_ip = _device_ip(store, sender)
    if not known_ip or not remote or known_ip != remote:
        return
    if pair_gate.is_pending(sender):
        return
    row = store.con.execute(
        "SELECT port FROM persistence_devices WHERE fingerprint=?",
        (sender,)).fetchone()
    port = int(row[0]) if row and row[0] else DEVICE_PORT

    async def verify_then_ask() -> None:
        from .channel import ping_v2
        try:
            modal = await ping_v2(remote, ident, port=port,
                                  device_port=device_port, timeout=3.0)
        except Exception:
            return
        if modal.get("fingerprint") != sender:
            return
        approved = await pair_gate.ask(sender, {"ip": remote,
                                                "reason": "first-message"})
        if approved:
            store.add_pair(sender, store.own_pair_key())
            _record_peer_ip(store, sender, remote)
            publish("pairChanged", {"fingerprint": sender,
                                    "action": "first-message"})

    with contextlib.suppress(RuntimeError):
        asyncio.get_running_loop().create_task(verify_then_ask())


def _unique_destination(path: str) -> str:
    """Pick a free sibling name instead of refusing a collision.

    Official peers abort the whole transfer with ``upload-failed: HTTP 409
    destination exists`` and the user only sees "send failed"; sending the same
    photo twice is normal, so land it as ``photo (1).jpg`` (the same convention
    the web upload already uses).
    """
    root, name = os.path.split(path)
    stem, ext = os.path.splitext(name)
    for i in range(1, 1000):
        candidate = os.path.join(root, f"{stem} ({i}){ext}")
        if not os.path.exists(candidate):
            return candidate
    return os.path.join(root, f"{stem} ({uuid.uuid4().hex}){ext}")


def _safe_destination(store, name: str) -> tuple[str, str] | None:
    clean = os.path.basename(name.replace("\\", "/"))
    if not clean or clean in (".", ".."):
        return None
    root = os.path.realpath(_save_dir(store))
    dest = os.path.realpath(os.path.join(root, clean))
    try:
        if os.path.commonpath((root, dest)) != root:
            return None
    except ValueError:
        return None
    return root, dest


def make_app(store, ident: dict, publish: Callable[[str, dict], None],
             clipboard_setter=None, device_port: int = DEVICE_PORT,
             signal_hub=None, media_manager=None, media_runtime=None,
             pair_gate=None) -> web.Application:
    if pair_gate is None:
        from .pairgate import GATE as pair_gate
    async def ping_v2_post(request: web.Request) -> web.Response:
        # Manual-add handshake [RT 2026-10-21]: the official client ignores
        # the request body except `from` (echoed back) and answers with its
        # own deviceModal double-encoded; an empty deviceModal -> 400.
        try:
            payload = await request.json()
        except Exception:
            payload = None
        modal = payload.get("deviceModal") if isinstance(payload, dict) else None
        if not isinstance(modal, dict) or not modal:
            return web.Response(status=400, text="Bad Request")
        peer_from = modal.get("from") if isinstance(modal.get("from"), str) else ""
        own = model.device_modal(ident, device_port, from_=peer_from)
        return web.Response(text=json.dumps(json.dumps(own, separators=(",", ":")),
                                            separators=(",", ":")),
                            content_type="text/plain", charset="utf-8")

    async def bubble_post(request: web.Request) -> web.Response:
        try:
            bubble = await request.json()
        except Exception:
            bubble = None
        if not isinstance(bubble, dict) or not isinstance(bubble.get("id"), str) \
                or not isinstance(bubble.get("from"), str):
            return web.Response(status=400, text="receive bubble failed")
        sender = bubble["from"]
        # `from` is attacker-controlled in the JSON body. Pairing plus a
        # matching source address is the only identity this transport has;
        # a paired peer whose address merely drifted is accepted only after it
        # proves its fingerprint over /ping_v2 (see `_trusted_sender_async`).
        trusted, trust_detail = await _trusted_sender_async(
            store, sender, request.remote, ident=ident, device_port=device_port)
        if not trusted:
            # A discovered, unpaired peer (typically the official Flix app)
            # gets one operator-confirmable pairing prompt instead of a
            # silent drop. The bubble itself is still rejected: trust is
            # changed only by the approval, never by the message.
            _offer_first_contact_pair(store, sender, request.remote,
                                      publish, pair_gate, ident, device_port)
            return web.Response(status=403, text=trust_detail)
        btype = bubble.get("type")
        content = bubble.get("content")
        ts = _to_int(bubble.get("time"), int(time.time() * 1000))
        gid = bubble.get("groupId") if isinstance(bubble.get("groupId"), str) else ""
        if btype == model.BUBBLE_TEXT and isinstance(content, str):
            store.add_text_bubble(bubble["id"], bubble["from"],
                                  str(bubble.get("to") or ""), content, ts, gid)
            publish("bubbleChanged", {"bubbleId": bubble["id"], "type": "text",
                                      "groupId": gid})
        elif btype in model.TRANSFER_BUBBLE_TYPES and isinstance(content, dict):
            # type 1 is the official Android client's picture bubble; it carries
            # the same FileTransfer content map as type 3. Persist both as the
            # file type so the desktop UI (which keys off file_contents) renders
            # them identically, and so the sender gets its confirmReceive.
            meta = content.get("meta") if isinstance(content.get("meta"), dict) else {}
            name = str(meta.get("name") or "")
            if not name:
                return web.Response(status=400, text="receive bubble failed")
            rid = str(meta.get("resourceId") or bubble["id"])
            store.con.execute(
                "INSERT OR REPLACE INTO file_contents (id, group_id, resource_id,"
                " name, mime_type, name_with_suffix, size, path, state, progress,"
                " width, height, waiting_for_accept)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (bubble["id"], gid, rid, name, str(meta.get("mimeType") or ""),
                 str(meta.get("nameWithSuffix") or name),
                 _to_int(meta.get("size")), None, _to_int(content.get("state")),
                 _to_float(content.get("progress")), _to_int(meta.get("width")),
                 _to_int(meta.get("height")),
                 1 if content.get("waitingForAccept") else 0))
            store.con.execute(
                "INSERT OR REPLACE INTO bubble_entities (id, from_device, to_device,"
                " type, time, group_id) VALUES (?,?,?,3,?,?)",
                (bubble["id"], bubble["from"], str(bubble.get("to") or ""), ts, gid))
            store.con.commit()
            publish("bubbleChanged", {"bubbleId": bubble["id"], "type": "file",
                                      "groupId": gid})
            # Only a paired sender may auto-arm the raw /file phase. Unpaired
            # bubbles remain visible for a later user decision but cannot write.
            if store.is_paired(bubble["from"]):
                sender_port = store.con.execute(
                    "SELECT port FROM persistence_devices WHERE fingerprint=?",
                    (bubble["from"],)).fetchone()
                intent = model.confirm_receive_intent(ident.get("fingerprint", ""),
                                                      bubble["id"])

                async def _confirm(ip: str, port: int) -> None:
                    from .channel import post_intent
                    try:
                        await post_intent(ip, intent, port=port or DEVICE_PORT)
                    except Exception:
                        pass

                ip = request.remote if isinstance(request.remote, str) else ""
                if ip:
                    import asyncio as _aio
                    _aio.create_task(_confirm(ip, int(sender_port[0])
                                              if sender_port and sender_port[0]
                                              else DEVICE_PORT))
        else:
            # Never answer 200 for a bubble we did not understand: the official
            # client treats 200 as delivered and then waits for an ack that will
            # never come ("waiting for peer confirmation"), losing the message.
            return web.Response(status=400, text="receive bubble failed")
        return web.Response(text="received bubble")

    async def intent_post(request: web.Request) -> web.Response:
        try:
            intent = await request.json()
        except Exception:
            intent = None
        if not isinstance(intent, dict):
            return web.Response(status=500, text="receive intent failed")
        action = intent.get("action")
        if action == model.ACTION_CLIPBOARD:
            extra = intent.get("extra")
            clipboard_sender = intent.get("deviceId") or (
                extra.get("from") if isinstance(extra, dict) else None)
            trusted, trust_detail = await _trusted_sender_async(
                store, clipboard_sender, request.remote,
                ident=ident, device_port=device_port)
            if not trusted:
                return web.Response(status=403, text=trust_detail)
            text = extra.get("text") if isinstance(extra, dict) else None
            if isinstance(text, str):
                content = None
                try:
                    payload = json.loads(text)
                    if isinstance(payload, dict):
                        content = payload.get("text")
                except ValueError:
                    content = None
                if isinstance(content, str) and clipboard_setter is not None:
                    await clipboard_setter(content)
                    return web.Response(text="{0: success}")
            return web.Response(status=500, text="receive intent failed")
        if action in (model.ACTION_ASK_PAIR, model.ACTION_CONFIRM_PAIR):
            return await _pair_intent(intent, request)
        if action == model.ACTION_CONFIRM_RECEIVE:
            # Receiver -> sender "accepted, upload now" ack. The bubble is
            # already armed in file_contents; nothing else to do here.
            return web.Response(text="{0: success}")
        if action == model.ACTION_GROUP_SYNC:
            return await _group_sync_intent(intent, store, request.remote,
                                            ident=ident,
                                            device_port=device_port)
        if action == model.ACTION_AGENT:
            return await _agent_intent(intent, store, request.remote,
                                       ident=ident, device_port=device_port)
        if action == model.ACTION_SHELL:
            return await _shell_intent(intent, store, request.remote,
                                       ident=ident, device_port=device_port)
        return web.Response(status=500, text="receive intent failed")

    async def _agent_intent(intent: dict, store, remote=None, *,
                            ident: dict, device_port: int = DEVICE_PORT) -> web.Response:
        """Agent-to-agent envelope (v2K).

        The transport only ever stores text: whatever the two AIs say to each
        other, nothing here executes it. The trust gate is the same pairing
        check the file routes use — an unpaired sender is dropped silently and
        a paired sender at a drifted address must prove its fingerprint first.
        """
        extra = intent.get("extra") if isinstance(intent.get("extra"), dict) else {}
        sender = intent.get("deviceId") or extra.get("from")
        mid = extra.get("id")
        body = extra.get("body")
        reply_to = extra.get("replyTo")
        created = extra.get("created")
        if not (isinstance(mid, str) and mid and isinstance(body, str) and body):
            return web.Response(status=400, text="receive intent failed")
        trusted, trust_detail = await _trusted_sender_async(
            store, sender, remote, ident=ident, device_port=device_port)
        if not trusted:
            return web.Response(status=403, text=trust_detail)
        try:
            created_ms = int(created)
        except (TypeError, ValueError):
            created_ms = int(time.time() * 1000)
        store.add_agent_message(mid, "in", sender, body,
                                reply_to if isinstance(reply_to, str) else "",
                                created=created_ms)
        publish("agentMessage", {"id": mid, "from": sender})
        return web.Response(text="{0: success}")

    async def _shell_intent(intent: dict, store, remote=None, *,
                            ident: dict, device_port: int = DEVICE_PORT) -> web.Response:
        """Remote command execution (rdShell, phase 1 = exec only).

        Trust gate matches the other rd* envelopes: an unpaired sender is
        refused before anything is spawned and nothing is recorded for it; a
        paired sender whose address drifted must prove its fingerprint over
        /ping_v2 first. The command runs in a worker thread so a slow child
        cannot stall the daemon's event loop.
        """
        extra = intent.get("extra") if isinstance(intent.get("extra"), dict) else {}
        sender = intent.get("deviceId") or extra.get("from")
        sid = extra.get("id")
        command = extra.get("command")
        if not (isinstance(sid, str) and sid and isinstance(command, str) and command):
            return web.Response(status=400, text="receive intent failed")
        trusted, trust_detail = await _trusted_sender_async(
            store, sender, remote, ident=ident, device_port=device_port)
        if not trusted:
            return web.Response(status=403, text=trust_detail)
        try:
            timeout = float(extra.get("timeout") or DEFAULT_TIMEOUT_S)
        except (TypeError, ValueError):
            timeout = DEFAULT_TIMEOUT_S
        loop = asyncio.get_running_loop()
        try:
            result = await loop.run_in_executor(_SHELL_POOL, run_command,
                                                command, timeout)
        except Exception as exc:  # noqa: BLE001 - the peer needs the reason
            # A bare aiohttp 500 is indistinguishable from a crashed daemon and
            # gives the caller nothing to act on; answer in the same JSON shape
            # as a success so the CLI can show the actual failure.
            _log_shell_failure(sid, sender, command, exc)
            return web.json_response(
                {"ok": False, "id": sid, "error": "shell-failed",
                 "detail": f"{type(exc).__name__}: {exc}"}, status=500)
        # The audit row is a side record: a locked/broken store must not turn a
        # command that already ran into a failed request.
        with contextlib.suppress(Exception):
            store.add_shell_audit(sid, sender, command, result)
        return web.json_response({"ok": True, "id": sid, **result})

    active_ptys = {"count": 0}

    async def shell_pty(request: web.Request) -> web.StreamResponse:
        """Interactive PTY over a WebSocket upgrade (rdShell phase 2).

        Same trust gate as exec, plus a source-IP check (the file routes use the
        same one): pairing alone would let any host that knows a fingerprint
        drive a shell.
        """
        sender = request.query.get("from", "")
        if not sender or not store.is_paired(sender):
            return web.json_response({"error": "not-paired"}, status=403)
        # 与 exec 同一套：地址漂移的已配对设备先 ping_v2 自证，其余拒绝。
        trusted, trust_detail = await _trusted_sender_async(
            store, sender, request.remote, ident=ident, device_port=device_port)
        if not trusted:
            return web.json_response(
                {"error": "source-mismatch", "detail": trust_detail},
                status=403)
        if not ptyshell.available():
            return web.json_response(
                {"error": "pty-unavailable",
                 "detail": "install pywinpty on the target"}, status=503)
        if active_ptys["count"] >= ptyshell.MAX_SESSIONS:
            return web.json_response({"error": "busy"}, status=409)
        try:
            cols = int(request.query.get("cols", 80))
            rows = int(request.query.get("rows", 24))
        except (TypeError, ValueError):
            cols, rows = 80, 24
        sid = request.query.get("sid") or uuid.uuid4().hex
        shell = request.query.get("shell", "")

        ws = web.WebSocketResponse(heartbeat=30, max_msg_size=4 * 1024 * 1024)
        await ws.prepare(request)
        try:
            session = ptyshell.PtySession(shell, cols, rows)
        except ptyshell.PtyUnavailable as exc:
            with contextlib.suppress(Exception):
                await ws.send_json({"t": "error", "error": "pty-unavailable",
                                    "detail": str(exc)})
                await ws.close()
            return ws
        except Exception as exc:  # noqa: BLE001 - ConPTY can fail to spawn
            _log_shell_failure(sid, sender, f"pty:{shell or 'default'}", exc)
            with contextlib.suppress(Exception):
                await ws.send_json({"t": "error", "error": "pty-failed",
                                    "detail": f"{type(exc).__name__}: {exc}"})
                await ws.close()
            return ws

        active_ptys["count"] += 1
        started = time.monotonic()
        last = {"t": time.monotonic()}
        exit_code: list[int | None] = [None]
        loop = asyncio.get_running_loop()

        async def pump() -> None:
            while not ws.closed:
                data = await loop.run_in_executor(
                    None, session.read, ptyshell.READ_CHUNK)
                if data:
                    last["t"] = time.monotonic()
                    with contextlib.suppress(Exception):
                        await ws.send_json(
                            {"t": "data", "b": base64.b64encode(data).decode()})
                    continue
                if not session.isalive():
                    exit_code[0] = session.exit_code
                    with contextlib.suppress(Exception):
                        await ws.send_json({"t": "exit", "code": exit_code[0]})
                    return
                await asyncio.sleep(0.05)

        async def watch_idle() -> None:
            while not ws.closed:
                await asyncio.sleep(15)
                if time.monotonic() - last["t"] > ptyshell.MAX_IDLE_S:
                    with contextlib.suppress(Exception):
                        await ws.send_json({"t": "exit", "code": None,
                                            "reason": "idle-timeout"})
                        await ws.close()
                    return

        async def watch_detach() -> None:
            """Free the ConPTY when the client stops reading.

            `pump()` is parked in a blocking read until the child writes or the
            session is closed. A client that vanishes therefore pins a worker
            thread *and* the single session slot; closing the session as soon as
            the socket is gone is what unblocks it.
            """
            while not ws.closed:
                await asyncio.sleep(0.5)
            with contextlib.suppress(Exception):
                session.close()

        tasks = [asyncio.create_task(pump()),
                 asyncio.create_task(watch_idle()),
                 asyncio.create_task(watch_detach())]
        try:
            async for msg in ws:
                if msg.type in (web.WSMsgType.ERROR, web.WSMsgType.CLOSE):
                    break
                if msg.type != web.WSMsgType.TEXT:
                    continue
                try:
                    frame = json.loads(msg.data)
                except ValueError:
                    continue
                kind = frame.get("t")
                last["t"] = time.monotonic()
                if kind == "data":
                    session.write(base64.b64decode(frame.get("b") or ""))
                elif kind == "resize":
                    session.resize(frame.get("cols", cols), frame.get("rows", rows))
                elif kind == "close":
                    break
        finally:
            # Release the slot FIRST, then guard every teardown step: closing a
            # ConPTY whose child already died (pywinpty) and the audit write both
            # raised here, which skipped the decrement and left the peer answering
            # 409 "busy" until its daemon was restarted by hand.
            active_ptys["count"] -= 1
            for task in tasks:
                task.cancel()
            with contextlib.suppress(Exception):
                session.close()
            with contextlib.suppress(Exception):
                store.add_shell_audit(
                    sid, sender, f"pty:{shell or 'default'}",
                    {"exit": exit_code[0],
                     "durationMs": int((time.monotonic() - started) * 1000),
                     "truncated": False, "timeout": False})
            with contextlib.suppress(Exception):
                await ws.close()
        return ws

    async def _resolve_peer(fp: str, remote: str | None) -> tuple[str, int] | None:
        """Find the peer's *current* address/port by proving its fingerprint.

        Cached rows go stale: a phone's DHCP address changes, and the same
        phone moves its RelayDesk channel between 8891 and 18991 depending on
        whether the official app owns 8891. Resolve at the moment of action
        instead of trusting the last scan/presence snapshot.
        """
        row = store.con.execute(
            "SELECT ip, port FROM persistence_devices WHERE fingerprint=?",
            (fp,)).fetchone()
        stored_ip = (row[0] if row and row[0] else "") or ""
        stored_port = int(row[1]) if row and row[1] else DEVICE_PORT
        seen: set[tuple[str, int]] = set()
        candidates: list[tuple[str, int]] = []
        for ip in (remote, stored_ip):
            if not ip:
                continue
            for port in (stored_port, DEVICE_PORT, 18991, device_port):
                if (ip, port) in seen:
                    continue
                seen.add((ip, port))
                candidates.append((ip, port))
        from .channel import ping_v2
        for ip, port in candidates:
            try:
                modal = await ping_v2(ip, ident, port=port,
                                      device_port=device_port, timeout=2.0)
            except Exception:
                continue
            if modal.get("fingerprint") == fp:
                return ip, int(modal.get("port") or port)
        if stored_ip:
            return stored_ip, stored_port
        if remote:
            return remote, stored_port
        return None

    async def _auto_pair_verified(device_id: str, remote: str,
                                  ports) -> None:
        """Pair a discovered peer after /ping_v2 shows it answering at `remote`.

        !! 这不是身份证明。指纹是**对方自己说的**：任何主机都能在 /ping_v2 里
        自报任意指纹。所以这里能证明的只是「那个地址上确实有机器应答，并且它
        自称是 device_id」。真正的信任前提是「来源在私有网段」这个网络条件
        （见 `_is_private_remote`），不是密码学身份。

        因此 autoPairLan 打开时，**同一网段里任何主机都能与我们配对**。这是明确
        的取舍，开关可以关掉（关掉就走需要 4 位配对码的人工流程，那才是真验证）。
        不要把这里的检查描述成「已验证身份」。

        Runs as a task: the ask has already returned 301, and the peer learns
        the decision from the confirmPairDevice we send here - the same
        asynchronous shape the official flow uses.
        """
        if store.is_paired(device_id):
            return
        if not await _peer_answered_at(device_id, remote, ports,
                                       ident, device_port):
            print(f"[pair] auto-connect {device_id[:8]} not verifiable at "
                  f"{remote}", file=sys.stderr, flush=True)
            return
        store.add_pair(device_id, store.own_pair_key())
        _record_peer_ip(store, device_id, remote)
        publish("pairChanged", {"fingerprint": device_id, "action": "auto"})
        endpoint = await _resolve_peer(device_id, remote)
        if endpoint:
            ip, port = endpoint
            from .channel import post_intent
            intent = model.pair_intent(
                ident["fingerprint"], ident["fingerprint"],
                store.own_pair_key(), action=model.ACTION_CONFIRM_PAIR,
                accept=True)
            with contextlib.suppress(Exception):
                await post_intent(ip, intent, port=port)
        print(f"[pair] auto-connected {device_id[:8]} at {remote}",
              file=sys.stderr, flush=True)

    async def _settle_pair_later(device_id: str, remote: str | None) -> None:
        """Deliver a late operator approval after the ask already returned.

        The official flow is asynchronous: the accepting side replies
        confirmPairDevice. Holding the phone's HTTP request past its 8 s
        timeout only produced "pair failed" while the operator was deciding.
        """
        try:
            approved = await pair_gate.wait(device_id, pair_gate.timeout)
            if not approved:
                return
            store.add_pair(device_id, store.own_pair_key())
            if remote:
                _record_peer_ip(store, device_id, remote)
            publish("pairChanged", {"fingerprint": device_id,
                                    "action": "confirm"})
            endpoint = await _resolve_peer(device_id, remote)
            if endpoint:
                ip, port = endpoint
                from .channel import post_intent
                intent = model.pair_intent(
                    ident["fingerprint"], ident["fingerprint"],
                    store.own_pair_key(), action=model.ACTION_CONFIRM_PAIR,
                    accept=True)
                with contextlib.suppress(Exception):
                    await post_intent(ip, intent, port=port)
        finally:
            pair_gate.close(device_id)

    async def _pair_intent(intent: dict, request: web.Request) -> web.Response:
        # Pairing rides /intent [RT 2026-10-21]: askPairDevice/confirmPairDevice
        # with extra {verifyDevice, verifyCode, accept?}.
        # askPairDevice (A asks B): verifyDevice must equal OUR fp, else
        #   `{302: device not match return  verifyDevice = X did = Y}`; on
        #   success B writes pair_devices[A=deviceId]. verifyCode carries OUR
        #   4-digit key (the code shown in our QR), so it is checkable.
        # confirmPairDevice (B replies to A): official sends deviceId=B_fp,
        #   verifyDevice=B_fp, accept="true" (string!) [RT wire_capture] and
        #   its own key in verifyCode, which we cannot verify. Instead require
        #   the source address to match the address we already learned for B.
        # Replies are Dart map toString: `{0: success}` / `{301: ...}` / `{302: ...}`.
        device_id = intent.get("deviceId")
        extra = intent.get("extra") if isinstance(intent.get("extra"), dict) else {}
        verify_device = extra.get("verifyDevice")
        verify_code = extra.get("verifyCode")
        accept = extra.get("accept", True)
        if isinstance(accept, str):
            accept = accept.lower() == "true"
        # Our own extension (model.pair_intent(auto=True)); official clients
        # never send it, so their ask keeps the operator prompt.
        auto_ask = extra.get("auto") is True
        remote = request.remote
        if intent.get("action") == model.ACTION_ASK_PAIR:
            if not isinstance(verify_device, str) or not verify_device:
                return web.Response(text="{301: pair Device Null}")
            if verify_device != ident.get("fingerprint"):
                return web.Response(
                    text=f"{{302: device not match return  verifyDevice = "
                         f"{verify_device} did = {ident.get('fingerprint')}}}")
            own_key = store.own_pair_key()
            supplied = verify_code if isinstance(verify_code, str) else ""
            if accept is False:
                publish("pairRejected", {"fingerprint": str(device_id or ""),
                                         "reason": "declined"})
                return web.Response(text="{0: success}")
            if not own_key or not hmac.compare_digest(supplied, own_key):
                device_id = str(device_id or "")
                # Auto-connect: our own peers mark the ask with extra.auto.
                # Official clients never send it, so their one-tap flow keeps
                # the operator prompt below. With the trust switch on, a peer
                # we already discovered at exactly this address is paired
                # once /ping_v2 proves the fingerprint answers there; the
                # proof runs in the background so the ask never waits on it.
                if (auto_ask and device_id and remote
                        and store.auto_connect_enabled(device_id)):
                    known_ip = _device_ip(store, device_id)
                    if known_ip and known_ip == remote:
                        row = store.con.execute(
                            "SELECT COALESCE(port, 0) FROM persistence_devices"
                            " WHERE fingerprint=?", (device_id,)).fetchone()
                        asyncio.get_running_loop().create_task(
                            _auto_pair_verified(
                                device_id, remote,
                                (row[0] if row else 0, device_port)))
                        return web.Response(text="{301: pair Device Null}")
                # 局域网自动配对：官方 Felix 客户端不带 extra.auto，光靠上面
                # 那条永远走到人工批准。这里放宽到「来源是私有网段」即可，
                # 但三重条件缺一不可：
                #   1) autoPairLan 开关开着（默认开，可关）；
                #   2) 来源地址是 RFC1918/链路本地（不是公网、不是未知）；
                #   3) 仍要 _auto_pair_verified 用 ping_v2 反证指纹确实在那个
                #      地址上——announce 未签名，只凭「它说自己是谁」不够。
                elif (device_id and remote
                        and store.auto_pair_lan_enabled()
                        and store.auto_connect_enabled(device_id)
                        and _is_private_remote(remote)):
                    row = store.con.execute(
                        "SELECT COALESCE(port, 0) FROM persistence_devices"
                        " WHERE fingerprint=?", (device_id,)).fetchone()
                    asyncio.get_running_loop().create_task(
                        _auto_pair_verified(
                            device_id, remote,
                            (row[0] if row else 0, device_port)))
                    print(f"[pair] lan auto-pair queued for {device_id[:8]} "
                          f"at {remote}", file=sys.stderr, flush=True)
                    return web.Response(text="{301: pair Device Null}")
                # A one-tap phone flow cannot know OUR key (it only knows its
                # own). Ask the operator, but do not outlive the caller's HTTP
                # timeout: wait briefly for a quick answer, otherwise reply
                # now and deliver the approval as confirmPairDevice later.
                if not device_id or not pair_gate.open(
                        device_id, {"ip": remote or "", "port": device_port,
                                    "reason": "code-mismatch",
                                    "code": supplied}):
                    return web.Response(text="{301: pair Device Null}")
                approved = await pair_gate.wait(device_id, pair_gate.fast_timeout)
                if approved is True:
                    pair_gate.close(device_id)
                    store.add_pair(device_id, own_key)
                    _record_peer_ip(store, device_id, remote)
                    publish("pairChanged", {"fingerprint": device_id,
                                            "action": intent.get("action")})
                    return web.Response(text="{0: success}")
                if approved is False:
                    pair_gate.close(device_id)
                    publish("pairRejected", {"fingerprint": device_id,
                                             "reason": "not-approved"})
                    return web.Response(text="{301: pair Device Null}")
                asyncio.get_running_loop().create_task(
                    _settle_pair_later(device_id, remote))
                return web.Response(text="{301: pair Device Null}")
            if isinstance(device_id, str) and device_id:
                store.add_pair(device_id, own_key)
                _record_peer_ip(store, device_id, remote)
                publish("pairChanged", {"fingerprint": device_id,
                                        "action": intent.get("action")})
            return web.Response(text="{0: success}")
        # confirmPairDevice: the peer confirms the pair (clipboard-share UI
        # "允许" sends this with its own fp in both deviceId and verifyDevice).
        who = verify_device if isinstance(verify_device, str) and verify_device \
            else device_id
        if not isinstance(who, str) or not who:
            return web.Response(text="{301: pair Device Null}")
        known_ip = _device_ip(store, who)
        if not known_ip or not remote or known_ip != remote:
            publish("pairRejected", {"fingerprint": who,
                                     "reason": "unknown-source"})
            return web.Response(text="{302: pair requires a known source}")
        if accept is not False:
            store.add_pair(who, store.own_pair_key())
            publish("pairChanged", {"fingerprint": who, "action": "confirm"})
        return web.Response(text="{0: success}")

    async def _group_sync_intent(intent: dict, store, remote=None, *,
                                 ident: dict,
                                 device_port: int = DEVICE_PORT) -> web.Response:
        """Group metadata snapshot (v2C). Trust gate: the sender must be paired
        or already a member; anything else is dropped without touching state.
        A paired sender at a drifted address heals like every other entry."""
        extra = intent.get("extra") if isinstance(intent.get("extra"), dict) else {}
        gid = extra.get("groupId")
        name = extra.get("name")
        members = extra.get("members")
        sender = intent.get("deviceId") or extra.get("from")
        try:
            rev = int(extra.get("rev", 0))
            ok = (isinstance(gid, str) and bool(uuid.UUID(gid))
                  and isinstance(name, str) and bool(name.strip())
                  and isinstance(members, list) and bool(members)
                  and all(isinstance(m, str) and m for m in members)
                  and rev > 0)
        except (TypeError, ValueError, AttributeError):
            ok = False
        if not ok:
            return web.Response(status=400, text="receive intent failed")
        trusted, trust_detail = await _trusted_sender_async(
            store, sender, remote, ident=ident, device_port=device_port)
        if not trusted:
            # 群同步的拒绝响应对端只按 400 + 这个字符串处理（既有握手契约），
            # 诊断信息落日志即可，不改变线上 body 形状。
            print(f"[trust] group sync rejected: {trust_detail}",
                  file=sys.stderr, flush=True)
            return web.Response(status=400, text="receive intent failed")
        if store.merge_group_sync(gid, name.strip(), list(dict.fromkeys(members)), rev):
            publish("groupsChanged", {"groupId": gid})
        return web.Response(text="{0: success}")

    async def file_post(request: web.Request) -> web.Response:
        rid = request.query.get("share_id", "")
        supplied_name = request.query.get("file_name", "") or ""
        row = store.con.execute(
            "SELECT f.name, f.size, f.path, b.from_device, f.waiting_for_accept "
            "FROM file_contents f JOIN bubble_entities b ON b.id=f.id "
            "WHERE f.resource_id=?",
            (rid,)).fetchone()
        if not row:
            return web.Response(status=404, text="Route not found")
        expected_name, declared, existing_path, sender, waiting = row
        # 与 /bubble、/intent 用同一个入口校验：rid 记录存在（上面 404 已保证）
        # + sender 已配对 + 来源地址一致或经 ping_v2 自证后自愈。
        trusted, trust_detail = await _trusted_sender_async(
            store, str(sender), request.remote,
            ident=ident, device_port=device_port)
        if not trusted:
            return web.Response(status=403, text=trust_detail)
        if existing_path or not waiting:
            return web.Response(status=409, text="transfer already committed")
        safe = _safe_destination(store, expected_name)
        if safe is None or os.path.basename(supplied_name.replace("\\", "/")) != os.path.basename(expected_name):
            return web.Response(status=400, text="bad file name")
        root, dest = safe
        if os.path.exists(dest):
            # 409 here makes the official peer abort with "send failed" and the
            # user sees nothing; land it beside the existing file instead.
            dest = _unique_destination(dest)
        declared = _to_int(declared, -1)
        maximum = _max_file_bytes(store)
        if declared < 0 or declared > maximum:
            return web.Response(status=413, text="file too large")
        temp_dir = os.path.join(root, ".flix-incoming")
        os.makedirs(temp_dir, exist_ok=True)
        dest_tmp = os.path.join(temp_dir, f"{uuid.uuid4().hex}.part")
        got = 0
        try:
            with open(dest_tmp, "xb") as f:
                async for chunk in request.content.iter_chunked(256 * 1024):
                    got += len(chunk)
                    if got > declared or got > maximum:
                        raise ValueError("payload exceeds declared size")
                    f.write(chunk)
                f.flush()
                os.fsync(f.fileno())
            if got != declared:
                raise ValueError(f"size mismatch: {got} != {declared}")
            if os.path.exists(dest):
                raise FileExistsError(dest)
            os.replace(dest_tmp, dest)
        except (ConnectionResetError, asyncio.CancelledError):
            with contextlib.suppress(OSError):
                os.unlink(dest_tmp)
            return web.Response(status=400, text="transfer aborted")
        except (OSError, ValueError) as error:
            with contextlib.suppress(OSError):
                os.unlink(dest_tmp)
            return web.Response(status=400, text=str(error))
        store.con.execute(
            "UPDATE file_contents SET path=?, progress=1.0, waiting_for_accept=0 WHERE resource_id=?",
            (dest, rid))
        store.con.commit()
        publish("fileReceived", {"resourceId": rid, "name": expected_name,
                                 "size": declared, "received": got, "path": dest})
        return web.Response(text="ok")

    async def group_command_post(request: web.Request) -> web.Response:
        # LAN group sync channel [RT 2026-10-21]: "join group" UI sends
        # {"action":"resolve","code":"<4-digit group number>"} to EVERY online
        # device; the group owner answers with the group info, others 404
        # {"error":"找不到群组"} (verbatim official error shape).
        try:
            payload = await request.json()
        except Exception:
            payload = None
        action = payload.get("action") if isinstance(payload, dict) else None
        if action == "resolve":
            code = payload.get("code")
            g = store.group_by_code(str(code)) if code is not None else None
            if not g:
                return web.Response(status=404,
                                    text='{"error":"找不到群组"}',
                                    content_type="application/json")
            return web.Response(text=json.dumps({
                "action": "resolve",
                "code": str(code),
                "data": {
                    "groupId": g["id"],
                    "groupName": g["name"],
                    "members": g["members"],
                },
            }), content_type="application/json")
        return web.Response(status=404, text='{"error":"找不到群组"}',
                            content_type="application/json")

    async def media_session_post(request: web.Request) -> web.Response:
        if media_manager is None:
            return web.json_response({"ok": False, "error": "media-disabled"}, status=503)
        try:
            body = await request.json()
            action = body.get("action")
            peer = str(body.get("from") or "")
            if action == "request":
                session = media_manager.request(peer, body.get("capabilities") or ["view"],
                                                incoming=True,
                                                call_id=str(body.get("callId") or "") or None,
                                                source_ip=request.remote,
                                                peer_public_key=str(body.get("publicKey") or ""))
                return web.json_response({"ok": True, "action": "requested", "session": session})
            if action == "decision":
                call_id = str(body.get("callId") or "")
                current = media_manager.require(call_id)
                sender = str(body.get("from") or "")
                expected_sender = current.initiator if current.receiver == ident.get("fingerprint") else current.receiver
                if sender != expected_sender:
                    raise ValueError("decision sender mismatch")
                expected_ip = media_manager.peer_address(sender)
                if expected_ip and request.remote and expected_ip != request.remote:
                    raise SessionError("source-mismatch",
                                       "decision source IP does not match paired device")
                if current.receiver == ident.get("fingerprint"):
                    raise ValueError("receiver decisions must come from local API")
                if body.get("approve") is True:
                    decision = media_manager.accept_decision(
                        call_id, body.get("capabilities") or ["view"],
                        str(body.get("publicKey") or ""),
                        float(body.get("expiresAt") or 0) / 1000)
                    return web.json_response({"ok": True, "action": "approved", "session": decision})
                denied = media_manager.accept_denial(call_id, str(body.get("reason") or "denied"))
                return web.json_response({"ok": True, "action": "denied", "session": denied})
            return web.json_response({"ok": False, "error": "unknown-action"}, status=400)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            return web.json_response({"ok": False, "error": "bad-json", "detail": str(exc)}, status=400)
        except SessionError as exc:
            return web.json_response({"ok": False, "error": exc.kind,
                                      "detail": exc.detail}, status=403)

    async def media_signal_post(request: web.Request) -> web.Response:
        if media_manager is None:
            return web.json_response({"ok": False, "error": "media-disabled"}, status=503)
        try:
            body = await request.json()
            session = media_manager.verify_signal(body, source_ip=request.remote)
            signal_type = body.get("type")
            if signal_type == "offer":
                if media_runtime is None:
                    return web.json_response({"ok": False, "error": "media-disabled"}, status=503)
                peer = media_runtime.create(session.call_id)
                answer = await peer.answer(body.get("payload") or {},
                                           share_screen="view" in session.approved)
                envelope = media_manager.next_signal(session.call_id, "answer", answer)
                return web.json_response({"ok": True, "callId": session.call_id,
                                          "signal": envelope})
            if signal_type == "answer":
                if media_runtime is None:
                    return web.json_response({"ok": False, "error": "media-disabled"}, status=503)
                await media_runtime.get(session.call_id).apply_answer(body.get("payload") or {})
            elif signal_type == "hangup":
                media_manager.revoke(session.call_id, "peer hangup")
            media_manager._emit(session, "signal-received")
            return web.json_response({"ok": True, "callId": session.call_id})
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            return web.json_response({"ok": False, "error": "bad-json", "detail": str(exc)}, status=400)
        except SessionError as exc:
            return web.json_response({"ok": False, "error": exc.kind,
                                      "detail": exc.detail}, status=403)

    async def not_found(request: web.Request) -> web.Response:
        return web.Response(status=404, text="Route not found")


    def _wire_log_file() -> Path | None:
        """Where the diagnostic wire capture goes (opt-in only).

        v2.2.1 wrote every request body to ``%APPDATA%/flixcli/wire_capture.log``
        by default, which meant clipboard text, chat messages and rdShell
        commands were persisted in plaintext forever. Now only an explicit
        ``FLIX_WIRE_LOG`` path enables capture.
        """
        raw = os.environ.get("FLIX_WIRE_LOG", "").strip()
        if not raw or raw.lower() in {"off", "0", "none"}:
            return None
        return Path(raw)

    WIRE_LOG_MAX_BYTES = 5 * 1024 * 1024

    @web.middleware
    async def _wire_log(request, handler):
        import time as _t
        if request.path == "/file":
            # /file is a streaming upload; reading here would consume the body
            # before file_post can enforce size and commit it.
            body_repr = "<streaming file body redacted>"
        else:
            try:
                body = await request.read()
            except Exception:
                body = b"?"
            # Never persist message/clipboard/command content: a digest is
            # enough to correlate a capture with a repro.
            import hashlib as _hashlib
            digest = _hashlib.sha256(body).hexdigest()[:16]
            body_repr = f"<redacted bytes={len(body)} sha256={digest}>"
        raw_qs = request.path_qs
        if "pin=" in raw_qs:
            import re as _re
            raw_qs = _re.sub(r"pin=[^&]*", "pin=***", raw_qs)
        rec = (f"[{_t.strftime('%H:%M:%S')}] {request.method} {raw_qs}\n"
               f"headers={dict(request.headers)}\n"
               f"body={body_repr}\n----\n")
        target = _wire_log_file()
        if target is not None:
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists() and target.stat().st_size > WIRE_LOG_MAX_BYTES:
                    with contextlib.suppress(OSError):
                        target.replace(target.with_suffix(target.suffix + ".1"))
                with open(target, "ab") as f:
                    f.write(rec.encode("utf-8", "replace"))
            except OSError:
                # Diagnostics must never break protocol handling.
                pass
        return await handler(request)

    app = web.Application(middlewares=[_wire_log])

    app.router.add_post("/ping_v2", ping_v2_post)
    if media_manager is not None:
        app.router.add_post("/webrtc/v1/session", media_session_post)
        app.router.add_post("/webrtc/v1/signal", media_signal_post)
    if signal_hub is not None:
        from .webrtc import make_signal_app
        app.add_subapp("/webrtc", make_signal_app(signal_hub))
    app.router.add_post("/group/v1/command", group_command_post)
    app.router.add_post("/bubble", bubble_post)
    app.router.add_post("/intent", intent_post)
    app.router.add_get("/shell/pty", shell_pty)
    app.router.add_post("/file", file_post)
    app.router.add_route("*", "/{tail:.*}", not_found)
    return app


async def serve_channel(store, ident, port: int, clipboard_setter=None,
                        publish: Callable[[str, dict], None] | None = None,
                        signal_hub=None, media_manager=None, media_runtime=None):
    if publish is None:
        publish = lambda t, p: None  # noqa: E731
    app = make_app(store, ident, publish, clipboard_setter, device_port=port,
                   signal_hub=signal_hub, media_manager=media_manager,
                   media_runtime=media_runtime)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    return runner, publish
