"""官方 Flix 桌面端 × flix-cli v2.9.0 互通验收（本机可复跑，默认只碰 127.0.0.1）。

与两个邻居脚本的分工：

  * ``official_desktop_probe.py``（t1）——**采集事实**的逐字矩阵，默认只读；
  * ``official_interop.py``        ——真机（Android，``adb forward``）的功能验收；
  * 本脚本                          ——**断言** v2.9.0 的互通契约：官方设备面
    （8891）与 Desktop API（8898）自动发现，我方实例以隔离 APPDATA 起在回环上，
    逐项 PASS/FAIL，全 PASS 才 exit 0。不需要 adb、不需要 GUI 操作。

用法::

    # 直接跑（本机官方 Flix 桌面端在跑就行）
    $env:PYTHONPATH="src"; python tests/integration/official_desktop_interop.py

    # 端口不是默认值时显式给（脚本也会自己发现）
    python tests/integration/official_desktop_interop.py --official http://127.0.0.1:8891 --official-api http://127.0.0.1:8898

    # 机器可读
    python tests/integration/official_desktop_interop.py --json

安全红线（脚本内强制）::

  * 一切 HTTP 目标都必须是回环地址：新起/被探测的实例只监听 127.0.0.1，
    官方端只允许 127.0.0.1/localhost/::1。任何非回环 URL 直接 exit 2 —
    这台机器连着真实局域网对端，一条误发的消息就是数据外泄
    （见 docs/interop-v2.9-baseline.md §6.1）。
  * **不往官方 UI 里写消息/文件/剪贴板**：只有一次 ``POST /ping_v2`` 会用**固定
    测试身份**（``RD-PROBE-29`` / ``0bdf2d1b-…``，官方设备表里本来就有这条，
    见 t1 残留说明）刷新它的端口，不会新增身份。其余写入全部落在我们的临时
    APPDATA 里。
  * 我们不启动 daemon：``make_app`` / ``make_desktop_app`` 直接跑在进程内，
    所以没有 UDP announce、没有自动配对、没有剪贴板外发。

退出码：0 = 全部 PASS；1 = 有 FAIL（官方在线，但某项互通断言没过）；
        2 = 安全阈值被触发（非回环目标）；3 = **环境缺失**（官方客户端不在线 /
        认不出它的身份）—— 3 永远不等于通过，它只是把「该去启动客户端」和
        「互通真的坏了」分开。
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import socket
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable

_REPO = Path(__file__).resolve().parents[2]
_SRC = _REPO / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402

from flixcli import model  # noqa: E402
from flixcli.config import Store  # noqa: E402
from flixcli.desktop_api import make_desktop_app  # noqa: E402
from flixcli.server import make_app  # noqa: E402

# --- 固定测试身份（复用 t1 已经落在官方设备表里的那条，不再新增） -------------
OUR_FP = "0bdf2d1b-3be6-42ee-8634-a8a1546c6223"
OUR_ALIAS = "RD-PROBE-29"
UNVERIFIED_FP = "2929f00d-0000-4000-8000-00000000292b"   # t1 的 -ghost2 行
MARK = "RD29-INTEROP"

DEVICE_FACE_CANDIDATES = ("http://127.0.0.1:8891", "http://127.0.0.1:18991",
                          "http://127.0.0.1:8892")
DESKTOP_API_CANDIDATES = ("http://127.0.0.1:8898",)
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}


# --------------------------------------------------------------- 断言框架
class Checks:
    """逐项 PASS/FAIL + 证据行。exit 0 仅在零 FAIL 时成立。"""

    def __init__(self) -> None:
        self.rows: list[dict] = []

    def add(self, name: str, ok: bool, evidence: str = "",
            detail: str = "") -> bool:
        self.rows.append({"name": name, "ok": bool(ok),
                          "evidence": evidence, "detail": detail})
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {name}")
        if evidence:
            print(f"         ↳ {evidence}")
        if detail and not ok:
            print(f"         ! {detail}")
        return ok

    @property
    def failures(self) -> list[dict]:
        return [row for row in self.rows if not row["ok"]]

    def summary(self) -> dict:
        passed = sum(1 for row in self.rows if row["ok"])
        return {"total": len(self.rows), "passed": passed,
                "failed": len(self.rows) - passed,
                "rows": self.rows}


def _assert_loopback(url: str) -> None:
    from urllib.parse import urlsplit
    host = (urlsplit(url).hostname or "").lower()
    if host not in LOOPBACK_HOSTS:
        raise SystemExit(
            f"refusing to talk to {host!r}: only loopback targets are allowed. "
            f"This box is on a live LAN with the user's peers — send nothing "
            f"off-box (docs/interop-v2.9-baseline.md §6.1).")


async def _request(session: aiohttp.ClientSession, method: str, url: str, *,
                   payload: Any = None, raw: bytes | None = None,
                   headers: dict | None = None,
                   timeout: float = 8.0) -> tuple[int, str, dict]:
    _assert_loopback(url)
    data = raw if raw is not None else (
        model.dumps(payload) if isinstance(payload, (dict, list)) else payload)
    hdrs = {"Content-Type": "application/json"}
    if raw is not None:
        hdrs["Content-Type"] = "application/octet-stream"
    if headers:
        hdrs.update(headers)
    try:
        async with session.request(method, url, data=data, headers=hdrs,
                                   timeout=aiohttp.ClientTimeout(total=timeout),
                                   allow_redirects=False) as resp:
            body = await resp.text()
            return resp.status, body, dict(resp.headers)
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        return 0, f"EXC {type(exc).__name__}: {exc}", {}


def _json_or_none(text: str) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


# --------------------------------------------------------------- 自动发现
# 官方 `/api/self` 的字段集（baseline §2.2 #19，逐字采集）。
OFFICIAL_SELF_KEYS = {"id", "alias", "deviceModel", "deviceType", "ip", "port",
                      "online", "paired"}


async def _looks_like_official_api(session: aiohttp.ClientSession,
                                   base: str) -> tuple[bool, str]:
    """`base` 是不是**官方** Desktop API？返回 (是/否, 诊断原因)。

    必须同时满足三条，缺一不可 —— 尤其是第一条：RelayDesk 自己的 `/api/self`
    永远带 `pid`，官方不带。2026-12-10 15:21 实测就踩到了反例：官方客户端被关掉
    之后，本机 18991 上的旧版 RelayDesk（2.6.5）**同时**满足「`/ping_v2` 空体
    400」和「`/rd/v1/challenge` 404」（那个版本还没有这条路由），差点被当成
    官方端拿去「验收」—— 那就是拿错的对端自我背书。所以这里不能只看设备面的
    形状，必须用官方**独有**的标记确认身份。
    """
    status, text, _ = await _request(session, "GET", base + "/api/self",
                                     timeout=2.0)
    if status != 200:
        return False, f"{base}/api/self -> {status}（没有 Desktop API）"
    body = _json_or_none(text)
    if not isinstance(body, dict):
        return False, f"{base}/api/self 不是 JSON 对象"
    if "pid" in body:
        return False, f"{base}/api/self 带 pid —— 这是 RelayDesk 自己的实例"
    missing = OFFICIAL_SELF_KEYS - set(body)
    if missing:
        return False, f"{base}/api/self 缺官方字段 {sorted(missing)}"
    overview, _t, _h = await _request(session, "GET", base + "/api/overview",
                                      timeout=2.0)
    if overview != 404:
        return False, (f"{base}/api/overview -> {overview}（官方应为 404，"
                       f"这是我们自己的扩展路由）")
    return True, ""


async def _discover(session: aiohttp.ClientSession,
                    notes: list[str] | None = None) -> tuple[str, str]:
    """找出官方客户端的设备面与 Desktop API（都只认回环地址）。

    判别口径（全部来自 t1 的逐字矩阵）：

      * **Desktop API 必须先确认是官方的**：`/api/self` 200 且**不带 `pid`**、
        字段覆盖官方 8 键，且 `/api/overview` → 404（那是我们的扩展，
        baseline §2.2 #28）。没有这个身份锚点就不认后面任何设备面。
      * 设备面：`POST /ping_v2 {}` → 400 `Bad Request`，且
        `POST /rd/v1/challenge` → 404（官方没有这条路由，baseline §2.1 #18）。
      * **两者必须同时成立**：只认到一半就明确报错，不做「半个对端」的验收。
    """
    notes = notes if notes is not None else []
    api_base = ""
    for base in DESKTOP_API_CANDIDATES:
        ok, why = await _looks_like_official_api(session, base)
        if ok:
            api_base = base
            break
        if why:
            notes.append(why)
    device_face = ""
    for base in DEVICE_FACE_CANDIDATES:
        status, text, _ = await _request(session, "POST", base + "/ping_v2",
                                         payload={}, timeout=2.0)
        if status != 400 or text.strip() != "Bad Request":
            if status:
                notes.append(f"{base}/ping_v2 -> {status} {text.strip()[:40]!r}"
                             f"（官方对空 deviceModal 回 400）")
            continue
        challenge, _body, _h = await _request(
            session, "POST", base + "/rd/v1/challenge", payload={}, timeout=2.0)
        if challenge == 404:
            device_face = base
            break
        notes.append(f"{base} 有 /rd/v1/challenge（{challenge}）—— 那是 RelayDesk"
                     f" 自己的实例，不是官方客户端")
    if device_face and not api_base:
        notes.append("设备面像官方，但没有可确认的官方 Desktop API —— 不验收")
        device_face = ""
    if api_base and not device_face:
        notes.append("Desktop API 像官方，但设备面没认出来 —— 不验收")
        api_base = ""
    return device_face, api_base


# --------------------------------------------------------------- 我方实例
class OurInstance:
    """隔离实例：临时 APPDATA + 回环端口 + 进程内 aiohttp（不起 daemon）。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.store = Store(root / "db.sqlite")
        self.clipboard: list[str] = []
        self.published: list[tuple[str, dict]] = []
        self.ident = {"fingerprint": OUR_FP, "alias": OUR_ALIAS,
                      "deviceModel": "Windows", "deviceType": "desktop",
                      "os": "windows"}
        self.downloads = root / "downloads"
        self.downloads.mkdir(parents=True, exist_ok=True)
        self.store.set_pref("saveDir", str(self.downloads))
        self.device_port = _free_port()
        self.api_port = _free_port()
        self.runners: list[web.AppRunner] = []

    async def start(self) -> None:
        async def setter(text: str) -> None:
            self.clipboard.append(text)

        app = make_app(self.store, self.ident,
                       lambda name, payload: self.published.append((name, payload)),
                       clipboard_setter=setter, device_port=self.device_port)
        self.device_runner = await _serve(app, self.device_port)
        self.runners.append(self.device_runner)

        async def send_text(to: str, text: str) -> dict:
            return {"ok": True, "to": to, "note": "interop-stub"}

        dapp, _publish = make_desktop_app(self.store, self.ident, send_text,
                                          api_port=self.api_port,
                                          channel_port=self.device_port)
        self.api_runner = await _serve(dapp, self.api_port)
        self.runners.append(self.api_runner)

    async def stop(self) -> None:
        for runner in self.runners:
            try:
                await runner.cleanup()
            except Exception:  # noqa: BLE001 - teardown must not mask results
                pass
        self.store.close()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.device_port}"

    @property
    def api(self) -> str:
        return f"http://127.0.0.1:{self.api_port}"


async def _serve(app: web.Application, port: int) -> web.AppRunner:
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    return runner


# --------------------------------------------------------------- 断言集合
async def run_checks(session: aiohttp.ClientSession, official: str,
                     official_api: str, ours: OurInstance,
                     checks: Checks) -> None:
    official_fp = ""

    # --- /ping_v2：双重编码 + 自报端口 ------------------------------------
    # 官方对空 deviceModal 回 400（不写任何状态）
    status, text, _ = await _request(session, "POST", official + "/ping_v2",
                                     payload={})
    checks.add("ping_v2 官方对空 deviceModal 回 400 Bad Request",
               status == 400 and text.strip() == "Bad Request",
               f"{status} {text.strip()!r}")

    # 官方对我们**固定测试身份**的 200 响应：body 是双重编码的它自己的 modal
    modal = model.device_modal(ours.ident, ours.device_port, from_="manual")
    status, text, _ = await _request(session, "POST", official + "/ping_v2",
                                     payload={"deviceModal": modal},
                                     timeout=10.0)
    parsed: dict = {}
    if status == 200:
        try:
            parsed = model.parse_ping_v2_response(text)
        except ValueError as exc:
            parsed = {"_parse_error": str(exc)}
    official_fp = str(parsed.get("fingerprint") or "")
    ok = (status == 200 and official_fp
          and isinstance(parsed.get("port"), int)
          and "alias" in parsed)
    checks.add("ping_v2 官方应答是双重编码的 deviceModal（可解析）", bool(ok),
               f"{status} parsed keys={sorted(parsed)!r}",
               f"raw={text[:120]!r}")

    # 我方对同一请求的应答：同样双重编码，且自报的是**真实设备端口**（G4）
    status, text, _ = await _request(
        session, "POST", ours.base + "/ping_v2",
        payload={"deviceModal": model.device_modal(
            {"fingerprint": official_fp or UNVERIFIED_FP, "alias": "official",
             "deviceModel": "Windows", "deviceType": "desktop", "os": "windows"},
            ours.device_port)})
    own: dict = {}
    if status == 200:
        try:
            own = model.parse_ping_v2_response(text)
        except ValueError as exc:
            own = {"_parse_error": str(exc)}
    checks.add("ping_v2 我方应答同形且自报真实设备端口（G4）",
               status == 200 and own.get("fingerprint") == OUR_FP
               and int(own.get("port") or 0) == ours.device_port,
               f"{status} fp={str(own.get('fingerprint'))[:8]} "
               f"port={own.get('port')} (真实 {ours.device_port})")

    # 配对/登记：让「官方 → 我方」的写入走真实信任路径（临时库，回环）
    if official_fp:
        ours.store.upsert_device(official_fp, alias=str(parsed.get("alias") or ""),
                                 device_model=str(parsed.get("deviceModel") or ""),
                                 port=parsed.get("port"), ip="127.0.0.1",
                                 os_name=str(parsed.get("os") or ""))
        ours.store.add_pair(official_fp, "0000")
    ours.store.upsert_device(UNVERIFIED_FP, alias="RD29-PROBE-ghost2",
                             ip="127.0.0.1", port=ours.device_port)

    # --- /bubble ---------------------------------------------------------
    bubble_id = str(uuid.uuid4())
    text_bubble = {"id": bubble_id, "from": official_fp or UNVERIFIED_FP,
                   "to": OUR_FP, "type": model.BUBBLE_TEXT,
                   "content": f"{MARK} official->flixcli text",
                   "time": int(time.time() * 1000), "groupId": ""}
    status, text, _ = await _request(session, "POST", ours.base + "/bubble",
                                     payload=text_bubble)
    stored = {row["id"]: row for row in ours.store.bubbles(50)}
    checks.add("POST /bubble 回 200 'received bubble' 并落库",
               status == 200 and text.strip() == "received bubble"
               and bubble_id in stored,
               f"{status} {text.strip()!r} stored={bubble_id in stored}")

    # P0-2：未配对但已在同一来源地址登记过的对端 -> 收下并标记 unverified
    unverified_id = str(uuid.uuid4())
    status, text, _ = await _request(session, "POST", ours.base + "/bubble",
                                     payload={**text_bubble, "id": unverified_id,
                                              "from": UNVERIFIED_FP,
                                              "content": f"{MARK} first contact"})
    flagged = [payload for name, payload in ours.published
               if name == "bubbleChanged"
               and payload.get("bubbleId") == unverified_id]
    checks.add("未配对首触文本被收下并标记 unverified（P0-2），且仍未配对",
               status == 200 and flagged
               and flagged[0].get("trust") == "unverified"
               and not ours.store.is_paired(UNVERIFIED_FP),
               f"{status} trust={flagged[0].get('trust') if flagged else None} "
               f"paired={ours.store.is_paired(UNVERIFIED_FP)}")

    # --- /intent clipboard ----------------------------------------------
    clip = f"{MARK} clipboard {int(time.time())}"
    intent = model.clipboard_intent(official_fp or UNVERIFIED_FP, clip)
    status, text, _ = await _request(session, "POST", ours.base + "/intent",
                                     payload=intent)
    checks.add("/intent clipboard 回 {0: success} 且本机剪贴板被写入",
               status == 200 and text.strip() == "{0: success}"
               and ours.clipboard[-1:] == [clip],
               f"{status} {text.strip()!r} captured={ours.clipboard[-1:]!r}")

    status, text, _ = await _request(
        session, "POST", ours.base + "/intent",
        payload=model.clipboard_intent(UNVERIFIED_FP, "must-not-apply"))
    checks.add("/intent clipboard 对未配对来源仍 403（能力边界未放宽）",
               status == 403, f"{status} {text.strip()[:60]!r}")

    # --- /file：官方 2.4.0+127 形状（bubble.id ≠ meta.resourceId） --------
    payload = f"{MARK} file bytes {time.time()}".encode()
    digest = hashlib.sha256(payload).hexdigest()
    file_bubble_id = str(uuid.uuid4())
    meta_rid = str(uuid.uuid4())
    name = f"{MARK}-{time.strftime('%H%M%S')}.txt"
    file_bubble = {
        "id": file_bubble_id, "from": official_fp or UNVERIFIED_FP, "to": OUR_FP,
        "type": model.BUBBLE_FILE, "time": int(time.time() * 1000),
        "groupId": "",
        "content": {"state": 2, "progress": 0.0, "speed": 0, "receiveBytes": 0,
                    "meta": {"name": name, "mimeType": "text/plain",
                             "nameWithSuffix": name, "androidContentUri": "",
                             "size": len(payload), "width": 0, "height": 0,
                             "resourceId": meta_rid},
                    "waitingForAccept": True},
    }
    status, text, _ = await _request(session, "POST", ours.base + "/bubble",
                                     payload=file_bubble)
    armed = status == 200
    # 官方实线：/file?share_id=<bubble.id>&file_name=<name>，body 是裸字节。
    status, text, _ = await _request_file(session, ours.base, file_bubble_id,
                                          name, payload)
    landed = ours.downloads / name
    actual = hashlib.sha256(landed.read_bytes()).hexdigest() if landed.exists() else ""
    checks.add("POST /file 按 bubble.id 匹配并真实落盘（G1，sha256 一致）",
               armed and status == 200 and landed.exists() and actual == digest,
               f"{status} landed={landed} sha256={actual[:16]}… == {digest[:16]}…")

    status, text, _ = await _request_file(session, ours.base, str(uuid.uuid4()),
                                          name, payload)
    checks.add("POST /file 未知 share_id 仍 404 Route not found",
               status == 404 and text.strip() == "Route not found",
               f"{status} {text.strip()!r}")

    # --- /group/v1/command ----------------------------------------------
    status, text, _ = await _request(session, "POST",
                                     official + "/group/v1/command",
                                     payload={"action": "resolve", "code": "9999"})
    official_groups = _json_or_none(text)
    status_o, text_o, _ = await _request(session, "POST",
                                         ours.base + "/group/v1/command",
                                         payload={"action": "resolve",
                                                  "code": "9999"})
    ours_groups = _json_or_none(text_o)
    checks.add("/group/v1/command 未命中群时与官方同形（G3）",
               status == 200 and status_o == 200
               and official_groups == {"groups": []}
               and ours_groups == official_groups,
               f"official={status} {official_groups!r} / "
               f"ours={status_o} {ours_groups!r}")

    gid = str(uuid.uuid4())
    ours.store.create_group(gid, "RD29-INTEROP 群")
    ours.store.set_group_code(gid, "8929")
    ours.store.add_group_member(gid, OUR_FP)
    ours.store.con.commit()
    status, text, _ = await _request(session, "POST",
                                     ours.base + "/group/v1/command",
                                     payload={"action": "resolve", "code": "8929"})
    body = _json_or_none(text) or {}
    groups = body.get("groups") if isinstance(body, dict) else None
    checks.add("/group/v1/command 命中群时用顶层 groups 数组回群信息",
               status == 200 and isinstance(groups, list) and groups
               and groups[0].get("groupId") == gid
               and groups[0].get("memberCount") == 1
               and "members" not in groups[0],
               f"{status} groups={groups!r}（未验签不吐成员指纹）")

    # --- /heartbeat + /dir_manifest -------------------------------------
    status, text, _ = await _request(session, "POST", official + "/heartbeat",
                                     payload={})
    os_status, os_text, _ = await _request(session, "POST",
                                           ours.base + "/heartbeat", payload={})
    checks.add("POST /heartbeat 与官方逐字一致（G10）",
               status == 200 and os_status == 200
               and text.strip() == os_text.strip() == "I'm living",
               f"official={status} {text.strip()!r} / "
               f"ours={os_status} {os_text.strip()!r}")

    status, text, _ = await _request(session, "POST", official + "/dir_manifest",
                                     payload={})
    os_status, os_text, _ = await _request(session, "POST",
                                           ours.base + "/dir_manifest",
                                           payload={})
    checks.add("POST /dir_manifest 缺 share_id 与官方逐字一致（G11，部分实现）",
               status == 400 and os_status == 400
               and text.strip() == os_text.strip() == "share_id required",
               f"official={status} {text.strip()!r} / "
               f"ours={os_status} {os_text.strip()!r}")

    # --- cancelReceive --------------------------------------------------
    missing = {"deviceId": official_fp or UNVERIFIED_FP,
               "bubbleId": str(uuid.uuid4()), "action": "cancelReceive",
               "extra": {}}
    status, text, _ = await _request(session, "POST", official + "/intent",
                                     payload=missing)
    os_status, os_text, _ = await _request(session, "POST",
                                           ours.base + "/intent",
                                           payload=missing)
    checks.add("cancelReceive 气泡不存在时与官方同为 500（G9 非 200 语义一致）",
               status == 500 and os_status == 500,
               f"official={status} {text.strip()[:40]!r} / "
               f"ours={os_status} {os_text.strip()[:40]!r}")
    status, text, _ = await _request(
        session, "POST", ours.base + "/intent",
        payload={**missing, "bubbleId": file_bubble_id})
    checks.add("cancelReceive 气泡存在时回 {0: success}（G9）",
               status == 200 and text.strip() == "{0: success}",
               f"{status} {text.strip()!r}")

    # --- Desktop API 形状一致性（G6/G7/G8） ------------------------------
    official_self = await _json_get(session, official_api + "/api/self")
    ours_self = await _json_get(session, ours.api + "/api/self")
    required = {"id", "alias", "deviceModel", "deviceType", "ip", "port",
                "online", "paired"}
    checks.add("GET /api/self 字段集覆盖官方契约（G6）",
               isinstance(official_self, dict) and isinstance(ours_self, dict)
               and required <= set(ours_self),
               f"official_keys={sorted(official_self or {})!r} / "
               f"missing_in_ours={sorted(required - set(ours_self or {}))!r}")

    official_devices = await _json_get(session, official_api + "/api/devices")
    ours_devices = await _json_get(session, ours.api + "/api/devices")
    official_row = (official_devices or [{}])[0] if isinstance(official_devices,
                                                             list) else {}
    ours_row = (ours_devices or [{}])[0] if isinstance(ours_devices, list) else {}
    row_keys = set(official_row) if official_row else required
    checks.add("GET /api/devices 行字段覆盖官方契约（G6，旧字段保留）",
               isinstance(ours_devices, list) and bool(ours_devices)
               and row_keys <= set(ours_row)
               and {"fingerprint"} <= set(ours_row),
               f"official_row_keys={sorted(row_keys)!r} / "
               f"missing_in_ours={sorted(row_keys - set(ours_row))!r}")

    official_settings = await _json_get(session, official_api + "/api/settings")
    ours_settings = await _json_get(session, ours.api + "/api/settings")
    checks.add("GET /api/settings 字段集覆盖官方契约",
               isinstance(official_settings, dict)
               and isinstance(ours_settings, dict)
               and set(official_settings) <= set(ours_settings),
               f"official={sorted(official_settings or {})!r} / "
               f"missing_in_ours={sorted(set(official_settings or {}) - set(ours_settings or {}))!r}")

    status_o, _b, headers_o = await _request(
        session, "OPTIONS", official_api + "/api/self",
        headers={"Origin": "http://127.0.0.1:8892"})
    status_u, _b, headers_u = await _request(
        session, "OPTIONS", ours.api + "/api/self",
        headers={"Origin": "http://127.0.0.1:8892"})
    acao_o = (headers_o.get("Access-Control-Allow-Origin")
              or headers_o.get("access-control-allow-origin") or "")
    acao_u = (headers_u.get("Access-Control-Allow-Origin")
              or headers_u.get("access-control-allow-origin") or "")
    checks.add("OPTIONS 预检 204 + 回环 Origin 的 CORS（G8）",
               status_o == 204 and status_u == 204 and acao_o and acao_u,
               f"official={status_o} acao={acao_o!r} / "
               f"ours={status_u} acao={acao_u!r}")

    evil_status, _b, _h = await _request(
        session, "GET", ours.api + "/api/self",
        headers={"Origin": "https://evil.example"})
    checks.add("非回环 Origin 仍被拒（守卫未放宽）", evil_status == 403,
               f"{evil_status}")

    bad_o, _b, _h = await _request(session, "POST", official_api + "/api/send-text",
                                   payload={}, timeout=10.0)
    ok_u, body_u, _h = await _request(session, "POST", ours.api + "/api/send-text",
                                      payload={"deviceId": official_fp or
                                               UNVERIFIED_FP, "text": MARK})
    checks.add("/api/send-text 接受官方 deviceId（G7）",
               ok_u == 200 and isinstance(_json_or_none(body_u), dict)
               and "error" not in (_json_or_none(body_u) or {}),
               f"ours={ok_u} {str(_json_or_none(body_u))[:60]} / "
               f"official_bad_params={bad_o}（官方坏参数也回 200）")

    # deviceId 是否被接受：用一个**不存在的本地路径**——它会进投递流程并逐条报
    # not-found，但绝不能是 bad-params（那正是「按官方契约写的调用方」被 400 的原因）。
    files_status, files_body, _h = await _request(
        session, "POST", ours.api + "/api/send-files",
        payload={"deviceId": official_fp or UNVERIFIED_FP,
                 "paths": [str(ours.root / "does-not-exist-rd29.txt")]})
    files_json = _json_or_none(files_body) or {}
    no_key_status, no_key_body, _h = await _request(
        session, "POST", ours.api + "/api/send-files",
        payload={"paths": ["x"]})
    no_key_json = _json_or_none(no_key_body) or {}
    checks.add("/api/send-files 接受官方 deviceId（G7），缺 key 仍 bad-params",
               isinstance(files_json.get("results"), list)
               and files_json.get("error") not in {"bad-params", "bad params"}
               and no_key_status == 400
               and no_key_json.get("error") in {"bad-params", "bad params"},
               f"deviceId -> {files_status} "
               f"results={len(files_json.get('results') or [])} / "
               f"no-key -> {no_key_status} {no_key_json.get('error')!r}")


async def _request_file(session: aiohttp.ClientSession, base: str,
                        share_id: str, name: str,
                        payload: bytes) -> tuple[int, str, dict]:
    """POST /file（流式 body）——query 里的 share_id 就是官方实线格式。"""
    _assert_loopback(base)
    params = {"share_id": share_id, "file_name": name}
    try:
        async with session.post(f"{base}/file", params=params, data=payload,
                                headers={"Content-Type":
                                         "application/octet-stream"},
                                timeout=aiohttp.ClientTimeout(total=30)) as resp:
            return resp.status, await resp.text(), dict(resp.headers)
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        return 0, f"EXC {type(exc).__name__}: {exc}", {}


async def _json_get(session: aiohttp.ClientSession, url: str) -> Any:
    status, text, _ = await _request(session, "GET", url)
    return _json_or_none(text) if status == 200 else None


# --------------------------------------------------------------- main
def _port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _env_probe(args) -> tuple[bool, str]:
    """官方客户端在不在线？（**环境**问题，不是互通结论）

    2026-12-10 15:05 之后官方 Flix 桌面端被关掉（不是我方 kill），8891/8898
    全部 connection refused。此时脚本的「验收」没有任何对象，所以必须先区分
    「环境缺失」与「互通失败」：

      * 环境缺失 → 打印 ``[ENV] official client not running ...``，``exit 3``；
      * 环境在位、某项断言不过 → 正常的 FAIL，``exit 1``；
      * 全 PASS → ``exit 0``。

    ``exit 3`` 永远不等于通过 —— 它只是让下一个人一眼知道该先去启动客户端。
    """
    from urllib.parse import urlsplit

    targets: list[tuple[str, int]] = []
    for raw in (args.official, args.official_api):
        if raw:
            parts = urlsplit(raw)
            if parts.hostname:
                targets.append((parts.hostname,
                                parts.port or (443 if parts.scheme == "https"
                                               else 80)))
    if not targets:
        targets = [("127.0.0.1", 8891), ("127.0.0.1", 8898)]
    for host, port in targets:
        if _port_open(host, port):
            return True, ""
    rendered = ", ".join(f"{host}:{port}" for host, port in targets)
    return False, f"official client not running on {rendered}"


async def _run(args) -> int:
    checks = Checks()
    print(f"官方 Flix 桌面端 × flix-cli 互通验收 · "
          f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')}")

    ok, why = _env_probe(args)
    if not ok:
        print(f"[ENV] {why} — 无法验收互通")
        print("[ENV] 这是**环境缺失**，不是互通结论：先启动官方 Flix 桌面端"
              "（C:\\Program Files\\Flix\\flix.exe），再重跑本脚本。")
        print("[ENV] exit 3（0=全 PASS、1=有 FAIL、2=安全阈值、3=环境缺失）")
        return 3

    tmp = tempfile.TemporaryDirectory(prefix="rd29-interop-")
    ours = OurInstance(Path(tmp.name))
    await ours.start()
    try:
        async with aiohttp.ClientSession() as session:
            notes: list[str] = []
            device_face, api_base = await _discover(session, notes)
            if args.official:
                device_face = args.official.rstrip("/")
            if args.official_api:
                api_base = args.official_api.rstrip("/")
            _assert_loopback(device_face or "http://127.0.0.1")
            _assert_loopback(api_base or "http://127.0.0.1")
            print(f"  官方设备面 {device_face or '<未发现>'} / "
                  f"Desktop API {api_base or '<未发现>'}")
            print(f"  我方实例    {ours.base} / {ours.api} "
                  f"(APPDATA={tmp.name}, 进程内, 无 daemon)")
            print()
            if not device_face or not api_base:
                for note in notes:
                    print(f"  发现诊断：{note}")
                # 端口可能被**我们自己的**实例占着（本机 8891 实测就是旧版
                # RelayDesk），所以「端口通」不等于「官方在」。认不出官方身份
                # 依然是**环境缺失**，不是互通失败 —— 两者必须分开报。
                print("\n[ENV] official client not running on 127.0.0.1:8891 "
                      "— 无法验收互通")
                print("[ENV] 未认出官方 Desktop API（/api/self 无 pid 且 "
                      "/api/overview 为 404）和它的设备面。")
                print("[ENV] 这是**环境缺失**，不是互通结论：先启动官方 Flix 桌面端"
                      "（C:\\Program Files\\Flix\\flix.exe）再重跑。本脚本不会替你"
                      "启动它 —— 官方端启动时会向局域网 announce，并在它自己的已配对"
                      "设备之间同步剪贴板，那属于用户环境。")
                print("[ENV] exit 3（0=全 PASS、1=有 FAIL、2=安全阈值、"
                      "3=环境缺失）")
                summary = checks.summary()
                if args.json:
                    print(json.dumps({**summary, "env": "official-not-running",
                                      "notes": notes},
                                     ensure_ascii=False, indent=2))
                return 3
            await run_checks(session, device_face, api_base, ours, checks)
    finally:
        await ours.stop()
        tmp.cleanup()

    summary = checks.summary()
    print(f"\n合计 {summary['total']} 项："
          f"{summary['passed']} PASS / {summary['failed']} FAIL")
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["failed"] == 0 else 1


def main(argv: list[str] | None = None) -> int:
    # Windows 控制台默认 cp936：证据行里有 ↳/中文，先切成 UTF-8（与 CLI 一致）。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass
    parser = argparse.ArgumentParser(
        description="官方 Flix 桌面端互通验收（默认自动发现 127.0.0.1 上的"
                    "官方设备面与 Desktop API）")
    parser.add_argument("--official", default="",
                       help="官方设备面，如 http://127.0.0.1:8891（默认自动发现）")
    parser.add_argument("--official-api", default="",
                       help="官方 Desktop API，如 http://127.0.0.1:8898（默认自动发现）")
    parser.add_argument("--json", action="store_true", help="额外输出机器可读结果")
    args = parser.parse_args(argv)
    for url in (args.official, args.official_api):
        if url:
            _assert_loopback(url)
    try:
        return asyncio.run(_run(args))
    except SystemExit:
        raise
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
