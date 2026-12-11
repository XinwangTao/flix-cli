"""官方 Flix **桌面端**互通探测（本机 127.0.0.1，默认只读）。

与 ``tests/integration/official_interop.py`` 的分工：
  * ``official_interop.py`` —— 真机（Android）经 ``adb forward`` 的功能验收；
  * 本脚本 —— 本机常驻的官方 Flix 桌面端（设备面 8891 / Desktop API 8898）
    的**逐字矩阵**，用来做「v2.9.0 互通基线」的可复跑证据，不依赖 GUI 操作。

用法（默认只读，不改任何状态）::

    python tests/integration/official_desktop_probe.py
    python tests/integration/official_desktop_probe.py --our \
        http://127.0.0.1:28991 --our-api http://127.0.0.1:28998

    # 写入类（**必须显式 --send**）：官方 Desktop API → 我方隔离实例
    python tests/integration/official_desktop_probe.py --send \
        --our-fp <我方 fingerprint> --our-files <一个临时文件>

    # 写入类：我方（裸 HTTP，模仿 flix-cli 的线上格式）→ 官方
    python tests/integration/official_desktop_probe.py --send \
        --our-fp <我方 fingerprint> --official-fp <官方 fingerprint> --to-official

    # 额外把官方端口的 clipboard intent 也打一次（会覆盖对方剪贴板）
    python tests/integration/official_desktop_probe.py --send --clipboard ...

安全红线（脚本内强制，不可绕过）::

    * 写入类目标只允许回环地址（127.0.0.1 / localhost / ::1）；其余目标直接
      以 ``exit 2`` 拒绝 —— 本机同时连着真实局域网对端，一条误发的剪贴板就是
      数据外泄。
    * 写入类的载荷都带 ``RD29-PROBE`` 前缀，便于事后在两端日志/DB 里认领。
    * ``--send`` 会真的往官方 Flix 里投一条消息（官方 UI 会显示），只在排查
      互通时用。

退出码：0 = 探测跑完（矩阵项失败不算错，矩阵本身是「记录事实」）；
        2 = 触发了安全阈值（目标不是回环 / 缺少必要参数）；1 = 脚本自身异常。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

DEVICE_FACE = "http://127.0.0.1:8891"
DESKTOP_API = "http://127.0.0.1:8898"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}
MARK = "RD29-PROBE"


# ---------------------------------------------------------------- transport
class Reply:
    __slots__ = ("status", "headers", "body")

    def __init__(self, status: int, headers: dict, body: bytes) -> None:
        self.status = status
        self.headers = headers
        self.body = body

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    @property
    def content_type(self) -> str:
        return (self.headers.get("Content-Type") or "").split(";")[0]

    def brief(self, limit: int = 110) -> str:
        text = self.text.replace("\n", "\\n")
        if len(text) > limit:
            text = text[:limit] + "…"
        return f"{self.status} [{self.content_type}] {text!r}"


def _host_of(url: str) -> str:
    return (urllib.parse.urlsplit(url).hostname or "").lower()


def assert_loopback(url: str, *, writing: bool) -> None:
    """写入类只准打回环；只读探测也拒绝任何非回环目标。"""
    host = _host_of(url)
    if host not in LOOPBACK_HOSTS:
        raise SystemExit(
            f"refusing to talk to {host!r}: only loopback targets are allowed "
            f"(writing={writing}). This box is on a live LAN with the user's "
            f"peers — send nothing off-box.")


def http(method: str, url: str, *, payload=None, raw: bytes | None = None,
         timeout: float = 8.0) -> Reply:
    assert_loopback(url, writing=method != "GET")
    data = raw if raw is not None else (
        json.dumps(payload).encode() if payload is not None else None)
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type",
                   "application/octet-stream" if raw is not None
                   else "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return Reply(resp.status, dict(resp.headers), resp.read())
    except urllib.error.HTTPError as exc:
        return Reply(exc.code, dict(exc.headers), exc.read())
    except Exception as exc:  # noqa: BLE001 - 探测要如实记录而不是抛栈
        return Reply(0, {}, f"EXC {type(exc).__name__}: {exc}".encode())


def sse_sample(url: str, seconds: float = 3.0) -> Reply:
    """读一小段 SSE（官方 /api/events 是长连接，urlopen 会一直等）。"""
    import socket
    host = _host_of(url)
    assert_loopback(url, writing=False)
    port = urllib.parse.urlsplit(url).port or 80
    path = urllib.parse.urlsplit(url).path or "/"
    sock = None
    buf = b""
    try:
        sock = socket.create_connection((host, port), timeout=5)
        sock.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
                     f"Accept: text/event-stream\r\n\r\n".encode())
        sock.settimeout(seconds)
        end = time.time() + seconds
        while time.time() < end:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
    except socket.timeout:
        pass
    except OSError as exc:
        # 对端没起 / 端口不通也要如实记录，别把整份矩阵带崩。
        return Reply(0, {}, f"EXC {type(exc).__name__}: {exc}".encode())
    finally:
        if sock is not None:
            sock.close()
    return Reply(200 if buf else 0, {}, buf)


# ---------------------------------------------------------------- 只读矩阵
DEVICE_PROBES: list[tuple[str, str, object, bytes | None, str]] = [
    # (method, path, json payload, raw body, 备注)
    ("GET", "/", None, None, "不是 HTTP 目录服务"),
    ("POST", "/ping_v2", {}, None, "空 deviceModal（400，不写任何状态）"),
    ("GET", "/ping_v2", None, None, "只有 POST"),
    ("POST", "/bubble", {}, None, "空气泡"),
    ("POST", "/intent", {}, None, "空 intent"),
    ("POST", "/intent", {"deviceId": "00000000-0000-4000-8000-000000000001",
                         "bubbleId": "00000000-0000-4000-8000-0000000000ff",
                         "action": "cancelReceive", "extra": {}},
     None, "cancelReceive，气泡不存在"),
    ("POST", "/file", None, b"", "裸 /file（缺 share_id）"),
    ("GET", "/download/00000000-0000-0000-0000-000000000000", None, None, "ShipService"),
    ("POST", "/upload", {}, None, "Web 上传口，设备面无此路由"),
    ("POST", "/group/v1/command", {"action": "resolve", "code": "9999"}, None,
     "群号不存在"),
    ("POST", "/group/v1/command", {}, None, "缺 action"),
    ("POST", "/dir_manifest", {}, None, "目录清单（v2.4.0+127 新增）"),
    ("POST", "/heartbeat", {}, None, "存活探测（v2.4.0+127 新增）"),
    ("POST", "/speedtest", {}, None, ""),
    ("POST", "/thumbnail", {}, None, ""),
    ("POST", "/group/v1/file", {}, None, ""),
    ("POST", "/group/v1/thumb", {}, None, ""),
    ("POST", "/rd/v1/challenge", {}, None, "flix-cli 扩展路由，官方应 404"),
]

API_PROBES: list[tuple[str, str, object, str]] = [
    ("GET", "/api/self", None, ""),
    ("GET", "/api/devices", None, ""),
    ("GET", "/api/settings", None, ""),
    ("GET", "/api/bubbles", None, ""),
    ("GET", "/api/overview", None, "flix-cli 扩展"),
    ("GET", "/api/groups", None, "flix-cli 扩展"),
    ("GET", "/api/pair-link", None, "flix-cli 扩展"),
    ("GET", "/api/media/sessions", None, "flix-cli 扩展"),
    ("GET", "/api/adb/devices", None, "flix-cli 扩展"),
    ("POST", "/api/send-text", {}, "缺参数"),
    ("POST", "/api/send-files", {}, "缺参数"),
    ("POST", "/api/pair", {}, "官方是哑接口"),
]


def run_device_matrix(label: str, base: str) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    for method, path, payload, raw, note in DEVICE_PROBES:
        reply = http(method, base + path, payload=payload, raw=raw)
        rows.append((f"{method} {path}", reply.brief(), note))
    return rows


# 这一条 ping_v2 **会写**：官方把请求体里的 deviceModal 原样 upsert 进它自己的
# persistence_devices（见 docs/interop-v2.9-baseline.md「添加=双向自我介绍」）。
# 所以只放在 --send 里跑，而且用一眼能认领的 alias/fingerprint。
WRITE_DEVICE_PROBES = [
    ("POST", "/ping_v2",
     {"deviceModal": {"alias": "RD29-PROBE-ghost", "deviceModel": "Windows",
                      "deviceType": "desktop",
                      "fingerprint": "2929f00d-0000-4000-8000-00000000292a",
                      "port": 28991, "version": 1, "ip": "", "host": "",
                      "from": "manual", "os": "windows"}},
     "手动添加 handshake：会把该 modal 写进官方设备表（别名 RD29-PROBE-ghost）"),
]


def run_write_matrix(base: str) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    for method, path, payload, note in WRITE_DEVICE_PROBES:
        reply = http(method, base + path, payload=payload)
        rows.append((f"{method} {path} (写)", reply.brief(), note))
    return rows


def run_api_matrix(label: str, base: str) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    for method, path, payload, note in API_PROBES:
        reply = http(method, base + path, payload=payload,
                     timeout=4.0 if path.startswith("/api/send") else 8.0)
        rows.append((f"{method} {path}", reply.brief(), note))
    events = sse_sample(base + "/api/events", seconds=2.5)
    head = events.text.split("\r\n\r\n")[-1].replace("\n", "\\n")[:110]
    rows.append(("GET /api/events (SSE)", f"{events.status} {head!r}",
                 "长连接，取 2.5s 样本"))
    return rows


def print_matrix(title: str, rows: list[tuple[str, str, str]]) -> None:
    print(f"\n### {title}")
    width = max(len(r[0]) for r in rows)
    for route, reply, note in rows:
        print(f"  {route:<{width}}  {reply}")
        if note:
            print(f"  {'':<{width}}  ↳ {note}")


# ---------------------------------------------------------------- 写入类
def send_official_to_ours(our_fp: str, our_api: str, files: list[str]) -> None:
    """官方 Desktop API → 我方隔离实例（官方会 POST /bubble 到我们登记的地址）。"""
    print("\n### 写入类：官方 Desktop API → 我方实例")
    stamp = time.strftime("%H:%M:%S")
    reply = http("POST", DESKTOP_API + "/api/send-text",
                 payload={"deviceId": our_fp,
                          "text": f"{MARK} official->flixcli text {stamp}"})
    print(f"  POST /api/send-text -> {reply.brief(80)}")
    for path in files:
        reply = http("POST", DESKTOP_API + "/api/send-files",
                     payload={"deviceId": our_fp, "paths": [path]}, timeout=20)
        print(f"  POST /api/send-files({os.path.basename(path)}) -> "
              f"{reply.brief(80)}")
    time.sleep(3.0)
    bubbles = http("GET", our_api + "/api/bubbles")
    try:
        items = json.loads(bubbles.text) if bubbles.status == 200 else []
    except ValueError:
        items = []
    print(f"  我方 /api/bubbles 现有 {len(items)} 条，最近三条：")
    for item in items[-3:]:
        print("    " + json.dumps(item, ensure_ascii=False)[:160])


def send_ours_to_official(our_fp: str, official_fp: str, files: list[str],
                          clipboard: bool, base: str) -> None:
    """我方 → 官方，走裸 HTTP（与 flix-cli 的线上字节一致，便于脱离 APPDATA 复跑）。"""
    print("\n### 写入类：我方 → 官方（裸 HTTP，等价于 flix-cli 的 wire）")
    stamp = time.strftime("%H:%M:%S")
    bubble_id = str(uuid.uuid4())
    bubble = {"id": bubble_id, "from": our_fp, "to": official_fp, "type": 0,
              "content": f"{MARK} flixcli->official text {stamp}",
              "time": int(time.time() * 1000), "groupId": ""}
    reply = http("POST", base + "/bubble", payload=bubble)
    print(f"  POST /bubble(text) -> {reply.brief(80)}")

    if clipboard:
        clip = f"{MARK} clipboard {int(time.time())}"
        intent = {"deviceId": our_fp, "bubbleId": "", "action": "clipboard",
                  "extra": {"text": json.dumps({"text": clip,
                                                "time": int(time.time() * 1000)})}}
        reply = http("POST", base + "/intent", payload=intent)
        print(f"  POST /intent(clipboard) -> {reply.brief(80)}"
              f"  ⚠ 对方剪贴板已被覆盖为 {clip!r}")

    for path in files:
        rid = str(uuid.uuid4())
        name = os.path.basename(path)
        payload = open(path, "rb").read()
        file_bubble = {
            "id": rid, "from": our_fp, "to": official_fp, "type": 3,
            "groupId": None, "time": int(time.time() * 1000),
            "content": {
                "state": 2, "progress": 0.0, "speed": 0, "receiveBytes": 0,
                "meta": {"name": name, "mimeType": "application/octet-stream",
                         "nameWithSuffix": name, "androidContentUri": "",
                         "size": len(payload), "width": 0, "height": 0,
                         "resourceId": rid},
                "waitingForAccept": True,
            },
        }
        reply = http("POST", base + "/bubble", payload=file_bubble)
        print(f"  POST /bubble(type=3 {name}) -> {reply.brief(80)}")
        query = urllib.parse.urlencode({"share_id": rid, "file_name": name})
        reply = http("POST", f"{base}/file?{query}", raw=payload, timeout=30)
        print(f"  POST /file?share_id={rid[:8]}… -> {reply.brief(80)}")


# ---------------------------------------------------------------- 证据
def dump_evidence(our_appdata: str, official_appdata: str, limit: int = 5) -> None:
    """把两端 sqlite 里的落库行打出来（只读副本，不动运行中的库）。"""
    def peek(path: str, label: str, queries: list[tuple[str, str]]) -> None:
        if not os.path.isfile(path):
            print(f"\n### 证据 {label}: 未找到 {path}")
            return
        tmp = os.path.join(tempfile.gettempdir(), f"rd29_ev_{uuid.uuid4().hex[:8]}.sqlite")
        shutil.copy(path, tmp)
        for suffix in ("-wal", "-shm"):
            if os.path.isfile(path + suffix):
                shutil.copy(path + suffix, tmp + suffix)
        print(f"\n### 证据 {label}: {path}")
        try:
            con = sqlite3.connect(tmp)
            for sql, note in queries:
                print(f"  -- {note}")
                try:
                    for row in con.execute(sql):
                        print("    " + str(row)[:190])
                except sqlite3.Error as exc:
                    print(f"    (跳过: {exc})")
            con.close()
        finally:
            for suffix in ("", "-wal", "-shm"):
                if os.path.isfile(tmp + suffix):
                    os.unlink(tmp + suffix)

    ours = [
        (f"select id,from_device,to_device,type,time from bubble_entities "
         f"order by time desc limit {limit}", "我方收到的气泡（官方→我方）"),
        (f"select id,from_device,to_device,type,time from bubble_entities "
         f"limit {limit}", "我方最早的气泡（我方→官方只进 outbox）"),
        (f"select id,name,size,state,path,resource_id,waiting_for_accept "
         f"from file_contents order by rowid desc limit {limit}", "我方文件行"),
        (f"select id,kind,peer,state,attempts from outbox order by created desc "
         f"limit {limit}", "我方发件队列"),
        ("select fingerprint,code from pair_devices", "我方配对表"),
    ]
    official = [
        (f"select id,from_device,to_device,type,time from bubble_entities "
         f"order by time desc limit {limit}", "官方收到的气泡（两侧都在这里）"),
        (f"select id,content from text_contents order by rowid desc limit {limit}",
         "官方文本内容"),
        (f"select id,name,size,state,path,resource_id from file_contents "
         f"order by rowid desc limit {limit}", "官方文件行"),
        (f"select alias,fingerprint,port,ip,\"from\" from persistence_devices "
         f"order by insert_or_update_time desc limit {limit}", "官方设备表（最近添加）"),
        ("select fingerprint,code from pair_devices", "官方配对表"),
    ]
    if our_appdata:
        peek(os.path.join(our_appdata, "flixcli", "db.sqlite"), "我方实例", ours)
    if official_appdata:
        peek(os.path.join(official_appdata, "com.ifreedomer", "flix", "db.sqlite"),
             "官方桌面端", official)


# ---------------------------------------------------------------- main
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="官方 Flix 桌面端互通探测（默认只读，--send 才写入）")
    ap.add_argument("--official", default=DEVICE_FACE, help="官方设备面")
    ap.add_argument("--official-api", default=DESKTOP_API, help="官方 Desktop API")
    ap.add_argument("--our", default="", help="我方实例设备面，如 http://127.0.0.1:28991")
    ap.add_argument("--our-api", default="", help="我方实例 Desktop API，如 http://127.0.0.1:28998")
    ap.add_argument("--our-fp", default="", help="我方实例 fingerprint（写入类必填）")
    ap.add_argument("--official-fp", default="", help="官方 fingerprint（--to-official 必填）")
    ap.add_argument("--send", action="store_true", help="执行写入类实测（仅回环）")
    ap.add_argument("--to-official", action="store_true", help="写入方向：我方 → 官方")
    ap.add_argument("--to-ours", action="store_true", help="写入方向：官方 → 我方")
    ap.add_argument("--clipboard", action="store_true",
                    help="额外打一次 clipboard intent（会覆盖对方剪贴板）")
    ap.add_argument("--our-files", nargs="*", default=[], help="写入类用到的文件")
    ap.add_argument("--evidence", action="store_true",
                    help="附带把两端 sqlite 的落库行打出来")
    ap.add_argument("--our-appdata", default="", help="我方隔离实例的 APPDATA")
    ap.add_argument("--official-appdata", default="", help="官方数据 APPDATA")
    args = ap.parse_args(argv)

    print(f"官方 Flix 桌面端互通基线探测 · {time.strftime('%Y-%m-%dT%H:%M:%S%z')}")
    print(f"  设备面 {args.official} / Desktop API {args.official_api}"
          f"  （只读矩阵，除非显式 --send）")

    ours_rows = run_device_matrix("official", args.official)
    print_matrix("官方设备面（8891）逐字矩阵", ours_rows)
    api_rows = run_api_matrix("official-api", args.official_api)
    print_matrix("官方 Desktop API（8898）逐字矩阵", api_rows)

    if args.our:
        our_device = run_device_matrix("our", args.our)
        print_matrix(f"我方设备面（{args.our}）逐字矩阵", our_device)
    if args.our_api:
        our_api_rows = run_api_matrix("our-api", args.our_api)
        print_matrix(f"我方 Desktop API（{args.our_api}）逐字矩阵", our_api_rows)

    if args.send:
        for url in (args.official, args.official_api, args.our, args.our_api):
            if url:
                assert_loopback(url, writing=True)
        print_matrix("官方设备面写入探针（--send，会把 RD29-PROBE-ghost 写进官方设备表）",
                     run_write_matrix(args.official))
        do_to_official = args.to_official or not args.to_ours
        do_to_ours = args.to_ours or not args.to_official
        if do_to_ours:
            if not (args.our_fp and args.our_api):
                print("\n!! --send --to-ours 需要 --our-fp 与 --our-api", file=sys.stderr)
                return 2
            send_official_to_ours(args.our_fp, args.our_api, args.our_files)
        if do_to_official:
            if not (args.our_fp and args.official_fp):
                print("\n!! --send --to-official 需要 --our-fp 与 --official-fp",
                      file=sys.stderr)
                return 2
            send_ours_to_official(args.our_fp, args.official_fp, args.our_files,
                                  args.clipboard, args.official)

    if args.evidence:
        dump_evidence(args.our_appdata, args.official_appdata)

    print("\n提示：官方 /api/bubbles 恒为 []（只回内存视图），官方侧证据看 "
          "%APPDATA%\\com.ifreedomer\\flix\\db.sqlite 的 bubble_entities / "
          "text_contents / file_contents；我方侧看 <APPDATA>\\flixcli\\db.sqlite。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
