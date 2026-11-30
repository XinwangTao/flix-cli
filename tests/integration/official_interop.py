"""官方 Flix 客户端互通验证（需要真机 + adb forward）。

用法（Lead 已实测通过）：
    adb -s <serial> forward tcp:18892 tcp:8892      # 官方 Android 端监听 8892
    python tests/integration/official_interop.py

为什么单独放一个脚本：官方客户端只存在于真机，CI 跑不了；但互通是我们对用户的
承诺，所以把「怎么验」固化成可复现命令，而不是只留在口头。

三条基线（2026-11-30 实测，见 docs/interop-v2.8.0.md）：
  * GET /                    -> 404 "Route not found"（它不是 HTTP 目录服务）
  * POST /ping_v2            -> 200，body = 它自己 deviceModal 再包一层 JSON 字符串
  * POST /bubble             -> 200 "received bubble"
  * POST /intent clipboard   -> 200 "{0: success}"
  * POST /intent askPairDevice（**故意带错配对码**）-> 200 "{0: success}"
      —— 官方不校验 verifyCode，这正是「局域网自动配对」能与官方互通的前提
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
import urllib.error
import urllib.request

DEFAULT_BASE = "http://127.0.0.1:18892"
SELF_FP = "00000000-0000-4000-8000-000000000001"


def post(base: str, path: str, payload: dict) -> tuple[int, str]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        base + path, data=data,
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=DEFAULT_BASE,
                    help="官方客户端地址（先 adb forward tcp:18892 tcp:8892）")
    args = ap.parse_args()
    base = args.base.rstrip("/")
    checks: list[tuple[str, bool, str]] = []

    def record(name: str, ok: bool, detail: str) -> None:
        checks.append((name, ok, detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name:<22} {detail[:110]}")

    modal = {"deviceModal": {
        "alias": "interop-probe", "deviceModel": "Windows",
        "deviceType": "desktop", "fingerprint": SELF_FP, "port": 8891,
        "version": 127, "ip": "", "host": "", "from": "manual",
        "os": "windows"}}
    status, body = post(base, "/ping_v2", modal)
    record("ping_v2", status == 200 and "fingerprint" in body,
           f"HTTP {status} {body[:80]}")

    peer_fp = ""
    try:
        peer_fp = json.loads(json.loads(body))["fingerprint"]
    except Exception:  # noqa: BLE001
        peer_fp = ""

    now = int(time.time() * 1000)
    bubble = {"id": str(uuid.uuid4()), "from": SELF_FP, "to": peer_fp,
              "type": 0, "content": "interop-probe", "time": now,
              "groupId": ""}
    status, body = post(base, "/bubble", bubble)
    record("bubble", status == 200 and "received bubble" in body,
           f"HTTP {status} {body[:60]}")

    # 官方对重复的剪贴板内容回 `{311: clipboard data is repeat}`（去重）。
    # 这是正常语义，不是失败；所以这里用唯一内容，并同时接受 311。
    clip_text = f"interop-probe-{uuid.uuid4().hex[:8]}"
    clip = {"deviceId": SELF_FP, "bubbleId": "", "action": "clipboard",
            "extra": {"text": json.dumps({"text": clip_text, "time": now})}}
    status, body = post(base, "/intent", clip)
    if "311" in body:
        status, body = post(base, "/intent", {
            "deviceId": SELF_FP, "bubbleId": "", "action": "clipboard",
            "extra": {"text": json.dumps({
                "text": clip_text + "-retry", "time": now})}})
    record("intent clipboard", status == 200 and "success" in body,
           f"HTTP {status} {body[:60]}（311=重复内容，官方去重）")

    ask = {"deviceId": SELF_FP, "bubbleId": "", "action": "askPairDevice",
           "extra": {"verifyDevice": peer_fp, "verifyCode": "0000"}}
    status, body = post(base, "/intent", ask)
    record("askPairDevice(错码)", status == 200 and "success" in body,
           f"HTTP {status} {body[:60]} —— 官方不校验配对码")

    # --- /file 双向（官方协议 §9）：先发 type=3 气泡（id == meta.resourceId），
    #     再 POST /file?share_id=&file_name= 送裸字节。
    import http.client
    from urllib.parse import quote

    payload = b"flix-cli interop file\n"
    rid = str(uuid.uuid4())
    fname = "interop-probe.txt"
    file_bubble = {
        "id": rid, "from": SELF_FP, "to": peer_fp, "type": 3,
        "groupId": None, "time": int(time.time() * 1000),
        "content": {
            "state": 2, "progress": 0.0, "speed": 0, "receiveBytes": 0,
            "meta": {"name": fname, "mimeType": "text/plain",
                     "nameWithSuffix": fname, "androidContentUri": "",
                     "size": len(payload), "width": 0, "height": 0,
                     "resourceId": rid},
            "waitingForAccept": True,
        },
    }
    status, body = post(base, "/bubble", file_bubble)
    record("file bubble(type=3)", status == 200 and "received bubble" in body,
           f"HTTP {status} {body[:50]}")

    host = base.split("//", 1)[1]
    if "/" in host:
        host = host.split("/", 1)[0]
    hostname, _, port_s = host.partition(":")
    conn = http.client.HTTPConnection(hostname, int(port_s or 80), timeout=20)
    path = (f"/file?share_id={quote(rid)}&file_name={quote(fname)}"
            f"&mode=Instance+of+%27FileMode%27")
    conn.request("POST", path, body=payload,
                 headers={"Content-Type": "application/octet-stream"})
    resp = conn.getresponse()
    fbody = resp.read().decode("utf-8", "replace")
    conn.close()
    record("file 上传", resp.status == 200, f"HTTP {resp.status} {fbody[:60]}")

    failed = [n for n, ok, _ in checks if not ok]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} 通过")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
