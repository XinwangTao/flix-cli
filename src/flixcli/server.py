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
import re
import sys
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

from aiohttp import web

from . import DEVICE_PORT, model, presence
from . import ratelimit
from . import secure_channel
from .console import safe_stream
from .config import (SECRET_ORIGIN_HTTP, SECRET_ORIGIN_QR,
                     capability_detail)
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

# Official 2.4.0+127 TransAction name sent by `cancelSend` when the file queue
# gives up (baseline §4.5: `cancelSend 5` → `sendCancelMessage`). Kept here
# instead of model.py so the wire vocabulary of this task stays in one place.
_ACTION_CANCEL_RECEIVE = "cancelReceive"


def _log_shell_failure(sid: str, sender: str, command: str, exc: BaseException) -> None:
    """Leave a trace behind when an rdShell request dies.

    Without this the daemon answered a bare aiohttp 500, which looks the same
    from the peer as a crashed process and left the operator nothing to grep
    for.
    """
    who = str(sender)[:8] if sender else "?"
    row_id = str(sid)[:8] if sid else "?"
    shown = command if isinstance(command, str) else repr(command)
    err = safe_stream(sys.stderr)
    print(f"[shell] {who} failed: {type(exc).__name__}: {exc} "
          f"cmd={shown[:120]!r} id={row_id}", file=err, flush=True)
    traceback.print_exception(type(exc), exc, exc.__traceback__, file=err)
    err.flush()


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


# 地址漂移但没有密码学证明时的拒绝码。**发现层的问题不能靠鉴权层猜**：
# 旧实现会回调来源主机的 /ping_v2，只要对方自报 fingerprint 相等就改写
# persistence_devices.ip 并放行 —— 而 fingerprint 在 announce / ping_v2 上本来就
# 是公开的，于是同网段任何主机都能把某设备的记录地址改到自己这边，随后
# /bubble、/file、/intent rdShell、/shell/pty 全部放行（红队实测：远程执行命令）。
# 现在只有「带有效 HMAC 签名」的请求才允许写回地址；没有共享密钥的旧配对在
# 地址漂移时一律拒绝，并告诉用户下一步是重新配对。
ADDRESS_DRIFT_NEEDS_REPAIR = "address-drift-needs-repair"


# --- 诊断日志脱敏 -------------------------------------------------------------
# wire_capture.log 会被人贴进 Issue、也会留在地上：URL 里的凭据（模型网关令牌、
# 发送页 PIN、请求签名）必须打码。红队实测旧实现把 `?token=<网关令牌>` 整条写进
# 日志，令牌因此进了日志与浏览器历史。
_REDACT_QUERY_KEYS = (
    "pin", "token", "access_token", "upstream_token", "api_key", "apikey",
    "secret", "sig", "x-rd-sig", "nonce", "password", "passwd",
)
_REDACT_QUERY_RE = re.compile(
    r"(?i)(^|[?&])(" + "|".join(re.escape(k) for k in _REDACT_QUERY_KEYS)
    + r")=[^&]*")
_REDACT_HEADERS = frozenset({
    "x-api-key", "authorization", "proxy-authorization", "x-rd-sig",
    "cookie", "set-cookie",
})


def _redact_query(path_qs: str) -> str:
    """URL 查询串里的凭据值替换成 ``***``；其它键原样保留。"""
    if not path_qs or "=" not in path_qs:
        return path_qs
    return _REDACT_QUERY_RE.sub(
        lambda match: f"{match.group(1)}{match.group(2)}=***", path_qs)


def _redact_headers(headers) -> dict:
    """请求头里只打码凭据（``x-api-key`` / ``authorization`` / ``x-rd-sig`` …）。"""
    redacted: dict[str, str] = {}
    for key, value in dict(headers).items():
        redacted[key] = "***" if str(key).lower() in _REDACT_HEADERS else value
    return redacted



def _heal_peer_ip(store, fingerprint: str, ip: str) -> str:
    """把**已通过身份判定**的来源地址写回设备表，返回旧地址（无记录时为空串）。

    写入语义：表里有该 fingerprint 就覆盖 ``ip``（地址漂移的意思正是旧地址已经
    失效，所以这里**必须**覆盖，与 ``_record_peer_ip`` 的「不覆盖」相反）；表里
    没有就插入一行 ``(fingerprint, ip, port=DEVICE_PORT)``。

    调用前提（由两个调用点各自保证，本函数不重复判定身份）：
      * 基础通道（``/bubble``、``/file``、剪贴板、群同步等）：签名验过
        （``secure_channel.OK``），或 ``_identify_peer`` 判定的「已配对 + 私有
        来源漂移」；
      * 特权通道（rdShell ``/intent``、``/shell/pty``、``/webrtc/*``）**永不**调用
        本函数 —— 它们走 ``_identify_peer`` 的 ``sensitive`` 分支，地址漂移一律
        403 且不写回。自报 fingerprint 从来不算身份证明。

    限频（``ratelimit.HealLimiter``）在**调用点**、写库**之前**判定，只决定这一次
    要不要刷新路由缓存；它**不参与也不影响验签 / 身份结论**。被限频时本函数根本
    不会被调用，调用方按「地址没漂移」继续处理业务（绝不因此返回 403）。
    额度按通道隔离（``CHANNEL_SIGNED`` / ``CHANNEL_PAIRED``），见
    ``_refresh_peer_address``。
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


def _refresh_peer_address(store, sender: str, remote: str, *,
                          channel: str, source: str, note: str = "") -> None:
    """按 ``channel`` 的**独立**配额决定这一次要不要把 ``remote`` 写回设备表。

    ``channel`` 是自愈通道：``ratelimit.CHANNEL_SIGNED``（验签通过）与
    ``ratelimit.CHANNEL_PAIRED``（仅配对 / 无签名兼容路径）各有自己的每小时额度
    与失败退避。隔离的理由是攻击面不对称：兼容路径只凭「已配对 + 私有来源」就能
    触发，而 fingerprint 在 announce / ``ping_v2`` 上公开，同网段任何主机都能反复
    刷它；若两条路共用额度，攻击者刷光额度就能让真持密钥的对端在换地址时再也
    修不回来（限频器成了针对修复能力的拒绝服务工具）。

    本函数**只**决定写不写库：被限频 / 写库失败都只是「这次路由缓存没刷新」，
    返回后调用方必须按已经成立的身份结论继续（绝不因此 403）。
    被抑制 / 失败 / 成功的日志统一 ``[trust]`` 前缀，并带 ``channel=``，
    抑制日志另带 ``reason=``（``cooldown`` / ``hourly_cap``）。
    """
    limiter = ratelimit.limiter_for(store, sender, channel=channel)
    allowed, reason = limiter.allow()
    if not allowed:
        print(f"[trust] heal_suppressed channel={channel} reason={reason} "
              f"fp={sender[:8]}", file=sys.stderr, flush=True)
        return
    try:
        old = _heal_peer_ip(store, sender, remote)
    except Exception as exc:  # noqa: BLE001 - 写库失败不该打死请求
        # 设备表写不进去，下一次请求会再走一遍漂移判定；把失败记进退避，
        # 免得库坏掉时每条消息都撞一次 IO。
        limiter.record(False)
        print(f"[trust] heal failed channel={channel} fp={sender[:8]} "
              f"{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return
    limiter.record(True)
    print(f"[trust] address self-healed by {source} channel={channel} "
          f"fp={sender} old={old or '?'} new={remote}{note}",
          file=sys.stderr, flush=True)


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


def _trusted_sender(store, sender, remote) -> bool:
    """Pairing alone is not identity: the fingerprint is public on the wire.

    This is the strict, no-network fast path: the request must also come from the
    address we learned for that paired device. It is the **only** way a peer
    without a shared secret may be trusted; a drifted address is refused with
    ``address-drift-needs-repair`` (see `_identify_peer`) instead of being
    self-healed from a self-reported fingerprint.
    """
    if not isinstance(sender, str) or not sender or not store.is_paired(sender):
        return False
    expected = _device_ip(store, sender)
    return bool(expected) and bool(remote) and expected == remote


async def _body_digest_for(request: web.Request) -> str:
    """规范串里的 body 摘要（两端逐字一致）。

    ``/file`` 是流式上传：在 handler 之前读完正文会破坏「边收边写 + 声明大小
    校验」的语义，所以两端约定 ``/file`` 用空 body 的摘要（文件完整性由
    size/409 校验负责）。``GET``（``/shell/pty`` 的 WebSocket 升级）没有正文。
    其它入口的 body 已经被 handler 的 ``request.json()`` 读过，aiohttp 会命中
    缓存，这里不会二次读网络。
    """
    if request.method == "GET" or request.path == "/file":
        return secure_channel.EMPTY_BODY_SHA256
    try:
        return secure_channel.body_digest(await request.read())
    except Exception:  # noqa: BLE001 - 读不到正文 = 无法验签，交给下面拒绝
        return ""


async def _identify_peer(store, request: web.Request, sender, *, ident: dict,
                          device_port: int = DEVICE_PORT,
                          sensitive: bool = False) -> tuple[bool, str]:
    """请求入口的身份判定：**配对即身份**，密钥是可选的增强。

    设计变更（v2.8.0，用户决策 + 官方互通）：官方 Flix 客户端没有共享密钥、
    没有签名头、配对码也不校验（实测向官方发 `askPairDevice` 带错码仍回
    `{0: success}`）。所以「强制密钥」等于「永远连不上官方」。本函数把身份
    退回「配对 + 来源地址」这一层，与官方行为一致；**安全边界改由能力授权
    （``capability_grants``）承担**：配对只给 ``message``，``exec``/``screen``/
    ``control`` 必须本机显式授予。配对 ≠ 授权，这一条不变。

    判定顺序：
      1. 没有 sender / 未配对 -> 拒绝；
      2. 该 peer **有**密钥：验签通过即信任（来源地址不一致时写回，鉴权成功
         才更新路由缓存）。**完全没有签名**时不拒绝，降级到第 3 步的条件
         （官方/旧客户端不会签名）；但**签名存在却是错的**（坏签名 / 过期 /
         重放 / fingerprint 不符）一律 403 —— 否则攻击者发个坏签名就能把
         好请求挤到弱路径上。
      3. 按「配对 + 来源地址」判定：地址一致即信任；地址漂移时，若来源是
         私有网段（含回环，USB 回路用）则**写回新地址**并放行 —— 地址是缓存，
         配对才是身份，这是 v2.7.0 的语义，也是官方客户端能用的前提；公网
         来源永不写回。

    ``sensitive`` 现在只影响日志（记录"特权路由走了弱身份"），不再单独拒绝：
    真正的门在调用方的 ``has_grant`` 上。
    """
    if not isinstance(sender, str) or not sender:
        return False, "sender fingerprint missing"
    if not store.is_paired(sender):
        return False, f"sender {sender} is not paired"
    remote = request.remote or ""
    expected = _device_ip(store, sender)

    secret = secure_channel.peer_secret(sender)
    if secret:
        state, detail = secure_channel.verify_headers(
            secret, request.headers, method=request.method, path=request.path,
            digest=await _body_digest_for(request), sender=sender)
        if state == secure_channel.OK:
            if remote and expected and expected != remote:
                # 限频只拦「写库」这一步：验签已经通过 = 身份成立，业务必须继续。
                _refresh_peer_address(store, sender, remote,
                                      channel=ratelimit.CHANNEL_SIGNED,
                                      source="signature")
            return True, ""
        if state != secure_channel.MISSING_SIGNATURE:
            # 带了签名但过不了：绝不降级（否则坏签名 = 绕过签名层）
            print(f"[trust] signature rejected fp={sender} remote={remote} "
                  f"{state}: {detail}", file=sys.stderr, flush=True)
            return False, f"{state}: {detail}"

    # --- 配对即身份（官方客户端与旧配对都走这里） --------------------------
    if _trusted_sender(store, sender, remote):
        return True, ""
    # 地址漂移：**基础通道**允许私有网段自愈（官方客户端没有密钥，不自愈就永远
    # 连不上）；**特权通道（sensitive）拒绝**——exec/PTY 是最危险的能力，要求
    # 来源地址与记录严格一致，绝不因为"它说是谁"就把记录改到攻击者地址上。
    # 这样"地址漂移"这条红队攻击路径对特权能力仍然关闭。
    if sensitive:
        print(f"[trust] sensitive route refused on address drift fp={sender} "
              f"expected={expected or '?'} remote={remote or '?'} "
              f"route={request.path}", file=sys.stderr, flush=True)
        return False, (
            f"{ADDRESS_DRIFT_NEEDS_REPAIR}: privileged route {request.path} "
            f"requires the recorded address. paired sender {sender} answered "
            f"from {remote or '<no source>'}, record says "
            f"{expected or '<none>'} "
            f"(expected={expected or '?'} remote={remote or '?'})")
    if remote and _is_private_remote(remote):
        # 基础通道的自愈同样受限频约束：被拦下时**仍然放行**（配对即身份，地址
        # 只是缓存），只是这次不刷新路由缓存 —— 绝不能因为没写库就变成 403。
        # 走兼容通道的额度：它与验签通道隔离，刷这条路刷不掉验签自愈里那份。
        _refresh_peer_address(
            store, sender, remote, channel=ratelimit.CHANNEL_PAIRED,
            source="pairing",
            note=(" (basic channel; privileged routes still require the "
                  "recorded address)"))
        return True, ""
    print(f"[trust] address drift refused fp={sender} expected="
          f"{expected or '?'} remote={remote or '?'} route={request.path} "
          f"(public source is never trusted)", file=sys.stderr, flush=True)
    return False, (
        f"{ADDRESS_DRIFT_NEEDS_REPAIR}: paired sender {sender} answered from "
        f"{remote or '<no source>'}, but its record says {expected or '<none>'}. "
        f"Only a private-network source may re-learn the address "
        f"(expected={expected or '?'} remote={remote or '?'})")


async def _group_resolve(store, request: web.Request, code, *, ident: dict,
                         device_port: int = DEVICE_PORT) -> web.Response:
    """`/group/v1/command` 的 resolve 分支：官方应答信封 + 分级可见性。

    信封（v2.9.0 G3，官方 2.4.0+127 逐字取证）：**无论命中与否都回 200**，体是
    顶层 `groups` 数组 —— 群号不存在时逐字为 ``{"groups":[]}``（见
    docs/interop-v2.9-baseline.md §2.1 #10）。旧实现回 ``404 {"error":"找不到群组"}``
    并把命中信息放在 ``{"action","code","data"}`` 里，官方的「加入群组」流程因此
    永远解析不到群信息。

    安全（2026-11-30 红队 H，**不变**）：这个入口没有验签，而 4 位群号只有 10^4
    种，枚举一遍就知道哪些群存在。所以未验签的调用只拿到 ``groupName`` 与
    ``memberCount``，**不吐成员 fingerprint**（指纹是身份锚点，拿到它就能在别处
    冒充）；只有群成员本人在记录地址上（或带有效签名）才拿到完整 ``members``。
    顶层为了向后兼容仍带旧的 ``action``/``code``/``data`` 三件套。
    """
    g = store.group_by_code(str(code)) if code is not None else None
    if not g:
        return web.Response(text=json.dumps({"groups": []}),
                            content_type="application/json")
    members = [str(fp) for fp in g["members"]]
    data: dict = {
        "groupId": g["id"],
        "groupName": g["name"],
        "memberCount": len(members),
    }
    # 只有「群成员自己在签名/已在记录地址上」才配看到完整成员表。
    # sensitive=True：群成员指纹是身份锚点，**地址漂移时不在这里自愈**——
    # 换了个来源地址来问，只回群名与人数（v2.8.0 保持这条收紧）。
    for candidate in members:
        trusted, _detail = await _identify_peer(
            store, request, candidate, ident=ident, device_port=device_port,
            sensitive=True)
        if trusted:
            data["members"] = members
            data["you"] = candidate
            break
    return web.Response(
        text=json.dumps({
            # 官方信封：调用方（官方桌面端/Android）只认这个数组。
            "groups": [dict(data)],
            # 向后兼容：v2.8.x 的调用方读的是这三个键。
            "action": "resolve", "code": str(code), "data": data,
        }),
        content_type="application/json")


def _accept_pair_secret(store, fingerprint: str, extra) -> str:
    """保存**请求方生成**的共享密钥并返回其来源（``qr``/``http``/空串）。

    为什么不在这里生成：无 TLS 时把 64 hex 明文回在配对响应体里，同网段具备
    中间人能力的人嗅探到这一次交换，就**永久**拿到该 peer 的密钥、永久可冒充。
    现在「谁生成谁保存」：发起方生成 → 放进配对 intent 的 ``extra.secret`` →
    我们只落库，**绝不在响应里回显**；响应体永远是逐字的 ``{0: success}``
    （旧客户端照样解析出 code=0，只是拿不到密钥，退回旧配对）。

    来源分级只看事实：回传的密钥若命中我们自己打印过的二维码 secret
    （``qr_pair_secrets``，一次性）就是 ``qr`` 带外强来源；否则是明文 HTTP
    交换的弱来源。
    """
    if not fingerprint:
        return ""
    shared = secure_channel.secret_from_pair_extra(extra)
    if not shared:
        return ""
    origin = (SECRET_ORIGIN_QR if store.consume_qr_secret(shared)
              else SECRET_ORIGIN_HTTP)
    # 同一条密钥被重复回传时不得把已有的强来源降级成弱来源：来源是对**那条密钥
    # 从哪条信道来**的事实判断，不是每次写入重新猜一遍。
    if (origin == SECRET_ORIGIN_HTTP
            and store.pair_secret_origin(fingerprint) == SECRET_ORIGIN_QR
            and store.pair_secret(fingerprint) == shared):
        return SECRET_ORIGIN_QR
    store.set_pair_secret(fingerprint, shared, origin=origin)
    return origin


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


def _carries_signature(request: web.Request) -> bool:
    """请求里是否带了任一条签名头（X-Rd-Fp/Ts/Nonce/Sig）。

    用来把「完全没签名」和「签了但验不过」分开：只有前者允许走 v2.9.0 的
    unverified 文本降级。带了签名却验不过的请求必须继续 403 —— 否则发一个烂
    签名就能把自己挤到弱路径上，签名层形同不存在。
    """
    for name in (secure_channel.HEADER_FP, secure_channel.HEADER_TS,
                 secure_channel.HEADER_NONCE, secure_channel.HEADER_SIG):
        if secure_channel.header_value(request.headers, name):
            return True
    return False


def _discovered_peer_at(store, sender, remote) -> bool:
    """Is ``sender`` a device we already put in the table **at this address**?

    This is the read-side fact used by the v2.9.0 unpaired-text path: the
    fingerprint is not enough (it is public on the wire), the recorded address
    has to match the source address of the request.
    """
    known_ip = _device_ip(store, sender)
    return bool(known_ip and remote and known_ip == remote)


# --- unverified-sender text budget (P0-2 rate limit) ------------------------
# Keeping an unpaired sender's text is a read-side downgrade, but it must not
# become unbounded storage: a host that is in our device table (it announced)
# could otherwise fill the transcript at line rate. 20 bubbles / 60 s per
# fingerprint is far above human chat and far below a flood.
_UNVERIFIED_BUDGET = 20
_UNVERIFIED_WINDOW_MS = 60_000
_unverified_seen: dict[str, list[int]] = {}


def _unverified_allowed(sender: str, now_ms: int | None = None) -> bool:
    """Sliding-window budget for unverified text; False = refuse (403)."""
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    window = _unverified_seen.setdefault(str(sender), [])
    cutoff = now - _UNVERIFIED_WINDOW_MS
    kept = [ts for ts in window if ts > cutoff]
    if len(kept) >= _UNVERIFIED_BUDGET:
        _unverified_seen[sender] = kept
        return False
    kept.append(now)
    _unverified_seen[sender] = kept
    # Bound the dict itself: drop senders whose window has fully expired.
    if len(_unverified_seen) > 256:
        for key in [k for k, v in _unverified_seen.items()
                    if not v or v[-1] <= cutoff]:
            _unverified_seen.pop(key, None)
    return True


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
    if media_manager is not None:
        # 能力授权层：看屏幕 / 远程控制必须**本机**显式授予（默认全拒）。
        # HTTP 边界（下面 media_session_post）与会话层（approve / handle_control）
        # 各查一次 —— 撤销授权能立刻掐断正在进行的远程控制，而不是等会话超时。
        media_manager.configure_grants(store)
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
        # `from` is attacker-controlled in the JSON body. Identity is the shared
        # secret exchanged at pairing time (HMAC signature); a paired peer
        # without a secret (旧配对) still rides the address fast path, and a
        # drifted legacy source may self-heal over /ping_v2 (see
        # `_identify_peer`).
        btype = bubble.get("type")
        content = bubble.get("content")
        trusted, trust_detail = await _identify_peer(
            store, request, sender, ident=ident, device_port=device_port)
        if not trusted:
            # A discovered, unpaired peer (typically the official Flix app)
            # gets one operator-confirmable pairing prompt instead of a
            # silent drop. The prompt does not change trust: only the approval
            # does.
            _offer_first_contact_pair(store, sender, request.remote,
                                      publish, pair_gate, ident, device_port)
            # v2.9.0 P0-2 (read-side downgrade, never a capability upgrade):
            # the official desktop client has **no** "accept pairing" entry, so
            # answering 403 makes the user's message vanish while the official
            # UI still shows "sent" (docs/interop-v2.9-baseline.md §4.4). Keep
            # a *text* bubble from a sender we already recorded at exactly this
            # source address, flag it `unverified`, and say 200 — the sender is
            # still not paired, still cannot send files/intents, and rdShell /
            # rdAgent / clipboard keep answering 403 below.
            #
            # **绝不吞掉「带了签名但验不过」的请求**：坏签名 / 过期 / 重放必须
            # 保持 403（`_identify_peer` 的既有铁律）。否则攻击者随手加一个烂
            # 签名就能把自己挤到这条弱路径上，等于把签名层整个绕过。所以这条
            # 降级只对**完全没带签名头**的请求生效。
            if (btype == model.BUBBLE_TEXT and isinstance(content, str)
                    and not _carries_signature(request)
                    and _discovered_peer_at(store, sender, request.remote)):
                if not _unverified_allowed(sender):
                    print(f"[trust] unverified text budget exhausted for "
                          f"fp={str(sender)[:8]} — refusing further bubbles",
                          file=sys.stderr, flush=True)
                    return web.Response(status=429,
                                        text="unverified sender rate limited")
                ts = _to_int(bubble.get("time"), int(time.time() * 1000))
                gid = (bubble.get("groupId")
                       if isinstance(bubble.get("groupId"), str) else "")
                store.add_text_bubble(bubble["id"], bubble["from"],
                                      str(bubble.get("to") or ""), content, ts, gid)
                publish("bubbleChanged", {"bubbleId": bubble["id"],
                                          "type": "text", "groupId": gid,
                                          "trust": presence.TRUST_UNVERIFIED})
                print(f"[trust] kept unverified text bubble fp="
                      f"{str(sender)[:8]} bubble={bubble['id'][:8]} "
                      f"(source is a recorded device, sender is not paired; "
                      f"no capability granted)", file=sys.stderr, flush=True)
                return web.Response(text="received bubble")
            return web.Response(status=403, text=trust_detail)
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
            trusted, trust_detail = await _identify_peer(
                store, request, clipboard_sender,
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
        if action == _ACTION_CANCEL_RECEIVE:
            return await _cancel_receive(intent, store)
        if action == model.ACTION_GROUP_SYNC:
            return await _group_sync_intent(intent, store, request,
                                            ident=ident,
                                            device_port=device_port)
        if action == model.ACTION_AGENT:
            return await _agent_intent(intent, store, request,
                                       ident=ident, device_port=device_port)
        if action == model.ACTION_SHELL:
            return await _shell_intent(intent, store, request,
                                       ident=ident, device_port=device_port)
        return web.Response(status=500, text="receive intent failed")

    async def _cancel_receive(intent: dict, store) -> web.Response:
        """Sender aborted the byte phase (`cancelSend` → ``cancelReceive``).

        Official 2.4.0+127 semantics (verbatim, baseline §2.1/§4.5): bubble
        exists → ``200 {0: success}``; bubble missing → ``500 receive intent
        failed``. v2.8.1 had no branch at all, so **every** abort answered 500
        and the official log filled with `sendCancelMessage发送失败: status code:
        500`.

        Security: this is a state change driven by an unauthenticated body, so
        the referenced bubble has to belong to a **paired** sender. Anything
        else keeps the old 500 answer — an unpaired or forged caller cannot
        disarm a transfer we are waiting for.
        """
        bid = intent.get("bubbleId")
        if not isinstance(bid, str) or not bid:
            return web.Response(status=500, text="receive intent failed")
        row = store.con.execute(
            "SELECT f.id, COALESCE(b.from_device, '') FROM file_contents f"
            " LEFT JOIN bubble_entities b ON b.id=f.id"
            " WHERE f.id=? OR f.resource_id=?", (bid, bid)).fetchone()
        if not row:
            return web.Response(status=500, text="receive intent failed")
        file_id, owner = row
        if not isinstance(owner, str) or not owner or not store.is_paired(owner):
            return web.Response(status=500, text="receive intent failed")
        # Disarm the pending upload without pretending it landed: `path` stays
        # NULL, so the UI keeps showing an unfilled file bubble instead of a
        # phantom download.
        store.con.execute(
            "UPDATE file_contents SET waiting_for_accept=0 WHERE id=?", (file_id,))
        store.con.commit()
        publish("fileCancelled", {"bubbleId": str(file_id), "reason": "peer-cancel"})
        return web.Response(text="{0: success}")

    async def _agent_intent(intent: dict, store, request: web.Request, *,
                            ident: dict, device_port: int = DEVICE_PORT) -> web.Response:
        """Agent-to-agent envelope (v2K).

        The transport only ever stores text: whatever the two AIs say to each
        other, nothing here executes it. The trust gate is the same pairing
        check the file routes use — an unpaired sender is dropped silently and
        a paired sender at a drifted address must prove its identity first.
        """
        extra = intent.get("extra") if isinstance(intent.get("extra"), dict) else {}
        sender = intent.get("deviceId") or extra.get("from")
        mid = extra.get("id")
        body = extra.get("body")
        reply_to = extra.get("replyTo")
        created = extra.get("created")
        if not (isinstance(mid, str) and mid and isinstance(body, str) and body):
            return web.Response(status=400, text="receive intent failed")
        trusted, trust_detail = await _identify_peer(
            store, request, sender, ident=ident, device_port=device_port)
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

    async def _shell_intent(intent: dict, store, request: web.Request, *,
                            ident: dict, device_port: int = DEVICE_PORT) -> web.Response:
        """Remote command execution (rdShell, phase 1 = exec only).

        Trust gate matches the other rd* envelopes: an unpaired sender is
        refused before anything is spawned and nothing is recorded for it.
        rdShell is a **sensitive** route: a peer that has no shared secret and
        whose source address drifted is refused (`unknown-peer-secret`) instead
        of being self-healed by a self-reported fingerprint. The command runs in
        a worker thread so a slow child cannot stall the daemon's event loop.
        """
        extra = intent.get("extra") if isinstance(intent.get("extra"), dict) else {}
        sender = intent.get("deviceId") or extra.get("from")
        sid = extra.get("id")
        command = extra.get("command")
        if not (isinstance(sid, str) and sid and isinstance(command, str) and command):
            return web.Response(status=400, text="receive intent failed")
        trusted, trust_detail = await _identify_peer(
            store, request, sender, ident=ident, device_port=device_port,
            sensitive=True)
        if not trusted:
            return web.Response(status=403, text=trust_detail)
        # 身份通过 ≠ 授权通过：配对只代表「我认识它」，远程执行命令必须本机
        # 显式授予 exec（默认拒绝，见 config.capability_grants / flix trust）。
        if not store.has_grant(sender, "exec"):
            print(f"[shell] capability-not-granted fp={str(sender)[:8]} "
                  f"route=/intent", file=sys.stderr, flush=True)
            return web.Response(status=403,
                                text=capability_detail("exec", sender))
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
        # 与 exec 同一套，并且同样是敏感通道：无密钥的旧配对在地址漂移时必须
        # 带有效签名，否则 403（不再用 ping_v2 自报指纹自证）。
        trusted, trust_detail = await _identify_peer(
            store, request, sender, ident=ident, device_port=device_port,
            sensitive=True)
        if not trusted:
            return web.json_response(
                {"error": "source-mismatch", "detail": trust_detail},
                status=403)
        # PTY 与一次性 exec 同属 exec 能力：配对不够，必须本机显式授予。
        if not store.has_grant(sender, "exec"):
            print(f"[shell] capability-not-granted fp={str(sender)[:8]} "
                  f"route=/shell/pty", file=sys.stderr, flush=True)
            return web.json_response(
                {"error": "capability-not-granted",
                 "detail": capability_detail("exec", sender)}, status=403)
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
            for port in (stored_port, DEVICE_PORT, 18991, 8892, device_port):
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
                                  ports, extra: dict | None = None) -> None:
        """Pair a discovered peer after /ping_v2 shows it answering at `remote`.

        !! 这不是身份证明。指纹是**对方自己说的**：任何主机都能在 /ping_v2 里
        自报任意指纹。所以这里能证明的只是「那个地址上确实有机器应答，并且它
        自称是 device_id」。真正的信任前提是「来源在私有网段」这个网络条件
        （见 `_is_private_remote`），不是密码学身份。

        因此 autoPairLan 打开时，**同一网段里任何主机都能与我们配对**。这是明确
        的取舍，开关可以关掉（关掉就走需要 4 位配对码的人工流程，那才是真验证）。
        不要把这里的检查描述成「已验证身份」。

        ``extra`` 是 ask 请求里的扩展位：请求方若在里面放了自己生成的
        ``secret``（新客户端），我们只落库、不生成也不回显；官方客户端/旧客户端
        不带它，就如实停在「旧配对（无密钥）」。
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
        _accept_pair_secret(store, device_id, extra or {})
        publish("pairChanged", {"fingerprint": device_id, "action": "auto"})
        endpoint = await _resolve_peer(device_id, remote)
        if endpoint:
            ip, port = endpoint
            from .channel import post_intent
            intent = model.pair_intent(
                ident["fingerprint"], ident["fingerprint"],
                store.own_pair_key(), action=model.ACTION_CONFIRM_PAIR,
                accept=True)
            # 密钥已由发起方自己持有：确认报文里**不再**夹带 secret。
            with contextlib.suppress(Exception):
                await post_intent(ip, intent, port=port)
        print(f"[pair] auto-connected {device_id[:8]} at {remote}",
              file=sys.stderr, flush=True)

    async def _settle_pair_later(device_id: str, remote: str | None,
                                 extra: dict | None = None) -> None:
        """Deliver a late operator approval after the ask already returned.

        The official flow is asynchronous: the accepting side replies
        confirmPairDevice. Holding the phone's HTTP request past its 8 s
        timeout only produced "pair failed" while the operator was deciding.

        迟到的批准同样要保存发起方带来的共享密钥（``extra.secret``），否则
        「先回 301、稍后批准」这条路径上的 peer 会永远停在旧配对。同样**不回显**。
        """
        try:
            approved = await pair_gate.wait(device_id, pair_gate.timeout)
            if not approved:
                return
            store.add_pair(device_id, store.own_pair_key())
            if remote:
                _record_peer_ip(store, device_id, remote)
            _accept_pair_secret(store, device_id, extra or {})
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
                # 密钥由发起方自己生成并保存；确认报文里不再夹带 secret。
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
                # --- v2.8.0：局域网内零交互配对（用户决策 + 官方对齐） --------
                # 实测官方 Flix 收到 askPairDevice 时**不校验 verifyCode**
                # （带错码 9999 也回 {0: success}），它只校验 verifyDevice
                # 是不是自己。既然官方本来就把"同网段 + 你点得动我"当信任，
                # 我们也不再要求配对码：私有网段来源直接配对成功并回
                # {0: success}，与官方逐字一致。
                # 安全边界交给能力授权：这里只写 pair_devices，**不授予任何
                # 特权能力**；exec/screen/control 仍必须本机显式授予。
                if (device_id and remote and _is_private_remote(remote)
                        and store.auto_pair_lan_enabled()
                        and store.auto_connect_enabled(device_id)):
                    already = store.is_paired(device_id)
                    store.add_pair(device_id, own_key)
                    _record_peer_ip(store, device_id, remote)
                    accepted = _accept_pair_secret(store, device_id, extra)
                    if not already:
                        print(f"[pair] lan auto-paired {device_id[:8]} at "
                              f"{remote} (no code required; secret="
                              f"{accepted or 'none'})", file=sys.stderr,
                              flush=True)
                    publish("pairChanged", {"fingerprint": device_id,
                                            "action": intent.get("action")})
                    return web.Response(text="{0: success}")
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
                                (row[0] if row else 0, device_port),
                                extra))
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
                            (row[0] if row else 0, device_port),
                            extra))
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
                    _accept_pair_secret(store, device_id, extra)
                    publish("pairChanged", {"fingerprint": device_id,
                                            "action": intent.get("action")})
                    # 配对响应体永远不含密钥（见 _accept_pair_secret）。
                    return web.Response(text="{0: success}")
                if approved is False:
                    pair_gate.close(device_id)
                    publish("pairRejected", {"fingerprint": device_id,
                                             "reason": "not-approved"})
                    return web.Response(text="{301: pair Device Null}")
                asyncio.get_running_loop().create_task(
                    _settle_pair_later(device_id, remote, extra))
                return web.Response(text="{301: pair Device Null}")
            if isinstance(device_id, str) and device_id:
                store.add_pair(device_id, own_key)
                _record_peer_ip(store, device_id, remote)
                _accept_pair_secret(store, device_id, extra)
                publish("pairChanged", {"fingerprint": device_id,
                                        "action": intent.get("action")})
                # 成功响应体固定为 `{0: success}`：密钥由请求方生成并持有，
                # 明文信道里不再出现任何 64 hex 秘密。
                return web.Response(text="{0: success}")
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
            # 即使走 confirmPairDevice 这条确认路径，密钥也只接受**请求方带来**
            # 的那份（extra.secret）；我们不生成、不回显，来源按二维码/HTTP 如实分级。
            _accept_pair_secret(store, who, extra)
            publish("pairChanged", {"fingerprint": who, "action": "confirm"})
        return web.Response(text="{0: success}")

    async def _group_sync_intent(intent: dict, store, request: web.Request, *,
                                 ident: dict,
                                 device_port: int = DEVICE_PORT) -> web.Response:
        """Group metadata snapshot (v2C). Trust gate: the sender must be paired
        or already a member; anything else is dropped without touching state.
        Group sync is a **basic** channel: a paired legacy sender at a drifted
        address still heals like every other entry (only the sensitive rdShell /
        PTY routes demand a signature from a secret-less peer)."""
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
        trusted, trust_detail = await _identify_peer(
            store, request, sender, ident=ident, device_port=device_port)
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
        # v2.9.0 G1: match on `resource_id` **or** the bubble id.
        #
        # Official 2.4.0+127 broke the old invariant "meta.resourceId ==
        # bubble.id" (reverse/protocol.md §9): the /bubble it sends carries
        # bubble.id=57d3… and meta.resourceId=faec…, and `/file` puts **the
        # bubble id** in share_id. Looking the row up by resource_id alone made
        # every official → flix-cli transfer answer 404 "Route not found", which
        # the official queue reports as "send failed" (measured 3/3 in
        # docs/interop-v2.9-baseline.md §4.5). Both columns are receiver-side
        # facts from a bubble we already stored, so widening the lookup cannot
        # introduce a row that did not exist.
        row = store.con.execute(
            "SELECT f.id, f.name, f.size, f.path, b.from_device,"
            " f.waiting_for_accept, f.resource_id"
            " FROM file_contents f JOIN bubble_entities b ON b.id=f.id "
            "WHERE f.resource_id=? OR f.id=?"
            " ORDER BY (f.resource_id=?) DESC LIMIT 1",
            (rid, rid, rid)).fetchone()
        if not row:
            return web.Response(status=404, text="Route not found")
        file_id, expected_name, declared, existing_path, sender, waiting, \
            stored_rid = row
        # 与 /bubble、/intent 用同一个入口校验：rid 记录存在（上面 404 已保证）
        # + sender 已配对 + 签名有效（新配对）或来源地址一致/自愈（老配对）。
        # 注意 /file 是流式上传，签名用空 body 摘要（见 `_body_digest_for`）。
        trusted, trust_detail = await _identify_peer(
            store, request, str(sender),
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
            "UPDATE file_contents SET path=?, progress=1.0, waiting_for_accept=0"
            " WHERE id=?",
            (dest, file_id))
        store.con.commit()
        publish("fileReceived", {"resourceId": rid, "name": expected_name,
                                 "size": declared, "received": got, "path": dest})
        return web.Response(text="ok")

    async def group_command_post(request: web.Request) -> web.Response:
        # LAN group sync channel [RT 2026-10-21]: "join group" UI sends
        # {"action":"resolve","code":"<4-digit group number>"} to EVERY online
        # device; the group owner answers with the group info, others 404
        # {"error":"找不到群组"} (verbatim official error shape).
        #
        # 安全（2026-11-30 红队 H）：这个入口没有验签，而 4 位群号只有 10^4
        # 种，枚举一遍就知道哪些群存在。所以未验签的调用只回群名与人数，
        # **不吐成员 fingerprint** —— 指纹是身份锚点，拿到它就能在别处冒充。
        # 已配对且签名通过的调用仍然拿到完整成员表（群同步需要）。
        try:
            payload = await request.json()
        except Exception:
            payload = None
        action = payload.get("action") if isinstance(payload, dict) else None
        if action == "resolve":
            return await _group_resolve(
                store, request, payload.get("code") if isinstance(payload, dict) else None,
                ident=ident, device_port=device_port)
        return web.Response(status=404, text='{"error":"找不到群组"}',
                            content_type="application/json")

    def _media_unknown_source(request: web.Request, reason: str) -> web.Response:
        """媒体入口的统一拒绝：身份未证明时**不**采用请求体里的 from。

        日志与响应只写「未知设备（来源 <ip>）」+ 机器可诊断的 reason，
        否则攻击者自报的名字就会被当成受害者身份展示。
        """
        print(f"[media] unknown-source 未知设备（来源 "
              f"{request.remote or '?'}） reason={reason}",
              file=sys.stderr, flush=True)
        return web.json_response(
            {"ok": False, "error": "unknown-source",
             "detail": f"unknown-source: 未知设备（来源 "
                       f"{request.remote or '?'}） reason={reason}"},
            status=403)

    async def media_session_post(request: web.Request) -> web.Response:
        if media_manager is None:
            return web.json_response({"ok": False, "error": "media-disabled"}, status=503)
        try:
            body = await request.json()
            action = body.get("action")
            peer = str(body.get("from") or "")
            if action == "request":
                # 身份先于一切：必须过 _identify_peer（有密钥的 peer 要验签）。
                # 旧实现只比来源 IP，攻击者占住受害者旧地址就能冒名发起屏幕共享。
                trusted, trust_detail = await _identify_peer(
                    store, request, peer, ident=ident, device_port=device_port,
                    sensitive=True)
                if not trusted:
                    reason = (trust_detail or "").split(":", 1)[0].strip() or "untrusted"
                    return _media_unknown_source(request, reason)
                # 屏幕共享/远程控制不做 legacy 降级：没有共享密钥的旧配对无法证明
                # 身份，而「IP 一致」在这条攻击面前不是身份依据（DHCP 复用/ARP）。
                if not secure_channel.peer_secret(peer):
                    return _media_unknown_source(
                        request, secure_channel.UNKNOWN_PEER_SECRET)
                capabilities = body.get("capabilities") or ["view"]
                # 能力层：view/audio 要 screen，control 要 control；默认全拒。
                # media_manager.request 里还会再查一次（撤销授权立刻生效）。
                session = media_manager.request(peer, capabilities,
                                                incoming=True,
                                                call_id=str(body.get("callId") or "") or None,
                                                source_ip=request.remote,
                                                peer_public_key=str(body.get("publicKey") or ""))
                return web.json_response({"ok": True, "action": "requested", "session": session})
            if action == "decision":
                call_id = str(body.get("callId") or "")
                current = media_manager.require(call_id)
                sender = str(body.get("from") or "")
                # decision 同样先验签（旧实现只有来源 IP 比较，等于没有身份）。
                trusted, trust_detail = await _identify_peer(
                    store, request, sender, ident=ident, device_port=device_port,
                    sensitive=True)
                if not trusted:
                    reason = (trust_detail or "").split(":", 1)[0].strip() or "untrusted"
                    return _media_unknown_source(request, reason)
                if not secure_channel.peer_secret(sender):
                    return _media_unknown_source(
                        request, secure_channel.UNKNOWN_PEER_SECRET)
                expected_sender = current.initiator if current.receiver == ident.get("fingerprint") else current.receiver
                if sender != expected_sender:
                    raise SessionError("decision-sender-mismatch",
                                       "decision sender is not this session's peer")
                # 签名已经证明身份；来源 IP 只作为附加信号（对端地址可能刚被
                # 签名自愈成新地址，这里比的是自愈后的路由缓存）。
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
        except SessionError as exc:
            # SessionError 是 ValueError 的子类：必须先接住，否则 capability /
            # source-mismatch 这些安全错误会被当成 400 bad-json 吞掉。
            return web.json_response({"ok": False, "error": exc.kind,
                                      "detail": exc.detail}, status=403)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            return web.json_response({"ok": False, "error": "bad-json", "detail": str(exc)}, status=400)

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
        except SessionError as exc:
            # SessionError 是 ValueError 的子类：必须先接住，否则 capability /
            # source-mismatch 这些安全错误会被当成 400 bad-json 吞掉。
            return web.json_response({"ok": False, "error": exc.kind,
                                      "detail": exc.detail}, status=403)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            return web.json_response({"ok": False, "error": "bad-json", "detail": str(exc)}, status=400)

    async def challenge_post(request: web.Request) -> web.Response:
        """HMAC challenge：发现层「找到地址」之后，用它证明对端确实持有密钥。

        与 ``/ping_v2`` 的区别：``/ping_v2`` 是**自报**身份（谁都能说），这里是
        密码学证明。只有带有效签名头的请求才会 200；老版本没有这条路由（404），
        调用方按「旧设备」降级，不据此拒绝地址。
        """
        sender = secure_channel.header_value(request.headers,
                                             secure_channel.HEADER_FP)
        secret = secure_channel.peer_secret(sender)
        if not secret:
            return web.json_response(
                {"ok": False, "error": secure_channel.UNKNOWN_PEER_SECRET,
                 "detail": f"no shared secret for {sender or '<no fingerprint>'}"},
                status=403)
        state, detail = secure_channel.verify_headers(
            secret, request.headers, method=request.method, path=request.path,
            digest=secure_channel.EMPTY_BODY_SHA256, sender=sender)
        if state != secure_channel.OK:
            return web.json_response({"ok": False, "error": state,
                                      "detail": detail}, status=403)
        return web.json_response({"ok": True,
                                  "fingerprint": ident.get("fingerprint", "")})

    async def heartbeat_post(request: web.Request) -> web.Response:
        """Official liveness probe (v2.4.0+127): `200 I'm living` (verbatim).

        Baseline §2.1 #13: the official client/tools POST /heartbeat and read
        the body. v2.8.1 answered `404 Route not found`, i.e. "this peer is
        offline" to anything that asks. No identity is claimed here: a liveness
        ping must not require pairing, and it stores nothing.
        """
        return web.Response(text="I'm living")

    async def dir_manifest_post(request: web.Request) -> web.Response:
        """Directory-level transfer manifest (official 2.4.0+127).

        Only one wire fact is captured verbatim (baseline §2.1 #12): without a
        share_id the official answers ``400 share_id required``. The response
        shape for a **valid** share_id was never captured — folder transfer is
        a new official capability and we have no sample — so this route is
        deliberately best-effort and documented as unverified in
        docs/interop-v2.9.md: it never claims protocol support, it only lets a
        caller discover that we understand the missing-parameter contract
        instead of a 404. Unknown ids keep the plain 404 shape.
        """
        try:
            payload = await request.json()
        except Exception:
            payload = None
        share_id = ""
        if isinstance(payload, dict):
            share_id = str(payload.get("share_id") or payload.get("shareId")
                           or "")
        share_id = share_id or str(request.query.get("share_id", "") or "")
        if not share_id:
            return web.Response(status=400, text="share_id required")
        row = store.con.execute(
            "SELECT f.name, f.size, f.path FROM file_contents f"
            " WHERE f.resource_id=? OR f.id=?", (share_id, share_id)).fetchone()
        if not row:
            return web.Response(status=404, text="Route not found")
        name, size, path = row
        return web.json_response({"share_id": share_id, "files": [
            {"name": name, "size": _to_int(size), "received": bool(path)}]})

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
        # 诊断日志会被人贴到 Issue 里、也会留在磁盘上：URL 里的凭据（网关令牌、
        # 发送页 PIN、请求签名）必须打码。红队实测旧实现把 `?token=<网关令牌>`
        # 整条写进 wire_capture.log，令牌因此进了日志/浏览器历史。
        raw_qs = _redact_query(request.path_qs)
        rec = (f"[{_t.strftime('%H:%M:%S')}] {request.method} {raw_qs}\n"
               f"headers={_redact_headers(request.headers)}\n"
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
    # 发现层的 HMAC challenge：只用来证明「这个地址上的对端确实持有配对密钥」。
    # 老版本没有这条路由，调用方按 404 降级（旧设备只允许基础通道）。
    app.router.add_post("/rd/v1/challenge", challenge_post)
    if media_manager is not None:
        app.router.add_post("/webrtc/v1/session", media_session_post)
        app.router.add_post("/webrtc/v1/signal", media_signal_post)
    if signal_hub is not None:
        from .webrtc import make_signal_app
        app.add_subapp("/webrtc", make_signal_app(signal_hub))
    app.router.add_post("/group/v1/command", group_command_post)
    app.router.add_post("/bubble", bubble_post)
    app.router.add_post("/intent", intent_post)
    # v2.9.0：官方 2.4.0+127 的两条新路由（baseline §2.1 #12/#13）。
    app.router.add_post("/heartbeat", heartbeat_post)
    app.router.add_post("/dir_manifest", dir_manifest_post)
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
