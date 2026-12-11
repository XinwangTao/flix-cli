"""Desktop API compatible with the official 127.0.0.1:8898 surface.

Shapes captured live from the official client (protocol.md §5):
- GET /api/self    -> {"id","alias","deviceModel","deviceType","ip","port","online","paired"}
- GET /api/devices -> [device...]
- GET /api/settings-> {"autoReceive","saveDir","theme","enableMdns"}
- GET /api/events  -> SSE, "retry: 2000", events {"type":...,"payload":...}
- POST /api/send-text, /api/send-files, /api/pair, /api/respond-pair,
  /api/accept-transfer, /api/cancel-transfer, /api/webrtc/*
- GET  /api/media/sessions            -> 活动会话 + 最近结束的会话（含指标）
- GET  /api/media/sessions/{callId}   -> 单个会话的契约字段（docs/media-v2.9.md）
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
from typing import Callable

from aiohttp import web

from . import __version__, build_id, local_ip
from .adb import AdbClient, AdbError
from .channel import PeerError, post_intent, post_json
from .media_session import SessionError, SessionManager
from .model import clipboard_intent
from .routing import resolve_live
from . import presence


def _record_sent_file(store, ident: dict, result: dict, path: str) -> None:
    """Mirror a successful send into the local store so the sender sees it."""
    bid = result["id"]
    name = result["name"]
    size = int(result.get("size") or 0)
    store.con.execute(
        "INSERT OR REPLACE INTO bubble_entities (id, from_device, to_device, type,"
        " time, group_id) VALUES (?,?,?,3,?,?)",
        (bid, ident["fingerprint"], result["to"], int(time.time() * 1000), ""))
    store.con.execute(
        "INSERT OR REPLACE INTO file_contents (id, group_id, resource_id, name,"
        " mime_type, name_with_suffix, size, path, state, progress, width, height,"
        " waiting_for_accept) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (bid, "", bid, name, "", name, size, os.path.abspath(path), 2, 1.0, 0, 0, 0))
    store.con.commit()


def make_desktop_app(store, ident: dict, send_text_fn: Callable,
                     api_port: int = 8898,
                     channel_port: int = 8891,
                     webrtc_hub=None,
                     adb_client: AdbClient | None = None,
                     media_manager: SessionManager | None = None,
                     media_runtime=None,
                     scan_fn=None) -> tuple[web.Application, Callable[[dict], None]]:
    events_q: asyncio.Queue = asyncio.Queue(maxsize=256)
    shutdown_ev = asyncio.Event()
    from .pairgate import GATE as pair_gate

    def publish(evt: dict) -> None:
        with contextlib.suppress(asyncio.QueueFull):
            events_q.put_nowait(evt)

    async def on_shutdown(app: web.Application) -> None:
        shutdown_ev.set()

    async def self_get(request: web.Request) -> web.Response:
        return web.json_response({
            "id": ident["fingerprint"], "alias": ident["alias"],
            "deviceModel": ident.get("deviceModel", "Windows"),
            "deviceType": ident.get("deviceType", "desktop"),
            "ip": local_ip(), "port": channel_port,
            "online": True, "paired": False, "pid": os.getpid(),
        })

    async def devices_get(request: web.Request) -> web.Response:
        """Device rows in the **official** shape, with our old keys kept.

        Official 2.4.0+127 `/api/devices` rows are
        ``{"id","alias","deviceModel","deviceType","ip","port","online","paired"}``
        (baseline §2.2 #20). We used to emit only
        ``{"fingerprint","alias","deviceModel","port","version","ip","os","seenAt"}``,
        so anything written against the official contract (our own web page,
        a user's automation) read ``undefined.name``/``undefined.online``.

        v2.9.0 adds the official keys and **keeps** the old ones — this is
        additive: no consumer of the old shape loses a field.
        """
        rows = []
        for row in store.visible_devices():
            fp = str(row.get("fingerprint") or "")
            item = dict(row)
            item["id"] = fp
            item.setdefault("deviceType", "desktop" if row.get("os") in
                            (None, "", "windows", "macos", "linux") else "phone")
            item["online"] = bool(presence.is_online(row))
            item["paired"] = bool(store.is_paired(fp)) if fp else False
            rows.append(item)
        return web.json_response(rows)

    async def settings_get(request: web.Request) -> web.Response:
        p = store.prefs()
        return web.json_response({
            "autoReceive": p.get("autoReceive", True),
            "saveDir": p.get("saveDir", ""),
            "theme": p.get("theme", "system"),
            "enableMdns": p.get("enableMdns", True),
        })

    async def bubbles_get(request: web.Request) -> web.Response:
        return web.json_response(store.bubbles(50))

    async def groups_get(request: web.Request) -> web.Response:
        return web.json_response(store.groups())

    async def group_send_post(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "bad-json"}, status=400)
        if not isinstance(body, dict) or not body.get("group") or not isinstance(body.get("text"), str):
            return web.json_response({"ok": False, "error": "bad-params"}, status=400)
        from .config import load_or_create_identity
        from .groupchat import send_group_text
        result = await send_group_text(store, load_or_create_identity(store),
                                       str(body["group"]), body["text"])
        return web.json_response(result, status=200 if result.get("ok") else 400)

    async def pair_post(request: web.Request) -> web.Response:
        """Pair with a device from the desktop: askPairDevice over /intent.

        Same handshake as `flix pair <ip>`; pairing is what later lets group
        snapshots and file transfers through the peer's trust gate.
        """
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "bad-json"}, status=400)
        to = body.get("to") if isinstance(body, dict) else None
        if not isinstance(to, str) or not to.strip():
            return web.json_response({"ok": False, "error": "bad-params"}, status=400)
        # 配对前也要核实身份：用户点「与这台设备配对」时，缓存里的端口/指纹
        # 可能已经过期，照着旧值去问等于问错人。
        ip, port, peer_fp = await resolve_live(store, ident, to.strip(),
                                               pair_if_needed=False)
        if not ip:
            return web.json_response({"ok": False, "error": "no-device"}, status=404)
        from .channel import PeerError, pair_device
        try:
            code, message = await pair_device(ip, ident["fingerprint"], peer_fp,
                                              store.own_pair_key(),
                                              port=int(port or channel_port))
        except PeerError as error:
            return web.json_response({"ok": False, "error": error.kind,
                                      "detail": error.detail}, status=400)
        ok = code == 0
        if ok:
            store.add_pair(peer_fp, store.own_pair_key())
            publish({"type": "pairChanged", "payload": {"fingerprint": peer_fp}})
            # The peer was untrusted when earlier snapshots went out, so any
            # group it belongs to is stale on its side until someone edits it.
            from .groupchat import update_group
            for group in store.groups():
                if peer_fp in group["members"]:
                    await update_group(store, ident, group["id"])
        else:
            # Official replies are `{301: pair Device Null}` / `{302: ...}` —
            # useless to a GUI user without a translation.
            message = {301: "对方没有确认配对（需要对方在前台点「接受」）",
                       302: "对方指纹不匹配，请重新探测"}.get(code, message)
        return web.json_response({"ok": ok, "paired": ok, "peer": peer_fp,
                                  "replyCode": code, "detail": message},
                                 status=200 if ok else 400)

    async def pair_approve_post(request: web.Request) -> web.Response:
        """Resolve a peer-initiated pair request shown in the GUI.

        The phone's one-tap flow cannot know our pairing key, so the daemon
        holds the /intent request until the local operator decides here.
        """
        try:
            body = await request.json()
        except Exception:
            body = None
        fingerprint = body.get("fingerprint") if isinstance(body, dict) else None
        if not isinstance(fingerprint, str) or not fingerprint:
            return web.json_response({"ok": False, "error": "bad-params"}, status=400)
        accept = body.get("accept", True) if isinstance(body, dict) else True
        if isinstance(accept, str):
            accept = accept.lower() != "false"
        ok = pair_gate.approve(fingerprint, bool(accept))
        return web.json_response({"ok": ok, "fingerprint": fingerprint,
                                  "accept": bool(accept)},
                                 status=200 if ok else 404)

    async def group_create_post(request: web.Request) -> web.Response:
        """Create a group locally, then announce it to every listed member."""
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "bad-json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "bad-params"}, status=400)
        name = body.get("name")
        members = body.get("members") or []
        if not isinstance(name, str) or not name.strip() or not isinstance(members, list):
            return web.json_response({"ok": False, "error": "bad-params"}, status=400)
        from .config import load_or_create_identity
        from .groupchat import new_group, update_group
        created = new_group(store, name.strip(), [str(m) for m in members if str(m)])
        ident_local = load_or_create_identity(store)
        sync = await update_group(store, ident_local, created["id"])
        publish({"type": "groupsChanged", "payload": {"groupId": created["id"]}})
        return web.json_response({"ok": True, "group": created["id"],
                                  "name": name.strip(),
                                  "members": created["members"],
                                  "delivered": sync.get("delivered", 0),
                                  "total": sync.get("total", 0),
                                  "results": sync.get("results", [])})

    async def group_update_post(request: web.Request) -> web.Response:
        """Rename / add / remove members, then push the snapshot to the peers."""
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "bad-json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "bad-params"}, status=400)
        target = body.get("group") or body.get("id")
        add, remove = body.get("add") or [], body.get("remove") or []
        if not isinstance(target, str) or not target.strip():
            return web.json_response({"ok": False, "error": "bad-params"}, status=400)
        if not isinstance(add, list) or not isinstance(remove, list):
            return web.json_response({"ok": False, "error": "bad-params"}, status=400)
        from .config import load_or_create_identity
        from .groupchat import update_group
        name = body.get("name") if isinstance(body.get("name"), str) else None
        result = await update_group(store, load_or_create_identity(store), target,
                                    name=name,
                                    add=tuple(str(x) for x in add if str(x)),
                                    remove=tuple(str(x) for x in remove if str(x)))
        return web.json_response(result, status=200 if result.get("ok") else 400)

    async def group_history_get(request: web.Request) -> web.Response:
        from .groupchat import find_group
        group = find_group(store, request.match_info["group"])
        if group is None:
            return web.json_response({"ok": False, "error": "no-group"}, status=404)
        return web.json_response({"ok": True, "group": group,
                                  "messages": store.group_history(group["id"], 50)})

    async def events_get(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream",
                                           "Cache-Control": "no-cache"})
        await resp.prepare(request)
        await resp.write(b"retry: 2000\n\n")
        try:
            while not shutdown_ev.is_set():
                if request.transport is not None and request.transport.is_closing():
                    break
                try:
                    evt = await asyncio.wait_for(events_q.get(), timeout=5)
                    await resp.write(b"data: " + json.dumps(evt).encode() + b"\n\n")
                except asyncio.TimeoutError:
                    await resp.write(b": keepalive\n\n")
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        return resp

    def _target_of(body) -> str:
        """Device id from an official-shaped body, or from our legacy key.

        Official 2.4.0+127 takes ``{"deviceId":…}`` on /api/send-text and
        /api/send-files (baseline §2.2 #24/#25); v2.8.1 only accepted ``to``,
        so anything written against the official contract got
        ``400 {"error":"bad params"}``. Both names are accepted now — the old
        name keeps working, which is what our GUI and scripts use.
        """
        if not isinstance(body, dict):
            return ""
        for key in ("to", "deviceId"):
            value = body.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    async def send_text_post(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = None
        target = _target_of(body)
        if not target or not isinstance(body.get("text"), str):
            return web.json_response({"error": "bad params"}, status=400)
        result = await send_text_fn(target, body["text"])
        return web.json_response(result)

    async def send_files_post(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = None
        target = _target_of(body)
        if not target or not isinstance(body.get("paths"), list):
            return web.json_response({"ok": False, "error": "bad-params"}, status=400)
        # 桌面 GUI 的发送入口。设备表是缓存，会漂（端口换人、指纹重生成），但
        # 正常情况它是对的：热路径只发一次，只有失败到「缓存显然不对」时才多花
        # 一次探测去修（见 routing.deliver_with_repair）。每条消息都先 ping 一次
        # 会让聊天多付 ~60 ms，那不可接受。
        from .files import send_file
        from .routing import deliver_with_repair

        results = []
        for path in body["paths"]:
            async def deliver(ip_addr, port_num, fp, path=path):
                return await send_file(ip_addr, str(path),
                                       from_fp=ident["fingerprint"],
                                       to_fp=fp, port=port_num)

            result, repaired = await deliver_with_repair(
                store, ident, target, deliver)
            if result.get("ok"):
                # Without a local row the sender's own timeline never shows the
                # file it just sent.
                _record_sent_file(store, ident, result, str(path))
                publish({"type": "bubbleChanged",
                         "payload": {"bubbleId": result["id"], "type": "file"}})
            if repaired:
                result["repaired"] = True
            results.append(result)
        ok = bool(results) and all(item.get("ok") for item in results)
        return web.json_response({"ok": ok, "results": results}, status=200 if ok else 400)

    async def send_clipboard_post(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = None
        if not isinstance(body, dict) or not body.get("to") or not isinstance(body.get("text"), str):
            return web.json_response({"ok": False, "error": "bad-params"}, status=400)
        from .routing import deliver_with_repair

        async def deliver(ip_addr, port_num, fp):
            reply = await post_intent(
                ip_addr, clipboard_intent(ident["fingerprint"], body["text"]),
                port=port_num)
            return {"ok": True, "to": fp, "reply": reply}

        try:
            result, repaired = await deliver_with_repair(
                store, ident, str(body["to"]), deliver)
        except PeerError as error:
            return web.json_response({"ok": False, "error": error.kind,
                                      "detail": error.detail}, status=400)
        if repaired:
            result["repaired"] = True
        return web.json_response(result)

    def _pending_with_alias(store, gate) -> list[dict]:
        pending = gate.pending()
        for item in pending:
            row = store.con.execute(
                "SELECT alias FROM persistence_devices WHERE fingerprint=?",
                (item["fingerprint"],)).fetchone()
            if row and row[0]:
                item["alias"] = row[0]
        return pending

    async def overview_get(request: web.Request) -> web.Response:
        settings = store.prefs()
        media = {"sessions": media_manager.list(), "audit": media_manager.audit[-50:]} \
            if media_manager is not None else {"sessions": [], "audit": []}
        adb = {"ok": False, "error": "adb-disabled", "devices": []}
        if adb_client is not None:
            try:
                adb = {"ok": True, "devices": [device.as_dict()
                                                for device in await adb_client.devices()]}
            except AdbError as error:
                adb = {"ok": False, "error": error.kind, "detail": error.detail,
                       "devices": []}
        return web.json_response({
            "version": __version__,
            "build": build_id(),
            "self": {"id": ident["fingerprint"], "alias": ident["alias"],
                     "deviceModel": ident.get("deviceModel", "Windows"),
                     "ip": local_ip(), "port": channel_port, "online": True,
                     "pid": os.getpid()},
            "devices": store.visible_devices(own=ident["fingerprint"]),
            "bubbles": store.bubbles(100),
            "groups": store.groups(), "media": media, "adb": adb,
            "paired": [row[0] for row in store.con.execute(
                "SELECT fingerprint FROM pair_devices")],
            "pendingPairs": _pending_with_alias(store, pair_gate),
            "settings": {"autoReceive": settings.get("autoReceive", True),
                         "saveDir": settings.get("saveDir", ""),
                         "theme": settings.get("theme", "system")},
        })

    async def discover_scan_post(request: web.Request) -> web.Response:
        """One-shot LAN sweep (GUI refresh / recovery after an address move)."""
        if scan_fn is None:
            return web.json_response({"ok": False, "error": "scan-disabled"},
                                     status=503)
        try:
            found = await scan_fn()
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)
        return web.json_response({"ok": True, "found": [
            {"fingerprint": d.get("fingerprint"), "alias": d.get("alias"),
             "ip": d.get("ip"), "port": d.get("port")} for d in (found or [])]})

    async def pair_link_get(request: web.Request) -> web.Response:
        """One QR for the phone: pairing plus the model-gateway address/token."""
        from .model_gateway import share_info
        from .qrcode import pair_uri
        # share_info probes the gateway over HTTP; on the event loop that would
        # freeze every device message and discovery reply for up to its timeout.
        loop = asyncio.get_running_loop()
        model = await loop.run_in_executor(None, share_info, store)
        link = pair_uri(ident["fingerprint"], channel_port,
                        store.own_pair_key(), ip=local_ip(),
                        model_base=(model or {}).get("base", ""),
                        model_token=(model or {}).get("token", ""))
        return web.json_response({"ok": True, "link": link, "model": model})

    async def adb_pair_post(request: web.Request) -> web.Response:
        """Wait for the scanned pairing service, `adb pair`, then connect."""
        from .adb_wireless import (AdbWirelessError, connect as wireless_connect,
                                   pair as wireless_pair)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        service = str(body.get("service") or "")
        password = str(body.get("password") or "")
        if not service or not password:
            return web.json_response({"ok": False, "error": "bad-params"},
                                     status=400)
        timeout = float(body.get("timeout") or 90.0)
        adb_path = getattr(adb_client, "adb_path", None)

        def run():
            wireless_pair(service, password, adb_path=adb_path, timeout=timeout)
            return wireless_connect(adb_path=adb_path)

        try:
            loop = asyncio.get_running_loop()
            result = await loop.run_in_executor(None, run)
        except AdbWirelessError as exc:
            return web.json_response({"ok": False, "error": exc.kind,
                                      "detail": exc.detail}, status=503)
        except Exception as exc:  # noqa: BLE001
            return web.json_response({"ok": False, "error": "adb-pair",
                                      "detail": str(exc)}, status=503)
        return web.json_response(result)

    async def adb_connect_post(request: web.Request) -> web.Response:
        """One click: discover the phone, relay through loopback, connect.

        Android's wireless-debugging QR is displayed *by the phone* for the host
        to scan, so there is no phone-side scanner to feed from here.
        """
        from .adb_wireless import AdbWirelessError, connect as wireless_connect
        adb_path = getattr(adb_client, "adb_path", None)

        def run():
            return wireless_connect(adb_path=adb_path)

        try:
            loop = asyncio.get_running_loop()
            result = await loop.run_in_executor(None, run)
        except AdbWirelessError as exc:
            return web.json_response({"ok": False, "error": exc.kind,
                                      "detail": exc.detail}, status=503)
        except Exception as exc:  # noqa: BLE001 - report, never 500 silently
            return web.json_response({"ok": False, "error": "adb-connect",
                                      "detail": str(exc)}, status=503)
        return web.json_response(result)

    async def adb_devices_get(request: web.Request) -> web.Response:
        if adb_client is None:
            return web.json_response({"ok": False, "error": "adb-disabled"}, status=503)
        try:
            devices = await adb_client.devices()
            return web.json_response({"ok": True, "devices": [d.as_dict() for d in devices]})
        except AdbError as e:
            return web.json_response({"ok": False, "error": e.kind, "detail": e.detail}, status=503)

    async def adb_transfer_post(request: web.Request) -> web.Response:
        if adb_client is None:
            return web.json_response({"ok": False, "error": "adb-disabled"}, status=503)
        try:
            body = await request.json()
            action = body.get("action")
            serial = body.get("serial")
            if action == "push":
                result = await adb_client.push(str(body.get("source", "")),
                                               str(body.get("destination", "")), serial)
            elif action == "pull":
                result = await adb_client.pull(str(body.get("source", "")),
                                               str(body.get("destination", "")), serial)
            else:
                return web.json_response({"ok": False, "error": "transfer-action-required"}, status=400)
            return web.json_response(result)
        except (AdbError, ValueError, AttributeError) as e:
            if isinstance(e, AdbError):
                return web.json_response({"ok": False, "error": e.kind, "detail": e.detail}, status=400)
            return web.json_response({"ok": False, "error": "bad-json", "detail": str(e)}, status=400)

    def media_error(error: SessionError) -> web.Response:
        # capability-not-granted 是**授权**问题（配对 ≠ 授权），不是坏请求：403，
        # 且 detail 已带「去哪授予」的说明，GUI/CLI 可以直接展示。
        status = 404 if error.kind in ("no-session", "no-media") else 403 if error.kind in (
            "not-paired", "not-approved", "control-not-approved", "source-mismatch",
            "capability-not-granted") else 400
        return web.json_response({"ok": False, "error": error.kind,
                                  "detail": error.detail}, status=status)

    async def media_sessions_get(request: web.Request) -> web.Response:
        if media_manager is None:
            return web.json_response({"ok": False, "error": "media-disabled"}, status=503)
        # 活动会话 + 最近结束的终态历史（含 last_error），字段契约见
        # docs/media-v2.9.md「桌面 API」。
        return web.json_response({"ok": True, "sessions": media_manager.list(),
                                  "audit": media_manager.audit[-50:]})

    async def media_session_get(request: web.Request) -> web.Response:
        """单个会话的完整契约字段；刚结束的会话仍可查到，便于排障。"""
        if media_manager is None:
            return web.json_response({"ok": False, "error": "media-disabled"},
                                     status=503)
        try:
            session = media_manager.describe(request.match_info["call_id"])
        except SessionError as error:
            return media_error(error)
        return web.json_response({"ok": True, "session": session})

    async def media_request_post(request: web.Request) -> web.Response:
        if media_manager is None:
            return web.json_response({"ok": False, "error": "media-disabled"}, status=503)
        try:
            body = await request.json()
            target = str(body.get("deviceId", ""))
            capabilities = body.get("capabilities") or ["view"]
            result = media_manager.request(target, capabilities)
            row = store.con.execute(
                "SELECT COALESCE(ip,''), COALESCE(port, 0) FROM persistence_devices WHERE fingerprint LIKE ?",
                (target[:8] + "%",)).fetchone()
            if not row or not row[0]:
                raise SessionError("no-device", "paired peer has no known address")
            request_payload = {"action": "request", "from": ident["fingerprint"],
                               "callId": result["callId"], "capabilities": result["requested"],
                               "publicKey": result["publicKey"]}
            try:
                await post_json(row[0], "/webrtc/v1/session", request_payload,
                                port=int(row[1] or 8891))
            except Exception as exc:
                media_manager.revoke(result["callId"], "request delivery failed")
                raise SessionError("unreachable", str(exc)[:160])
            return web.json_response({"ok": True, "session": result})
        except (AttributeError, TypeError, json.JSONDecodeError):
            return web.json_response({"ok": False, "error": "bad-json"}, status=400)
        except SessionError as error:
            return media_error(error)

    async def media_decision_post(request: web.Request) -> web.Response:
        if media_manager is None:
            return web.json_response({"ok": False, "error": "media-disabled"}, status=503)
        try:
            body = await request.json()
            call_id = str(body.get("callId", ""))
            current = media_manager.require(call_id)
            if current.receiver != ident["fingerprint"]:
                raise SessionError("not-receiver", "only the receiving device can decide")
            approved = body.get("approve") is True
            if approved:
                result = media_manager.approve(call_id, body.get("capabilities") or ["view"])
            else:
                result = media_manager.deny(call_id, str(body.get("reason") or "denied by user"))
            peer = current.initiator
            row = store.con.execute(
                "SELECT COALESCE(ip,''), COALESCE(port, 0) FROM persistence_devices WHERE fingerprint LIKE ?",
                (peer[:8] + "%",)).fetchone()
            if not row or not row[0]:
                raise SessionError("no-device", "initiator has no known address")
            decision = {"action": "decision", "from": ident["fingerprint"],
                        "callId": call_id, "approve": approved,
                        "capabilities": result.get("approved", []),
                        "reason": result.get("reason")}
            if approved:
                decision.update(publicKey=result["publicKey"], expiresAt=result["expiresAt"])
            await post_json(row[0], "/webrtc/v1/session", decision,
                            port=int(row[1] or 8891))
            return web.json_response({"ok": True, "session": result})
        except (AttributeError, TypeError, json.JSONDecodeError):
            return web.json_response({"ok": False, "error": "bad-json"}, status=400)
        except SessionError as error:
            return media_error(error)

    async def media_control_post(request: web.Request) -> web.Response:
        if media_manager is None or media_runtime is None:
            return web.json_response({"ok": False, "error": "media-disabled"}, status=503)
        try:
            body = await request.json()
            call_id = str(body.get("callId", ""))
            session = media_manager.require(call_id)
            if session.initiator != ident["fingerprint"] or "control" not in session.approved:
                raise SessionError("control-not-approved", "local session has no control capability")
            media_runtime.get(call_id).send_control(body.get("event") or {})
            return web.json_response({"ok": True})
        except (AttributeError, TypeError, json.JSONDecodeError):
            return web.json_response({"ok": False, "error": "bad-json"}, status=400)
        except SessionError as error:
            return media_error(error)

    async def media_revoke_post(request: web.Request) -> web.Response:
        if media_manager is None:
            return web.json_response({"ok": False, "error": "media-disabled"}, status=503)
        try:
            body = await request.json()
            result = media_manager.revoke(str(body.get("callId", "")),
                                          str(body.get("reason") or "revoked locally"))
            return web.json_response({"ok": True, "session": result})
        except (AttributeError, json.JSONDecodeError):
            return web.json_response({"ok": False, "error": "bad-json"}, status=400)
        except SessionError as error:
            return media_error(error)

    async def media_offer_post(request: web.Request) -> web.Response:
        if media_runtime is None:
            return web.json_response({"ok": False, "error": "media-disabled"}, status=503)
        try:
            body = await request.json()
            call_id = str(body.get("callId", ""))
            session = media_manager.require(call_id)
            if session.initiator != ident["fingerprint"] or session.state != "approved":
                raise SessionError("not-approved")
            peer = media_runtime.create(call_id)
            peer.add_control_channel()
            offer = await peer.offer()
            envelope = media_manager.next_signal(call_id, "offer", offer)
            remote = media_manager.peer(session)
            row = store.con.execute(
                "SELECT COALESCE(ip,''), COALESCE(port, 0) FROM persistence_devices WHERE fingerprint=?",
                (remote,)).fetchone()
            if not row or not row[0]:
                raise SessionError("no-device", "peer has no known address")
            response = await post_json(row[0], "/webrtc/v1/signal", envelope,
                                       port=int(row[1] or 8891), timeout=30)
            answer_signal = response.get("signal") if isinstance(response, dict) else None
            if not isinstance(answer_signal, dict):
                raise SessionError("bad-answer", "peer did not return an authenticated answer")
            media_manager.verify_signal(answer_signal, source_ip=row[0])
            await peer.apply_answer(answer_signal.get("payload") or {})
            return web.json_response({"ok": True, "callId": call_id,
                                      "session": media_manager.require(call_id).public()})
        except SessionError as error:
            return media_error(error)

    async def media_answer_post(request: web.Request) -> web.Response:
        if media_runtime is None:
            return web.json_response({"ok": False, "error": "media-disabled"}, status=503)
        try:
            body = await request.json()
            call_id = str(body.get("callId", ""))
            session = media_manager.require(call_id)
            if session.receiver != ident["fingerprint"] or session.state != "approved":
                raise SessionError("not-approved")
            peer = media_runtime.create(call_id)
            answer = await peer.answer(body.get("offer") or {}, share_screen="view" in session.approved)
            return web.json_response({"ok": True, "callId": call_id, "answer": answer})
        except (KeyError, TypeError):
            return web.json_response({"ok": False, "error": "bad-offer"}, status=400)
        except SessionError as error:
            return media_error(error)

    async def media_apply_answer_post(request: web.Request) -> web.Response:
        if media_runtime is None:
            return web.json_response({"ok": False, "error": "media-disabled"}, status=503)
        try:
            body = await request.json()
            call_id = str(body.get("callId", ""))
            await media_runtime.get(call_id).apply_answer(body.get("answer") or {})
            return web.json_response({"ok": True, "callId": call_id})
        except (KeyError, TypeError):
            return web.json_response({"ok": False, "error": "bad-answer"}, status=400)
        except SessionError as error:
            return media_error(error)

    async def media_snapshot_get(request: web.Request) -> web.StreamResponse:
        if media_runtime is None:
            raise web.HTTPNotFound()
        path = media_runtime.snapshot(request.match_info["call_id"])
        if path is None:
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Cache-Control": "no-store"})

    async def stub_post(request: web.Request) -> web.Response:
        return web.json_response({"error": "not implemented in flix-cli yet",
                                  "route": request.path}, status=501)

    # Loopback origins that may call this API from a browser. Kept explicit:
    # the official client answers `access-control-allow-origin: *` (baseline
    # §2.2 #27), but our API accepts mutations, so a wildcard would let **any**
    # page in the user's browser drive it. We echo only a loopback origin.
    _LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

    def _cors_headers(origin: str | None) -> dict:
        """CORS headers for an allowed loopback origin (empty otherwise).

        No ``*``, and no ``allow-credentials``: the API has no cookie auth, and
        a wildcard origin on a localhost mutation endpoint is exactly the
        DNS-rebinding hole `_localhost_guard` exists to close.
        """
        from urllib.parse import urlsplit
        if not origin or origin == "null":
            return {}
        try:
            host = (urlsplit(origin).hostname or "").lower()
        except ValueError:
            return {}
        if host not in _LOOPBACK_HOSTS:
            return {}
        return {"Access-Control-Allow-Origin": origin,
                "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type",
                "Access-Control-Max-Age": "600",
                "Vary": "Origin"}

    @web.middleware
    async def _localhost_guard(request: web.Request, handler):
        """DNS-rebinding / CSRF guard for an unauthenticated loopback API.

        Binding to 127.0.0.1 does not stop a browser: a malicious page can
        POST a "simple request" (text/plain) to localhost, and DNS rebinding
        makes Host look local. Require a loopback Host, reject foreign Origin,
        and force JSON for mutations (which triggers CORS preflight).

        v2.9.0 adds the preflight answer the official API has (204 + CORS,
        baseline §2.2 #27). The **checks stay identical and run first**: a
        foreign Origin still gets 403, and only a loopback Origin is echoed
        back — so nothing about the guard is relaxed, a browser page on this
        machine simply stops getting "405 / blocked".
        """
        from urllib.parse import urlsplit
        host = (request.headers.get("Host") or "").strip()
        hostname = host.rsplit(":", 1)[0].strip("[]").lower()
        if hostname not in _LOOPBACK_HOSTS:
            return web.json_response({"error": "forbidden host"}, status=403)
        origin = request.headers.get("Origin")
        if origin and origin != "null":
            if (urlsplit(origin).hostname or "").lower() not in _LOOPBACK_HOSTS:
                return web.json_response({"error": "forbidden origin"},
                                         status=403)
        cors = _cors_headers(origin)
        if request.method == "OPTIONS":
            # Preflight: no handler runs, no state is touched.
            return web.Response(status=204, headers=cors or {})
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            ctype = (request.headers.get("Content-Type") or "")
            if ctype.split(";")[0].strip().lower() != "application/json":
                return web.json_response(
                    {"error": "content-type must be application/json"},
                    status=415)
        response = await handler(request)
        if cors and isinstance(response, web.Response):
            for key, value in cors.items():
                response.headers.setdefault(key, value)
        return response

    app = web.Application(middlewares=[_localhost_guard])
    app.on_shutdown.append(on_shutdown)
    app.router.add_get("/api/overview", overview_get)
    app.router.add_get("/api/self", self_get)
    app.router.add_get("/api/devices", devices_get)
    app.router.add_get("/api/settings", settings_get)
    app.router.add_get("/api/bubbles", bubbles_get)
    app.router.add_get("/api/groups", groups_get)
    app.router.add_get("/api/groups/{group}/history", group_history_get)
    app.router.add_post("/api/groups/send", group_send_post)
    app.router.add_post("/api/groups/update", group_update_post)
    app.router.add_post("/api/groups/create", group_create_post)
    app.router.add_get("/api/events", events_get)
    app.router.add_get("/api/pair-link", pair_link_get)
    app.router.add_get("/api/adb/devices", adb_devices_get)
    app.router.add_post("/api/adb/connect", adb_connect_post)
    app.router.add_post("/api/adb/pair", adb_pair_post)
    app.router.add_post("/api/adb/transfer", adb_transfer_post)
    app.router.add_post("/api/send-text", send_text_post)
    app.router.add_post("/api/send-files", send_files_post)
    app.router.add_post("/api/send-clipboard", send_clipboard_post)
    app.router.add_get("/api/media/sessions", media_sessions_get)
    app.router.add_get("/api/media/sessions/{call_id}", media_session_get)
    app.router.add_post("/api/media/request", media_request_post)
    app.router.add_post("/api/media/decision", media_decision_post)
    app.router.add_post("/api/media/revoke", media_revoke_post)
    app.router.add_post("/api/media/control", media_control_post)
    app.router.add_post("/api/media/offer", media_offer_post)
    app.router.add_post("/api/media/answer", media_answer_post)
    app.router.add_post("/api/media/apply-answer", media_apply_answer_post)
    app.router.add_get("/api/media/{call_id}/snapshot", media_snapshot_get)
    app.router.add_post("/api/pair", pair_post)
    app.router.add_post("/api/discover/scan", discover_scan_post)
    app.router.add_post("/api/pair/approve", pair_approve_post)
    for route in ("/api/respond-pair",
                  "/api/accept-transfer", "/api/cancel-transfer"):
        app.router.add_post(route, stub_post)

    # /api/webrtc/* — real signaling-plane handlers over the shared hub
    # [compat: media transport not implemented; official TransAction names
    # for offer/answer/ice are still unknown (protocol.md §11)].
    async def webrtc_post(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "bad json"}, status=400)
        stype = request.path.rsplit("/", 1)[-1]
        target = payload.get("deviceId") or ""
        sig = {"from": ident["fingerprint"], "to": target, "type": stype,
               "callId": payload.get("callId"),
               "payload": payload.get("payload") or payload.get("sdp") or {}}
        result = webrtc_hub.apply(sig)
        if target:
            from .channel import post_json
            row = store.con.execute(
                "SELECT COALESCE(ip,''), COALESCE(port, 0) FROM persistence_devices"
                " WHERE fingerprint LIKE ?", (target[:8] + "%",)).fetchone()
            if row and row[0]:
                import asyncio as _aio
                from . import DEVICE_PORT

                async def _push():
                    try:
                        await post_json(row[0], "/webrtc/signal",
                                        {"from": ident["fingerprint"], **sig},
                                        port=int(row[1] or DEVICE_PORT))
                    except Exception:
                        pass
                _aio.create_task(_push())
        return web.json_response({"ok": True, **result})

    for route in ("/api/webrtc/offer", "/api/webrtc/answer",
                  "/api/webrtc/ice", "/api/webrtc/hangup"):
        app.router.add_post(route, webrtc_post)
    return app, publish


async def serve_desktop_api(store, ident, send_text_fn, port: int,
                            channel_port: int = 8891, webrtc_hub=None,
                            adb_client=None, media_manager=None, media_runtime=None,
                            scan_fn=None):
    app, publish = make_desktop_app(store, ident, send_text_fn,
                                    api_port=port, channel_port=channel_port,
                                    webrtc_hub=webrtc_hub, adb_client=adb_client,
                                    media_manager=media_manager,
                                    media_runtime=media_runtime,
                                    scan_fn=scan_fn)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    return runner, publish
