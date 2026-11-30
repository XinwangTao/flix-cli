"""Peer device channel client (HTTP on TCP 8891).

Confirmed routes on the official client: /intent (POST, TransIntent JSON),
/bubble (POST, bubble JSON -> 200 "received bubble"), /upload, /download/<id>,
/file. Response/error strings are part of the protocol: 404 "Route not found",
/intent parse failure 500 "receive intent failed".
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

import aiohttp

from . import DEVICE_PORT, model
from . import secure_channel
from .model import dumps


class PeerError(Exception):
    def __init__(self, kind: str, detail: str = ""):
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail


def _signed_headers(ip: str, port: int, method: str, path: str,
                    body: bytes | str | None, base: dict | None = None,
                    peer_fp: str = "") -> dict:
    """合上 HMAC 签名头；该 peer 没有共享密钥时保持原样（旧路径）。

    ``peer_fp`` 是收件人指纹（载荷里已知时优先）：地址漂移的现场「地址 -> 指纹」
    缓存恰恰是错的，只按地址反查会签不出来。

    签名层自己承担「查不到密钥 / 算不出来」的所有异常：一条发不出去的签名头
    不应该让消息本身失败 —— 对端会按旧配对处理它。
    """
    headers = dict(base or {})
    with_headers = secure_channel.outbound_headers(ip, port, method, path, body,
                                                   peer_fp=peer_fp)
    headers.update(with_headers)
    return headers


def _error_detail(status: int, text: str) -> str:
    """Render a peer error body, preferring the JSON handshake used by rdShell.

    A current peer answers `{"error": ..., "detail": ...}`; an older one answers
    the bare aiohttp page, which carries no reason at all — keep both readable
    and add a hint only for the useless case.
    """
    body = (text or "").strip()
    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    if isinstance(payload, dict) and (payload.get("error") or payload.get("detail")):
        return f"HTTP {status} {payload.get('error') or 'error'}: " \
               f"{payload.get('detail') or ''}".rstrip()
    if status == 500 and "Internal Server Error" in body:
        return (f"HTTP 500 (peer crashed running the command, no detail; "
                f"restart or update the peer build to get one)")
    return f"HTTP {status} {body}"


async def post_bubble(ip: str, bubble: dict, port: int = DEVICE_PORT,
                      timeout: float = 8.0) -> str:
    """Send a bubble; returns the response text ('received bubble')."""
    url = f"http://{ip}:{port}/bubble"
    body = dumps(bubble)
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(url, data=body,
                              headers=_signed_headers(ip, port, "POST", "/bubble",
                                                      body,
                                                      {"Content-Type":
                                                       "application/json"},
                                                      peer_fp=str(bubble.get("to") or "")),
                              timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                text = (await r.text()).strip()
                if r.status != 200:
                    raise PeerError("rejected", f"HTTP {r.status} {text}")
                return text
    except asyncio.TimeoutError:
        raise PeerError("timeout", url)
    except aiohttp.ClientError as e:
        raise PeerError("unreachable", f"{url}: {e}")


async def post_intent(ip: str, intent: dict, port: int = DEVICE_PORT,
                      timeout: float = 8.0) -> str:
    """Send a TransIntent; official success body is the literal `{0: success}`."""
    url = f"http://{ip}:{port}/intent"
    body = dumps(intent)
    extra = intent.get("extra")
    peer_fp = str((extra or {}).get("to") or "") if isinstance(extra, dict) else ""
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(url, data=body,
                              headers=_signed_headers(ip, port, "POST", "/intent",
                                                      body,
                                                      {"Content-Type":
                                                       "application/json"},
                                                      peer_fp=peer_fp),
                              timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                text = await r.text()
                if r.status != 200:
                    raise PeerError("rejected", f"HTTP {r.status} {text.strip()}")
                return text.strip()
    except asyncio.TimeoutError:
        raise PeerError("timeout", url)
    except aiohttp.ClientError as e:
        raise PeerError("unreachable", f"{url}: {e}")


async def get_json(url: str, timeout: float = 5.0) -> Any:
    async with aiohttp.ClientSession() as s:
        async with s.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            return json.loads(await r.text())


async def ping_v2(ip: str, ident: dict, port: int = DEVICE_PORT,
                  device_port: int = DEVICE_PORT, timeout: float = 6.0,
                  from_: str = "manual") -> dict:
    """Manual-add handshake: POST /ping_v2, return the peer's deviceModal.

    Official semantics [RT 2026-10-21]: the peer answers 200 text/plain with
    its own deviceModal double-encoded; an invalid body gets 400 "Bad Request".
    """
    url = f"http://{ip}:{port}/ping_v2"
    body = dumps(model.ping_v2_body(ident, device_port, from_=from_))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(url, data=body,
                              headers={"Content-Type":
                                       "application/json; charset=UTF-8"},
                              timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                text = await r.text()
                if r.status == 400:
                    raise PeerError("bad_request", text.strip())
                if r.status != 200:
                    raise PeerError("rejected", f"HTTP {r.status} {text.strip()}")
                return model.parse_ping_v2_response(text)
    except asyncio.TimeoutError:
        raise PeerError("timeout", url)
    except aiohttp.ClientError as e:
        raise PeerError("unreachable", f"{url}: {e}")


# The peer may have nobody at the screen: a backgrounded ask is answered from
# a notification (Android budget 25s), so the default has to outlive that.
# A peer that rejects outright still answers in milliseconds.
PAIR_TIMEOUT = 32.0


async def pair_device(ip: str, my_fp: str, peer_fp: str, peer_code: str,
                      port: int = DEVICE_PORT, timeout: float = PAIR_TIMEOUT,
                      action: str = model.ACTION_ASK_PAIR,
                      auto: bool = False) -> tuple[int, str]:
    """Pairing handshake over /intent. Returns (code, message); 0 = success.

    Official replies are Dart map toString (`{0: success}`,
    `{301: pair Device Null}`, `{302: device not match ...}`).

    **谁生成谁保存**：请求方生成 256-bit 共享密钥，放进 ``extra.secret``，接受方
    只落库、**绝不在响应体里回显**（无 TLS 时回显等于把密钥广播给同网段）。
    所以这里生成的密钥无论对端新旧都先在本地存好 —— 旧对端若能回显密钥（兼容
    路径），以对端那份为准并记为弱来源 ``http``；新对端不回显，双方各自持有同一份。

    官方客户端不读 ``extra.secret``/``rdSecret``，仍照旧回复 ``{0: success}``。
    """
    url = f"http://{ip}:{port}/intent"
    secret = secure_channel.peer_secret(peer_fp) or secure_channel.new_secret()
    request = model.pair_intent(my_fp, peer_fp, peer_code, action=action,
                                auto=auto)
    extra = request.get("extra")
    if isinstance(extra, dict):
        extra[secure_channel.PAIR_EXTRA_WANT_SECRET] = True
        # 新协议：请求方生成、随配对报文送出；旧对端忽略这个未知键。
        extra[secure_channel.PAIR_EXTRA_SECRET] = secret
    body = dumps(request)
    try:
        # 优化：先落本地。配对是异步的（301 + 稍后 confirmPairDevice），如果只在
        # code==0 时保存，「先回 301、后确认」这条路径上的密钥就会丢。
        secure_channel.remember_peer_secret(peer_fp, secret)
        # 配对是信任的**建立**过程：此时还没有共享密钥可签，所以不带签名头。
        # 已有密钥的 re-pair 同样走这里，签名与否都不影响握手。
        async with aiohttp.ClientSession() as s:
            async with s.post(url, data=body,
                              headers={"Content-Type": "application/json"},
                              timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                text = await r.text()
                if r.status != 200:
                    raise PeerError("rejected", f"HTTP {r.status} {text.strip()}")
                # 兼容旧对端：v2.7.1 会把密钥回显在响应体/头里。能收，但来源
                # 已经过明文信道，按弱来源记（remember_peer_secret 默认 http）。
                body_secret = secure_channel.extract_secret(text, r.headers)
                if body_secret:
                    secure_channel.remember_peer_secret(peer_fp, body_secret)
                return model.parse_intent_reply(text)
    except asyncio.TimeoutError:
        raise PeerError("timeout", url)
    except aiohttp.ClientError as e:
        raise PeerError("unreachable", f"{url}: {e}")


async def verify_peer_signature(ip: str, peer_fp: str, port: int = DEVICE_PORT,
                                timeout: float = 2.0) -> bool | None:
    """HMAC challenge：``POST /rd/v1/challenge``（空 body + 签名头）。

    返回 True=对端用共享密钥证明了身份；False=对端有这条路由但签名不对（冒充）；
    None=没有该 peer 的密钥，或对端是老版本（404，没有挑战路由）——两种都只能
    按旧配对降级，不能当作「已证明」。
    """
    if not secure_channel.peer_secret(peer_fp):
        return None
    url = f"http://{ip}:{port}/rd/v1/challenge"
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(
                    url, data=b"",
                    headers=_signed_headers(ip, port, "POST",
                                            "/rd/v1/challenge", b"",
                                            {"Content-Type": "application/json"},
                                            peer_fp=peer_fp),
                    timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                if r.status == 200:
                    return True
                if r.status == 404:
                    return None
                return False
    except (asyncio.TimeoutError, aiohttp.ClientError):
        return False


async def post_json(ip: str, path: str, payload: dict, port: int = DEVICE_PORT,
                    timeout: float = 6.0) -> dict:
    """Generic JSON POST to a device channel endpoint; returns parsed JSON."""
    url = f"http://{ip}:{port}{path}"
    body = dumps(payload)
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(url, data=body,
                              headers=_signed_headers(ip, port, "POST", path, body,
                                                      {"Content-Type":
                                                       "application/json"}),
                              timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                text = await r.text()
                if r.status != 200:
                    raise PeerError("rejected", _error_detail(r.status, text))
                try:
                    return json.loads(text)
                except ValueError:
                    return {"raw": text}
    except asyncio.TimeoutError:
        raise PeerError("timeout", url)
    except aiohttp.ClientError as e:
        raise PeerError("unreachable", f"{url}: {e}")
