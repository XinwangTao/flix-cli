"""抽查 README 里对 OpenAI 兼容层的具体声明，是否真的实现了。

README 写得很详细，比如「system/developer -> 顶层 system」「max_completion_tokens」
「stream_options.include_usage」「thinking 放在 reasoning_content」。这些如果没实现，
用户照着接会踩坑。这里逐条打真网关验证。

令牌/端点从哪来：
  1. 环境变量 RD_GATEWAY_TOKEN / RD_GATEWAY_URL（CI、临时实例用）；
  2. 都没有时读本机 prefs 的 modelGateway 段——就是桌面端「模型共享」面板里
     可复制的那一对 token/port（%APPDATA%/flixcli/shared_preferences.json）。

红线：只打回环地址。端点在局域网/公网时一律拒绝执行（这是只读验收，不许把
请求发到对端或生产网关）。没有令牌、或端点不是回环 → 打印 ``[SKIP]`` 返回 0；
带 ``--strict``（CI 用）时 SKIP 也算失败，避免「没测」被当成「测过了」。
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
STRICT = "--strict" in sys.argv[1:]


def _prefs_gateway() -> dict:
    """本机 prefs 里的 modelGateway 段；读不到就返回空字典。"""
    try:
        sys.path.insert(0, str(ROOT / "src"))
        from flixcli.config import PREFS_PATH
    except Exception:  # noqa: BLE001 - 未安装/未建 src 时退回默认端点
        return {}
    try:
        return (json.loads(PREFS_PATH.read_text(encoding="utf-8"))
                .get("modelGateway") or {})
    except (OSError, ValueError):
        return {}


PREFS = _prefs_gateway()
TOKEN = (os.environ.get("RD_GATEWAY_TOKEN") or PREFS.get("token") or "").strip()
_DEFAULT_PORT = int(PREFS.get("port") or 18993)
BASE = (os.environ.get("RD_GATEWAY_URL")
        or f"http://127.0.0.1:{_DEFAULT_PORT}").rstrip("/")
MODEL = os.environ.get("RD_MODEL", "glm-5.3-flash")


def _skip(reason: str) -> int:
    print(f"[SKIP] {reason}")
    if STRICT:
        print("[FAIL] --strict：验收项没有真跑，不能算通过")
        return 1
    print("       复跑方法：设置 RD_GATEWAY_TOKEN（桌面端「模型共享」可复制）后重跑本脚本")
    return 0


_host = (urllib.parse.urlsplit(BASE).hostname or "").lower()
if _host not in LOOPBACK:
    raise SystemExit(_skip(f"端点 {BASE} 不是回环地址，拒绝把验收请求发出去"))
if not TOKEN:
    raise SystemExit(_skip("没有网关令牌：RD_GATEWAY_TOKEN 未设置，本机 prefs 也没有"))

results: list[tuple[str, bool, str]] = []


def record(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name:<30} {detail}", flush=True)


def post(payload: dict) -> tuple[int, dict | str]:
    body = json.dumps(payload).encode()
    request = urllib.request.Request(
        BASE + "/v1/chat/completions", data=body,
        headers={"authorization": f"Bearer {TOKEN}",
                 "content-type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=120) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def main() -> int:
    # 1) developer 角色应被当成 system
    status, data = post({
        "model": MODEL, "max_tokens": 24,
        "messages": [
            {"role": "developer", "content": "You always answer OK."},
            {"role": "user", "content": "say OK"},
        ]})
    ok = status == 200 and isinstance(data, dict) and data.get("choices")
    record("developer 角色可用", ok, f"HTTP {status}")

    # 2) max_completion_tokens 应被接受
    status, data = post({
        "model": MODEL, "max_completion_tokens": 24,
        "messages": [{"role": "user", "content": "hi"}]})
    record("max_completion_tokens 可用", status == 200, f"HTTP {status}")

    # 3) 响应形状：object / choices[].message / usage
    if isinstance(data, dict):
        shape_ok = (data.get("object", "").startswith("chat.completion")
                    and data.get("choices")
                    and "message" in data["choices"][0]
                    and "usage" in data)
        record("响应是 OpenAI 形状", bool(shape_ok),
               f"object={data.get('object')}")
        msg = (data.get("choices") or [{}])[0].get("message", {})
        has_text = bool(msg.get("content")) or bool(msg.get("reasoning_content"))
        record("正文或 thinking 至少有一个", has_text,
               f"content={bool(msg.get('content'))} "
               f"reasoning={bool(msg.get('reasoning_content'))}")

    # 4) stream_options.include_usage -> 流里应有 usage 事件
    body = json.dumps({
        "model": MODEL, "max_tokens": 24, "stream": True,
        "stream_options": {"include_usage": True},
        "messages": [{"role": "user", "content": "hi"}],
    }).encode()
    request = urllib.request.Request(
        BASE + "/v1/chat/completions", data=body,
        headers={"authorization": f"Bearer {TOKEN}",
                 "content-type": "application/json"})
    saw_usage = False
    saw_done = False
    try:
        with urllib.request.urlopen(request, timeout=120) as resp:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    saw_done = True
                    continue
                try:
                    chunk = json.loads(payload)
                except ValueError:
                    continue
                if chunk.get("usage"):
                    saw_usage = True
    except Exception as exc:  # noqa: BLE001
        record("include_usage 流式", False, f"{type(exc).__name__}: {exc}")
    else:
        record("include_usage 有 usage 事件", saw_usage, f"usage={saw_usage}")
        record("流以 [DONE] 结束", saw_done, f"done={saw_done}")

    # 5) image_url part 应被接受（不发真图，用一个 1x1 data URL）
    tiny = ("data:image/png;base64,"
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8"
            "z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
    status, data = post({
        "model": MODEL, "max_tokens": 16,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "what color?"},
            {"type": "image_url", "image_url": {"url": tiny}},
        ]}]})
    record("image_url part 可用", status == 200, f"HTTP {status}")

    # 6) tool_choice=none 不应下发工具（只验证不报错）
    status, data = post({
        "model": MODEL, "max_tokens": 16,
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [{"type": "function", "function": {
            "name": "noop", "description": "does nothing",
            "parameters": {"type": "object", "properties": {}}}}],
        "tool_choice": "none"})
    record("tool_choice=none 可用", status == 200, f"HTTP {status}")

    failed = [n for n, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} 通过")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
