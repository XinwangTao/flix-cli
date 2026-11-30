"""File transfer over the confirmed wire.

Sender: POST /bubble (type=3, content={state:2, meta:{...resourceId}, ...})
        then POST /file?share_id=<resourceId>&file_name=<name> with the raw
        file body (chunked octet-stream) to the same peer.
Receiver: /file handler writes the body into the save directory, only when a
pending file bubble with that resourceId exists (protocol.md §8).

Both behaviors are verbatim from official captures (capbig.pcapng 2026-10-21).
"""
from __future__ import annotations

import asyncio
import mimetypes
import os
import uuid

import aiohttp

from . import DEVICE_PORT
from .channel import PeerError, _signed_headers
from .model import dumps, file_bubble


def guess_mime(path: str) -> str:
    return mimetypes.guess_type(path)[0] or "application/octet-stream"


async def send_file(ip: str, path: str, *, from_fp: str, to_fp: str,
                    port: int = DEVICE_PORT, timeout: float = 600.0) -> dict:
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        return {"ok": False, "error": "not-found", "detail": path}
    size = os.path.getsize(path)
    name = os.path.basename(path)
    # Official uses the SAME uuid for bubble id and meta.resourceId — the
    # receiver looks the bubble up by share_id directly [RT log
    # "_receiveFile shareId=... bubble = null ... should not null"].
    resource_id = str(uuid.uuid4())
    bubble = file_bubble(from_fp, to_fp, resource_id=resource_id, name=name,
                         mime_type=guess_mime(path), size=size)
    bubble["id"] = resource_id
    # 署名必须覆盖**实际发送的字节**：`model.dumps` 返回的就是 utf-8 bytes，
    # data 与签名用同一份对象；不要先转回 str 再让 aiohttp 自己编码，否则签名
    # 摘要可能与线上请求体不一致。
    body = dumps(bubble)
    url = f"http://{ip}:{port}/bubble"
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(url, data=body,
                              headers=_signed_headers(
                                  ip, port, "POST", "/bubble", body,
                                  {"Content-Type": "application/json"},
                                  peer_fp=to_fp),
                              timeout=aiohttp.ClientTimeout(total=30)) as r:
                reply = (await r.text()).strip()
                if r.status != 200:
                    return {"ok": False, "error": "rejected",
                            "detail": f"HTTP {r.status} {reply}"}
            async with aiohttp.ClientSession() as s:
                # 规范串里的 path 用服务端验签的那个值：`request.path`
                # （**不含 query**，见 server `_identify_peer` / `_body_digest_for`）。
                # `/file` 是流式上传，两端约定 body 摘要 = EMPTY_BODY_SHA256，
                # 所以既不能把 query 拼进签名 path，也不需要把整个文件读进内存
                # 算摘要；URL 的查询串由 aiohttp 拼到请求行，服务端 request.path
                # 仍然是 "/file"。
                async with s.post(
                        f"http://{ip}:{port}/file",
                        params={"share_id": resource_id, "file_name": name},
                        data=ChunkedFile(path),
                        headers=_signed_headers(
                            ip, port, "POST", "/file", b"",
                            {"Content-Type": "application/octet-stream"},
                            peer_fp=to_fp),
                        timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                    if r.status != 200:
                        detail = (await r.text()).strip()[:180]
                        return {"ok": False, "error": "upload-failed",
                                "detail": f"HTTP {r.status} {detail}"}
        return {"ok": True, "id": bubble["id"], "resourceId": resource_id,
                "name": name, "size": size, "to": to_fp}
    except asyncio.TimeoutError:
        return {"ok": False, "error": "timeout"}
    except (aiohttp.ClientError, OSError) as e:
        return {"ok": False, "error": "unreachable", "detail": str(e)[:140]}


class ChunkedFile:
    """async-iterable file reader for aiohttp chunked upload."""

    def __init__(self, path: str, chunk_size: int = 256 * 1024):
        self.path = path
        self.chunk_size = chunk_size

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        f = await asyncio.to_thread(open, self.path, "rb")
        try:
            while True:
                chunk = await asyncio.to_thread(f.read, self.chunk_size)
                if not chunk:
                    break
                yield chunk
        finally:
            await asyncio.to_thread(f.close)
