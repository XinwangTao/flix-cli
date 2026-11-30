"""共享密钥 + HMAC 请求签名：把「身份」从自报 fingerprint 换成密码学证明。

## 为什么需要它

旧模型里，来源 IP 与 ``persistence_devices.ip`` 不一致时，服务端会回调来源主机
的 ``/ping_v2``，只要对方**自报**的 fingerprint 等于 sender 就改写地址并放行。
可是 fingerprint 在 announce / ``/ping_v2`` 上本来就是公开的 —— 同一网段里知道
它的人就能冒充。那是「信任自报身份」，不是鉴权。

现在：配对成功时双方交换 32 字节（64 hex）共享密钥，之后每个请求带
``X-Rd-Fp`` / ``X-Rd-Ts`` / ``X-Rd-Nonce`` / ``X-Rd-Sig``。**验签通过才算这个
peer**；地址漂移也只有验签成功才写回路由缓存，不再反连 ``/ping_v2`` 自证。

## 线上格式（与 Android 端逐字一致，改这里必须两端同改）

规范串（UTF-8，``\\n`` 分隔，最后一行不带换行）::

    f"{ts}\\n{nonce}\\n{method}\\n{path}\\n{sha256(body).hexdigest()}\\n{fp}"

* ``ts``      unix 秒（十进制字符串），服务端要求 ``|now - ts| <= 300``；
* ``nonce``   ``secrets.token_hex(16)`` 之类的随机十六进制，≥16 个字符；
* ``method``  大写的 HTTP 方法（``POST`` / ``GET``）；
* ``path``    **不含 query** 的路径（aiohttp ``request.path``）；
* ``body``    请求体原始字节；``/file`` 是流式上传，读不了正文，两端一律用
              空 body 的摘要（见 :data:`EMPTY_BODY_SHA256`）；
* ``fp``      发送方**自己的** fingerprint（= ``X-Rd-Fp``）；
* ``sig``     ``hmac_sha256(secret, canonical).hexdigest()``，小写。

``secret`` 是 64 个 ASCII 十六进制字符，**直接当 HMAC 密钥字节用**，不做 hex 解码。

## 兼容

没有密钥的老配对（``pair_secrets`` 里没记录）只走「配对 + 来源地址一致」的旧
路径，且**敏感通道**（rdShell / PTY）在地址漂移时必须签名，否则 403
``unknown-peer-secret``。纯标准库实现（hmac/hashlib/secrets/time），无新依赖。
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from collections import OrderedDict
from typing import Any, Mapping

# --- 协议常量（两端逐字一致） ------------------------------------------------
SECRET_BYTES = 32
"""共享密钥长度：``secrets.token_hex(32)`` -> 64 个十六进制字符。"""

TIMESTAMP_WINDOW_S = 300
"""时间窗：客户端与服务端时钟最多差 5 分钟。"""

NONCE_MIN_CHARS = 16
"""nonce 最少字符数（16 字节随机 -> 32 个十六进制字符）。"""

HEADER_FP = "X-Rd-Fp"
HEADER_TS = "X-Rd-Ts"
HEADER_NONCE = "X-Rd-Nonce"
HEADER_SIG = "X-Rd-Sig"
# 配对请求里的协商位：请求方要一份共享密钥（我们的扩展，官方客户端会忽略未知
# 的 extra 键，所以老客户端拿到的成功响应体仍是逐字的 `{0: success}`）。
PAIR_EXTRA_WANT_SECRET = "rdSecret"
PAIR_EXTRA_SECRET = "secret"

# 验签结论。detail 直接进 403 响应体，现场排障靠它区分「没带签名」和「签名错」。
OK = "ok"
MISSING_SIGNATURE = "missing-signature"
BAD_SIGNATURE = "bad-signature"
EXPIRED_TIMESTAMP = "expired-timestamp"
REPLAYED_NONCE = "replayed-nonce"
FINGERPRINT_MISMATCH = "fingerprint-mismatch"
UNKNOWN_PEER_SECRET = "unknown-peer-secret"

EMPTY_BODY_SHA256 = hashlib.sha256(b"").hexdigest()
"""``/file``（流式上传）与无正文请求使用的 body 摘要常量。"""

_SECRET_RE = re.compile(r"^[0-9a-fA-F]{64}$")
# 配对成功响应体里的 secret（Dart map toString 追加键：`{0: success, secret: ...}`）。
_SECRET_IN_BODY_RE = re.compile(r"secret\s*[:=]\s*([0-9a-fA-F]{64})")


# --- 密钥 --------------------------------------------------------------------
def new_secret() -> str:
    """生成一份新的 256-bit 共享密钥（64 个十六进制字符）。"""
    return secrets.token_hex(SECRET_BYTES)


def is_secret(value: Any) -> bool:
    """看起来是不是一份共享密钥（64 个十六进制字符）。"""
    return isinstance(value, str) and bool(_SECRET_RE.match(value.strip()))


# --- 规范串与签名 -------------------------------------------------------------
def body_digest(body: bytes | str | None) -> str:
    """body 的 sha256 十六进制摘要；``None``/空 视作空 body。"""
    if body is None:
        return EMPTY_BODY_SHA256
    if isinstance(body, str):
        body = body.encode("utf-8")
    return hashlib.sha256(body).hexdigest()


def canonical_string(ts: int | str, nonce: str, method: str, path: str,
                     digest: str, fingerprint: str) -> str:
    """签名/验签共用的规范串（两端逐字一致，见模块文档）。"""
    return (f"{int(ts)}\n{nonce}\n{str(method).upper()}\n{path}\n"
            f"{digest}\n{fingerprint}")


def sign(secret: str, canonical: str) -> str:
    """``hmac_sha256(secret, canonical)`` 的小写十六进制；secret 按 ASCII 字节用。"""
    return hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"),
                    hashlib.sha256).hexdigest()


def verify(secret: str, canonical: str, signature: str) -> bool:
    """常量时间比较签名；任何异常都算失败（不抛给请求处理链路）。"""
    if not secret or not signature:
        return False
    try:
        expected = sign(secret, canonical)
    except (UnicodeError, ValueError):
        return False
    return hmac.compare_digest(expected, str(signature).strip().lower())


def signature_headers(secret: str, *, method: str, path: str,
                      body: bytes | str | None = b"",
                      fingerprint: str, nonce: str | None = None,
                      ts: int | None = None) -> dict[str, str]:
    """给一个出站请求生成四个签名头（调用方把它合进 headers 即可）。"""
    stamp = int(time.time()) if ts is None else int(ts)
    value = nonce or secrets.token_hex(16)
    canonical = canonical_string(stamp, value, method, path,
                                 body_digest(body), fingerprint)
    return {
        HEADER_FP: fingerprint,
        HEADER_TS: str(stamp),
        HEADER_NONCE: value,
        HEADER_SIG: sign(secret, canonical),
    }


# --- 重放防护 ----------------------------------------------------------------
class NonceCache:
    """进程内 nonce 去重：**按 peer 分桶 + 时间高水位**，桶与桶互不影响。

    只在签名**验证通过之后**才记 nonce：先记会让攻击者用垃圾签名把合法请求的
    nonce 烧掉（拒绝服务）。

    为什么不是一个大 LRU（v2.7.1 前是 capacity=20000 的全局表）：那让任意一个
    已配对 peer 能靠灌请求把别人的 nonce 挤掉，于是在 300 秒窗口内被挤掉的请求
    可以重放。分桶后每个 peer 的有界状态只淘汰它自己的记录，谁也影响不了谁。

    每个 peer 保留两种状态：
      * ``high``  已接受过的最大时间戳 —— 明显倒退的请求直接判重放；
      * ``seen``  该 peer 近期的 nonce 集合（有界 LRU，默认 4096 条/peer；
                  300 秒窗口内一个正常 peer 不可能发到 4096 条签名请求）。
    """

    def __init__(self, capacity_per_peer: int = 4096, max_peers: int = 512):
        self.capacity_per_peer = max(64, int(capacity_per_peer))
        self.max_peers = max(8, int(max_peers))
        self._peers: OrderedDict[str, tuple[int, OrderedDict[str, float]]] = \
            OrderedDict()

    def _bucket(self, fingerprint: str) -> tuple[int, OrderedDict[str, float]]:
        key = str(fingerprint or "")
        bucket = self._peers.get(key)
        if bucket is None:
            bucket = (0, OrderedDict())
            self._peers[key] = bucket
            while len(self._peers) > self.max_peers:
                self._peers.popitem(last=False)
        else:
            self._peers.move_to_end(key)
        return bucket

    def check_and_store(self, fingerprint: str, nonce: str,
                        stamp: int | float | None = None) -> bool:
        """非重放则记下并返回 True；重复 / 时间倒退返回 False。

        ``stamp`` 是可选的签名时间戳：给了就顺带维护时间高水位，明显早于已见过
        最大时间戳的请求（超过窗口）即便 nonce 没重复也算重放。
        """
        if not str(nonce or ""):
            return False
        high, seen = self._bucket(fingerprint)
        if stamp is not None:
            try:
                value = int(stamp)
            except (TypeError, ValueError):
                value = None
            if value is not None:
                if high and value < high - TIMESTAMP_WINDOW_S:
                    return False
                if value > high:
                    self._peers[str(fingerprint or "")] = (value, seen)
                    high = value
        key = str(nonce)
        if key in seen:
            seen.move_to_end(key)
            return False
        seen[key] = time.monotonic()
        while len(seen) > self.capacity_per_peer:
            seen.popitem(last=False)
        return True

    def clear(self) -> None:
        self._peers.clear()

    def __len__(self) -> int:  # 便于诊断/测试：总记录数
        return sum(len(seen) for _high, seen in self._peers.values())

    def peers(self) -> int:  # 便于诊断/测试：分桶数
        return len(self._peers)


NONCES = NonceCache()
"""进程级 nonce 缓存：HTTP 服务与 CLI 共用一份即可（CLI 每条命令重新起进程）。"""


# --- 请求头读取（aiohttp CIMultiDict 与普通 dict 都能用） ---------------------
def _header(headers: Mapping[str, str], name: str) -> str:
    if headers is None:
        return ""
    try:
        value = headers.get(name)
    except (AttributeError, TypeError):
        value = None
    if value is not None:
        return str(value).strip()
    lowered = name.lower()
    for key, item in dict(headers).items():
        if str(key).lower() == lowered:
            return str(item).strip()
    return ""


# 公开别名：server 的 challenge 路由要读 X-Rd-Fp（大小写不敏感）。
header_value = _header


def verify_headers(secret: str, headers: Mapping[str, str], *, method: str,
                   path: str, digest: str, sender: str,
                   now: float | None = None) -> tuple[str, str]:
    """校验一次入站请求的签名头，返回 ``(结论, 可诊断 detail)``。

    结论为 :data:`OK` 时 detail 为空；否则 detail 说明是哪一环失败，直接放进
    403 响应体。
    """
    fingerprint = _header(headers, HEADER_FP)
    stamp_raw = _header(headers, HEADER_TS)
    nonce = _header(headers, HEADER_NONCE)
    signature = _header(headers, HEADER_SIG)
    if not (fingerprint and stamp_raw and nonce and signature):
        missing = [n for n, v in ((HEADER_FP, fingerprint), (HEADER_TS, stamp_raw),
                                  (HEADER_NONCE, nonce), (HEADER_SIG, signature))
                   if not v]
        return MISSING_SIGNATURE, (f"missing signature header(s) "
                                   f"{','.join(missing)}; peer must sign the "
                                   f"request with the paired secret")
    if fingerprint != sender:
        return FINGERPRINT_MISMATCH, (f"{HEADER_FP}={fingerprint} does not match "
                                      f"sender={sender}")
    try:
        stamp = int(stamp_raw)
    except (TypeError, ValueError):
        return EXPIRED_TIMESTAMP, f"{HEADER_TS}={stamp_raw!r} is not a unix second"
    current = time.time() if now is None else float(now)
    if abs(current - stamp) > TIMESTAMP_WINDOW_S:
        return EXPIRED_TIMESTAMP, (f"{HEADER_TS}={stamp} is outside the "
                                   f"{TIMESTAMP_WINDOW_S}s window (now="
                                   f"{int(current)})")
    if len(nonce) < NONCE_MIN_CHARS:
        return MISSING_SIGNATURE, (f"{HEADER_NONCE} is too short "
                                   f"(need >= {NONCE_MIN_CHARS} hex chars)")
    canonical = canonical_string(stamp, nonce, method, path, digest, fingerprint)
    if not verify(secret, canonical, signature):
        return BAD_SIGNATURE, "signature does not match the paired secret"
    if not NONCES.check_and_store(fingerprint, nonce, stamp):
        return REPLAYED_NONCE, f"nonce {nonce[:12]}… was already used"
    return OK, ""


# --- 本机签名上下文 ----------------------------------------------------------
# 谁在用这个进程的 Store，谁就是「本机」。`config.Store.__init__` 会绑定最近创建的
# 那个实例：守护进程/CLI/GUI 各只有一个，测试里是临时库，因此不需要把 store 参数
# 一路传进 channel 的每个调用点（那些文件不在本切片的写范围里）。
_signer_store: Any = None


def configure_signing(store: Any) -> None:
    """把「本机状态库」交给签名层（出站签名与配对密钥都从这里读）。"""
    global _signer_store
    _signer_store = store


def signing_store() -> Any:
    return _signer_store


def own_fingerprint() -> str:
    """本机 fingerprint（``X-Rd-Fp`` 用）；拿不到返回空串。"""
    store = _signer_store
    if store is None:
        return ""
    try:
        identity = store.prefs().get("identity") or {}
    except Exception:  # noqa: BLE001 - 诊断路径，绝不因读配置失败而中断发送
        return ""
    return str(identity.get("fingerprint") or "") if isinstance(identity, dict) else ""


def peer_secret(fingerprint: str) -> str | None:
    """``pair_secrets`` 里该 peer 的共享密钥；没有（老配对）返回 None。"""
    store = _signer_store
    if store is None or not fingerprint:
        return None
    try:
        return store.pair_secret(str(fingerprint))
    except Exception:  # noqa: BLE001
        return None


def remember_peer_secret(fingerprint: str, secret: str | None) -> bool:
    """把配对响应里拿到的密钥存下来；非法值直接忽略。"""
    store = _signer_store
    if store is None or not fingerprint or not is_secret(secret or ""):
        return False
    try:
        store.set_pair_secret(str(fingerprint), str(secret).strip().lower())
    except Exception:  # noqa: BLE001
        return False
    return True


def secret_for_target(ip: str, port: int | None) -> tuple[str, str] | None:
    """按「地址」找 peer 的密钥：返回 ``(fingerprint, secret)`` 或 None。

    出站调用点只知道 ``ip:port``（channel 的签名函数保持原签名），所以这里反查
    设备表：先按 (ip, port) 精确匹配，再退化到同地址任意端口。多个候选时优先
    返回真的有密钥的那一条。
    """
    store = _signer_store
    if store is None or not ip:
        return None
    try:
        rows = [(str(fp), int(p or 0)) for fp, p in store.con.execute(
            "SELECT fingerprint, COALESCE(port, 0) FROM persistence_devices"
            " WHERE ip=?", (str(ip),)).fetchall()]
    except Exception:  # noqa: BLE001
        return None
    exact = [fp for fp, p in rows if port and p == int(port)]
    for fingerprint in exact + [fp for fp, _p in rows if fp not in exact]:
        secret = peer_secret(fingerprint)
        if secret:
            return fingerprint, secret
    return None


def outbound_headers(ip: str, port: int | None, method: str, path: str,
                     body: bytes | str | None = b"",
                     peer_fp: str = "") -> dict[str, str]:
    """出站请求的签名头；没有该 peer 的密钥时返回空 dict（走旧路径）。

    ``peer_fp`` 优先：载荷里已经写了收件人时用它，不依赖「地址 -> 指纹」的缓存
    —— 地址漂移的现场恰恰是缓存不准的时候，按地址反查会签不出来。
    """
    secret = peer_secret(peer_fp) if peer_fp else None
    if not secret:
        found = secret_for_target(ip, port)
        if not found:
            return {}
        _fingerprint, secret = found
    try:
        return signature_headers(secret, method=method, path=path, body=body,
                                 fingerprint=own_fingerprint())
    except (UnicodeError, ValueError):
        return {}


def extract_secret(text: str | None, headers: Mapping[str, str] | None = None) -> str:
    """从配对成功的响应里取密钥（``{0: success, secret: <hex>}`` 或响应头）。"""
    if headers:
        header = _header(headers, "X-Rd-Secret")
        if is_secret(header):
            return header.strip().lower()
    match = _SECRET_IN_BODY_RE.search(text or "")
    return match.group(1).lower() if match else ""


def pair_success_body(secret: str | None) -> str:
    """配对成功响应体：没协商密钥时保持逐字的 ``{0: success}``（旧客户端兼容）。"""
    if not secret:
        return "{0: success}"
    return f"{{0: success, {PAIR_EXTRA_SECRET}: {secret}}}"


def wants_pair_secret(extra: Any) -> bool:
    """请求方是否在配对 intent 的 ``extra`` 里协商了共享密钥。"""
    return isinstance(extra, dict) and extra.get(PAIR_EXTRA_WANT_SECRET) is True


def secret_from_pair_extra(extra: Any) -> str:
    """从 confirmPairDevice 的 ``extra.secret`` 取密钥（接受方延迟下发）。"""
    if not isinstance(extra, dict):
        return ""
    value = extra.get(PAIR_EXTRA_SECRET)
    return value.strip().lower() if is_secret(value) else ""


def health_summary(store: Any = None) -> dict[str, int]:
    """``flix models doctor`` 的一行摘要：多少个 peer 有密钥 / 仍是旧配对。"""
    store = store if store is not None else _signer_store
    if store is None:
        return {"paired": 0, "withSecret": 0, "legacy": 0}
    try:
        return store.pair_secret_stats()
    except Exception:  # noqa: BLE001
        return {"paired": 0, "withSecret": 0, "legacy": 0}
