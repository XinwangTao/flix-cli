"""Web send page (TCP 8892), mirroring the official Flix web client [§6].

安全模型（威胁模型见 docs/web-pin-threat-model.md）:

- 连接码在守护进程启动时轮换（prefs ``web_pin``），本版起为 **6 位**（10^6 种）。
  v2.7.1 及以前是 4 位（10^4 种）：红队实测 4.9 秒试完，且失败计数只盖住了
  ``/validate-code`` / ``GET /<pin>`` / ``/upload`` / ``/devices`` 四个入口，
  ``GET /ws?pin=`` 完全没有计数——每次新建连接猜一个就能无限打。
- 验码成功后只下发 HttpOnly 会话 cookie；连接码不再拼进任何 URL、页面脚本或后续
  请求，因此不会进浏览器历史、代理日志和访问日志。
- 所有入口（页面、``/ws``、``/upload``、``/send``、``/devices``、``/group*``）
  统一走同一个服务端失败计数：单 IP 连续失败 ``IP_FAIL_LIMIT`` 次锁
  ``IP_LOCKOUT_S``，外加全局 ``GLOBAL_FAIL_LIMIT`` 次/``GLOBAL_WINDOW_S`` 的失败
  预算（防换 IP 分布式爆破）。计数挂在 ``web.Application`` 上，换 TCP 连接、换
  aiohttp session 都绕不过去。
- 旧链接兼容：``GET /<4 位 PIN>`` 仍可进，但校验通过后立刻 302 到 ``/?legacy=1``
  并换成会话 cookie，页面提示改用新方式；新页面里不再出现连接码。
- ``POST /upload`` 整包上限 ``MAX_UPLOAD_BYTES``（默认 512 MB），超限 413。

定位：局域网明文 HTTP，PIN 面是「方便」不是「安全」。真正的身份鉴权在设备通道
（配对密钥 + HMAC 签名）上；这里只保证「能连到端口的人不能随便收/发文件、不能
在线把连接码试出来」。
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from typing import Callable

from aiohttp import WSMsgType, web

# -- 安全参数：全部写成常量，并写明为什么定成这个值 -------------------------
#
# 连接码长度。4 位只有 10^4 种，红队实测 4.9 秒试完（v2.7.1）；6 位是 10^6 种，
# 配合下面的限流，在线爆破在人类时间尺度上不可行。
PIN_LENGTH = 6
# 旧版（v2.7.1 及以前）的 4 位连接码。旧书签/旧打印链接要能进一次，所以保留
# 兼容入口；升版启动时 prefs 里的 4 位码会被换成 6 位，旧码只作为迁移入口接受。
PIN_LEGACY_LENGTH = 4

# 单来源 IP 连续失败 5 次 → 锁 5 分钟。按单 IP 算：10^6 次猜测 / 5 次每 5 分钟
# ≈ 694 天，而局域网里攻击者能拿到的源 IP 很少（自身地址 + 少量别名）。
IP_FAIL_LIMIT = 5
IP_LOCKOUT_S = 300.0

# 全局失败预算：所有来源合计每分钟最多 20 次失败，防「换 IP 分布式爆破」。
# 10^6 / 20 每分钟 ≈ 34.7 天不间断，期间受害者一定能在页面/日志上看到 429。
GLOBAL_FAIL_LIMIT = 20
GLOBAL_WINDOW_S = 60.0

# 会话 cookie：验码成功换一个随机 token（HttpOnly + SameSite=Lax）。
# 12 小时覆盖一个办公日；过期或被轮换后必须重新验码。
SESSION_COOKIE = "flix_web_session"
SESSION_TTL_S = 12 * 3600.0

# 上传整包上限（multipart 总字节数）。512 MB 够传 4K 视频片段，同时避免「无上限
# -> 一个请求打满磁盘」。需要更大就在调用处传 max_upload_bytes。
MAX_UPLOAD_BYTES = 512 * 1024 * 1024

# JSON 接口（/validate-code、/send）的请求体上限。这两个接口只需要几十字节，
# 不能跟着上传上限走：aiohttp 的 client_max_size 是全 app 的，若只靠它，一个
# 512 MB 的 JSON body 打到 /validate-code 就会占住 512 MB 内存（自己引入的 DoS）。
JSON_BODY_MAX_BYTES = 64 * 1024


class AuthThrottle:
    """服务端失败计数：按来源 IP 锁 + 全局失败预算。

    状态挂在 ``web.Application`` 上（不是请求/连接对象），所以换连接绕不过去。
    v2.7.1 的漏洞正是：``/ws?pin=`` 每个请求新建连接、且没有进入失败计数；本类
    由所有入口共用，任何入口的失败都计入同一份状态。
    """

    def __init__(self, *, ip_limit: int = IP_FAIL_LIMIT,
                 ip_lock_s: float = IP_LOCKOUT_S,
                 global_limit: int = GLOBAL_FAIL_LIMIT,
                 global_window_s: float = GLOBAL_WINDOW_S,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.ip_limit = ip_limit
        self.ip_lock_s = ip_lock_s
        self.global_limit = global_limit
        self.global_window_s = global_window_s
        self._clock = clock
        self._fails: dict[str, tuple[int, float]] = {}  # ip -> (连败次数, 锁定到期)
        self._global: list[float] = []                  # 窗口内的失败时刻

    # -- 查询 -------------------------------------------------------------
    def locked(self, remote: str) -> bool:
        rec = self._fails.get(remote)
        return bool(rec and rec[1] > self._clock())

    def global_locked(self) -> bool:
        self._prune_global()
        return len(self._global) >= self.global_limit

    # -- 记账 -------------------------------------------------------------
    def record_failure(self, remote: str) -> None:
        now = self._clock()
        n, until = self._fails.get(remote, (0, 0.0))
        if until and until <= now:
            # 上一轮锁定已过期：连败重新计，避免「锁过期后第 1 次失败又被锁」。
            n, until = 0, 0.0
        n += 1
        if n >= self.ip_limit:
            until = now + self.ip_lock_s
        self._fails[remote] = (n, until)
        self._global.append(now)
        self._prune_global()

    def reset(self, remote: str) -> None:
        """验码成功：清掉该 IP 的连败计数（不等窗口自然过期）。

        全局预算不清：成功一次不应该把攻击者已经消耗的失败额度还回去。
        """
        self._fails.pop(remote, None)

    def _prune_global(self) -> None:
        if not self._global:
            return
        cutoff = self._clock() - self.global_window_s
        while self._global and self._global[0] <= cutoff:
            self._global.pop(0)


# -- 连接码 ----------------------------------------------------------------

def _ensure_pin(store) -> tuple[str, str | None]:
    """返回 (当前 6 位连接码, 兼容用的老 4 位连接码或 None)。

    prefs 里还是 4 位（v2.7.1 及以前生成）时，启动即换成 6 位并把老值记下来：
    老链接还能进一次，但页面会提示改用新方式。非数字/异常长度一律升级。
    """
    cur = str(store.own_web_pin() or "")
    if len(cur) == PIN_LENGTH and cur.isdigit():
        return cur, None
    legacy = cur if (len(cur) == PIN_LEGACY_LENGTH and cur.isdigit()) else None
    new = "".join(secrets.choice("0123456789") for _ in range(PIN_LENGTH))
    store.set_pref("web_pin", new)
    return new, legacy


PAGE = """<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Flix 网页版</title>
<style>
body{font-family:system-ui;background:#111;color:#eee;margin:0;display:flex;
flex-direction:column;height:100vh}
.banner{display:none;margin:10px 12px 0;padding:10px 12px;border-radius:8px;
background:#3a2f12;border:1px solid #7a5c14;font-size:13px;line-height:1.5}
.banner button{margin-top:6px;padding:4px 10px;font-size:12px}
.chat{flex:1;overflow-y:auto;padding:16px;display:flex;flex-direction:column;gap:8px}
.bubble{max-width:70%;padding:8px 12px;border-radius:10px;word-break:break-all}
.left{background:#2a2a2a;align-self:flex-start}
.right{background:#0a84ff;align-self:flex-end}
.meta{font-size:11px;opacity:.6;margin-bottom:2px}
.footer{display:flex;gap:8px;padding:12px;border-top:1px solid #333;flex-wrap:wrap}
.footer input[type=text]{flex:1;min-width:140px;padding:10px;border-radius:5px;
border:1px solid #ccc;background:#1c1c1c;color:#eee;font-size:16px}
select,input[type=file]{padding:8px;border-radius:5px;background:#1c1c1c;color:#eee}
button{padding:10px 20px;border:none;border-radius:5px;background:#007bff;
color:#fff;font-size:15px;cursor:pointer}
</style></head><body>
<div class="banner" id="legacy"><b>你正在用旧链接进入。</b>
连接码曾出现在这个页面的 URL 里，可能留在浏览器历史或服务端日志中。
建议下次直接打开站点根路径 <code>/</code> 输入连接码：新流程只用会话 cookie，
连接码不再进入 URL。
<button onclick="document.getElementById('legacy').style.display='none'">知道了</button>
</div>
<div class="chat" id="chat"></div>
<div class="footer">
<select id="dev"><option value="">本机</option></select>
<input type="text" id="msg" placeholder="消息…（选设备=发给该设备）" autofocus>
<input type="file" id="file" multiple style="display:none">
<button onclick="document.getElementById('file').click()">文件</button>
<button id="send">发送</button>
</div>
<p style="text-align:center;margin:6px 0"><a id="glink" href="/group"
style="color:#7ab8ff">群聊视图 →</a></p>
<script>
if (new URLSearchParams(location.search).get('legacy'))
  document.getElementById('legacy').style.display = 'block';
// 会话鉴权：连接码不在这张页面里，也不拼进下面任何 URL。
fetch('/devices', {credentials: 'same-origin'}).then(r => r.json()).then(j => {
  const sel = document.getElementById('dev');
  for (const d of j.devices) {
    const o = document.createElement('option');
    o.value = d.fingerprint; o.textContent = d.alias || d.fingerprint.slice(0, 8);
    sel.appendChild(o);
  }
});
const ws = new WebSocket((location.protocol==='https:'?'wss://':'ws://')+location.host+'/ws');
const chat = document.getElementById('chat');
function add(t, right, meta){
  const d=document.createElement('div');d.className='bubble '+(right?'right':'left');
  if(meta){const m=document.createElement('div');m.className='meta';m.textContent=meta;
    d.appendChild(m);}
  d.appendChild(document.createTextNode(t));chat.appendChild(d);chat.scrollTop=chat.scrollHeight;}
ws.onmessage = e => { if (e.data === 'refresh') location.reload(); else add(e.data, false); };
async function sendText(){
  const i=document.getElementById('msg');const v=i.value.trim();if(!v)return;
  const to=document.getElementById('dev').value;
  if(!to){ws.send(v);add(v,true,'本机');i.value='';return;}
  const r=await fetch('/send',{method:'POST',credentials:'same-origin',
    headers:{'Content-Type':'application/json'},body:JSON.stringify({to,text:v})});
  const j=await r.json().catch(()=>({}));
  add(v,true,(j.ok?'已送达 ':'失败 ')+JSON.stringify(j).slice(0,60));i.value='';
}
document.getElementById('send').onclick = sendText;
document.getElementById('msg').addEventListener('keydown', e=>{if(e.key==='Enter')sendText();});
document.getElementById('file').addEventListener('change', async e=>{
  const to=document.getElementById('dev').value;
  for (const f of e.target.files) {
    const fd = new FormData(); fd.append('file', f);
    if (to) fd.append('to', to);
    const r = await fetch('/upload', {method:'POST', credentials:'same-origin', body: fd});
    const j = await r.json().catch(()=>({}));
    add(f.name + (r.ok ? ' ✓' : ' ✗') + (to && j.ok ? ' → 已转发设备' : ''), !!to,
        to ? '发往所选设备' : '本机');
  }
  e.target.value='';
});
</script></body></html>"""

INDEX = """<!doctype html>
<html lang="zh"><head><meta charset="utf-8"><title>Flix 网页版</title>
<style>body{font-family:system-ui;background:#111;color:#eee;display:flex;
flex-direction:column;align-items:center;justify-content:center;height:100vh;margin:0}
h1{margin-bottom:8px}p.tip{opacity:.65;font-size:13px;margin:0 0 20px}
.row{display:flex;gap:10px}
input{width:56px;height:72px;font-size:36px;text-align:center;border-radius:8px;
border:1px solid #444;background:#1c1c1c;color:#eee}
button{margin-top:28px;padding:12px 48px;border:none;border-radius:8px;
background:#007bff;color:#fff;font-size:18px;cursor:pointer}</style></head>
<body onload="document.getElementById('i0').focus()">
<h1>输入连接码</h1>
<p class="tip">6 位数字，见电脑端启动日志 / 桌面窗口</p>
<form onsubmit="return go(event)"><div class="row">
""" + "".join(
    f'<input id="i{i}" type="text" inputmode="numeric" maxlength="1" '
    f'oninput="next({i})" onkeydown="back(event,{i})">' for i in range(PIN_LENGTH)
) + f"""</div><button type="submit">连接</button></form>
<p id="err" style="color:#f66"></p>
<script>
const PIN_LEN = {PIN_LENGTH};
function next(i){{const e=document.getElementById('i'+i);
if(e.value.length===1&&i<PIN_LEN-1)document.getElementById('i'+(i+1)).focus();
if([...document.querySelectorAll('input')].every(x=>x.value))
document.querySelector('form').requestSubmit();}}
function back(e,i){{if(e.key==='Backspace'&&!e.target.value&&i>0)
document.getElementById('i'+(i-1)).focus();}}
async function go(ev){{ev.preventDefault();
const code=[...document.querySelectorAll('input')].map(x=>x.value).join('');
const r=await fetch('/validate-code',{{method:'POST',credentials:'same-origin',
headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{code}})}});
if(r.ok){{const j=await r.json().catch(()=>({{}}));
  location.href = j.legacy ? '/?legacy=1' : '/';}}
else if(r.status===429){{document.getElementById('err').textContent='错误过多，请稍后再试';}}
else{{document.getElementById('err').textContent='连接码错误，请重新输入';}}
return false;}}
</script></body></html>"""


GROUP_LIST = """<!doctype html>
<html lang="zh"><head><meta charset="utf-8"><title>Flix 群聊</title>
<style>body{font-family:system-ui;background:#111;color:#eee;max-width:720px;
margin:0 auto;padding:24px}a{color:#7ab8ff;text-decoration:none;font-size:18px;
display:block;padding:10px 14px;background:#1c1c1c;border-radius:8px;margin:8px 0}
</style></head><body><h2>群聊视图</h2><div id="gs">加载中…</div>
<script>
fetch('/group/json', {credentials:'same-origin'}).then(r => r.json()).then(j => {
  const gs = document.getElementById('gs');
  gs.innerHTML = j.groups.map(g =>
    `<a href="/group/${g.id}">${g.name} <small>(${g.members} 成员)</small></a>`
  ).join('') || '(无群组)';
});
</script></body></html>"""

GROUP_PAGE = """<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Flix 群聊</title>
<style>
body{font-family:system-ui;background:#111;color:#eee;margin:0;display:flex;
flex-direction:column;height:100vh}
.chat{flex:1;overflow-y:auto;padding:16px;display:flex;flex-direction:column;gap:8px}
.bubble{max-width:75%;padding:8px 12px;border-radius:10px;word-break:break-all}
.left{background:#2a2a2a;align-self:flex-start}
.right{background:#0a84ff;align-self:flex-end}
.meta{font-size:11px;opacity:.6;margin-bottom:2px}
.footer{display:flex;gap:8px;padding:12px;border-top:1px solid #333}
.footer input[type=text]{flex:1;padding:10px;border-radius:5px;border:1px solid #ccc;
background:#1c1c1c;color:#eee;font-size:16px}
button{padding:10px 20px;border:none;border-radius:5px;background:#007bff;
color:#fff;font-size:15px;cursor:pointer}
</style></head><body>
<div class="chat" id="chat"></div>
<div class="footer">
<input type="text" id="gmsg" placeholder="发言到群…" autofocus>
<button id="gsend">发送</button>
</div>
<script>
const GID = location.pathname.split('/')[2];
const chat = document.getElementById('chat');
let after = 0;
function add(who, text, self, tm){
  const d = document.createElement('div');
  d.className = 'bubble ' + (self ? 'right' : 'left');
  const m = document.createElement('div'); m.className = 'meta';
  m.textContent = who + ' · ' + new Date(tm).toLocaleTimeString();
  d.appendChild(m); d.appendChild(document.createTextNode(text));
  chat.appendChild(d); chat.scrollTop = chat.scrollHeight;
}
async function poll(){
  try {
    const r = await fetch(`/group/${GID}/data?after=${after}`, {credentials:'same-origin'});
    if (!r.ok) return;
    const j = await r.json();
    for (const it of j.items){
      add(it.who, it.text, it.self, it.time);
      after = Math.max(after, it.time);
    }
  } catch (e) {}
}
async function gsend(){
  const i = document.getElementById('gmsg'); const v = i.value.trim();
  if (!v) return;
  await fetch('/send', {method:'POST', credentials:'same-origin',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({to: 'group:' + GID, text: v})});
  i.value = ''; setTimeout(poll, 800);
}
document.getElementById('gsend').onclick = gsend;
document.getElementById('gmsg').addEventListener('keydown',
  e => { if (e.key === 'Enter') gsend(); });
setInterval(poll, 3000); poll();
</script></body></html>"""


def make_web_app(store, ident: dict, on_web_text: Callable[[str], None],
                 save_dir_fn, channel_port: int,
                 send_text_fn=None, *,
                 max_upload_bytes: int = MAX_UPLOAD_BYTES,
                 session_ttl_s: float = SESSION_TTL_S,
                 ) -> tuple[web.Application, Callable[[str], None]]:
    """Web app + push_text(ws_text) callback for pushing text into open sockets.

    The page is meant for OTHER devices: a visitor enters the PIN, then their
    text lands in our store via on_web_text and their files in save_dir_fn().
    send_text_fn (daemon's resolver) enables the page to send to remote
    devices and groups, turning the web view into a full client UI.

    鉴权：验码成功后浏览器只带 HttpOnly 会话 cookie；``?pin=`` / ``/<pin>``
    仍被接受（旧链接/旧客户端的迁移入口），但新页面不生成这种 URL。
    """
    from . import DEVICE_PORT

    app = web.Application(client_max_size=max_upload_bytes)
    app["throttle"] = AuthThrottle()
    app["sessions"] = {}   # token -> 过期时刻（monotonic）
    app["sockets"] = {}    # WebSocketResponse -> 会话 token（"" = 旧式 pin 连接）
    app["pin"], app["legacy_pin"] = _ensure_pin(store)

    def push_text(text: str) -> None:
        for ws in list(app["sockets"]):
            if not ws.closed:
                asyncio.ensure_future(ws.send_str(text))

    # -- 会话与鉴权 -------------------------------------------------------
    def _prune_sessions() -> None:
        now = time.monotonic()
        for tok, exp in list(app["sessions"].items()):
            if exp <= now:
                app["sessions"].pop(tok, None)

    def _session_valid(token: str | None) -> bool:
        if not token:
            return False
        exp = app["sessions"].get(token)
        if exp is None:
            return False
        if exp <= time.monotonic():
            app["sessions"].pop(token, None)
            return False
        return True

    def _issue_session() -> str:
        token = secrets.token_urlsafe(32)
        app["sessions"][token] = time.monotonic() + session_ttl_s
        _prune_sessions()
        return token

    def _refresh_auth_state() -> None:
        """连接码被外部轮换（prefs 改动）→ 作废全部会话并断开 WebSocket。

        守护进程每次启动都会生成新连接码；运维/测试脚本会直接改 prefs 轮换。
        轮换后旧 cookie 必须立刻失效，否则「换码」只是安慰剂。
        """
        cur = str(store.own_web_pin() or "")
        if cur == app["pin"]:
            return
        new_pin, legacy = _ensure_pin(store)
        app["pin"], app["legacy_pin"] = new_pin, legacy
        app["sessions"].clear()
        for sock in list(app["sockets"]):
            if not sock.closed:
                asyncio.ensure_future(sock.close(code=4001,
                                                 message=b"pin-rotated"))

    def _pin_matches(candidate) -> bool:
        if not isinstance(candidate, str) or not candidate:
            return False
        cand = candidate.encode("utf-8", "ignore")
        current = app["pin"].encode("utf-8", "ignore")
        ok = hmac.compare_digest(cand, current)
        if not ok and app["legacy_pin"]:
            ok = hmac.compare_digest(cand, app["legacy_pin"].encode("utf-8"))
        return ok

    def _is_legacy(candidate) -> bool:
        return (isinstance(candidate, str)
                and len(candidate) == PIN_LEGACY_LENGTH
                and candidate == app["legacy_pin"])

    def _looks_like_code(candidate) -> bool:
        """像连接码的候选（4/6 位纯数字）才计入失败预算。

        浏览器会顺手请求 ``/favicon.ico``、扫描器会乱打路径；那些不是「猜连接码」，
        记进失败计数只会把同一 IP 后面的真人锁死（可用性事故），所以不计。
        """
        return (isinstance(candidate, str) and candidate.isdigit()
                and len(candidate) in (PIN_LEGACY_LENGTH, PIN_LENGTH))

    def auth_status(request: web.Request, supplied: str | None = None) -> str:
        """所有入口共用的一份判决：'session' | 'pin' | 'legacy-pin' | 'throttled' | 'denied'。

        - 已登录会话直接放行（不再消耗失败额度，也不用因为别人爆破而把自己锁死）。
        - 限流在验码之前判：锁定期间连正确的连接码也返回 429，避免「正确码能过」
          给爆破者当试金石；代价是同时段内同 IP 的真人也要等（局域网单机场景
          可接受）。
        - 失败计数挂在 app 上、按来源 IP：换连接、换 session 都绕不过去。
        """
        _refresh_auth_state()
        if _session_valid(request.cookies.get(SESSION_COOKIE)):
            return "session"
        throttle: AuthThrottle = app["throttle"]
        remote = request.remote or "?"
        if throttle.locked(remote) or throttle.global_locked():
            return "throttled"
        if supplied is None:
            supplied = request.match_info.get("pin") or request.query.get("pin")
        if _pin_matches(supplied):
            throttle.reset(remote)
            return "legacy-pin" if _is_legacy(supplied) else "pin"
        if _looks_like_code(supplied):
            throttle.record_failure(remote)
        return "denied"

    def _set_session_cookie(resp: web.StreamResponse, token: str) -> None:
        resp.set_cookie(SESSION_COOKIE, token, max_age=int(session_ttl_s),
                        httponly=True, samesite="Lax", path="/")

    def _unauthorized() -> web.Response:
        return web.json_response({"ok": False, "error": "unauthorized"},
                                 status=401)

    def _throttled() -> web.Response:
        return web.json_response(
            {"ok": False, "error": "too-many-attempts",
             "retry_after": int(IP_LOCKOUT_S)},
            status=429, headers={"Retry-After": str(int(IP_LOCKOUT_S))})

    async def _read_json_small(request: web.Request):
        """读 JSON 接口的小请求体。返回 (payload, 错误响应)。

        两条闸：Content-Length 超 JSON_BODY_MAX_BYTES 直接 413；没有长度
        （chunked）就只读上限 + 1 字节来判断——绝不为这类接口缓冲整包。
        """
        if (request.content_length is not None
                and request.content_length > JSON_BODY_MAX_BYTES):
            return None, web.json_response(
                {"ok": False, "error": "body-too-large"}, status=413)
        try:
            raw = await request.content.read(JSON_BODY_MAX_BYTES + 1)
        except Exception:
            return None, web.json_response(
                {"ok": False, "error": "bad-request"}, status=400)
        if len(raw) > JSON_BODY_MAX_BYTES:
            return None, web.json_response(
                {"ok": False, "error": "body-too-large"}, status=413)
        try:
            payload = json.loads(raw or b"null")
        except ValueError:
            return None, web.json_response(
                {"ok": False, "error": "bad-request"}, status=400)
        if not isinstance(payload, dict):
            return None, web.json_response(
                {"ok": False, "error": "bad-request"}, status=400)
        return payload, None

    # -- HTTP 入口 --------------------------------------------------------
    async def index(request: web.Request) -> web.Response:
        _refresh_auth_state()
        if _session_valid(request.cookies.get(SESSION_COOKIE)):
            return web.Response(text=PAGE, content_type="text/html",
                                charset="utf-8")
        return web.Response(text=INDEX, content_type="text/html", charset="utf-8")

    async def validate(request: web.Request) -> web.Response:
        payload, bad = await _read_json_small(request)
        if bad is not None:
            return bad
        supplied = payload.get("code")
        status = auth_status(request, supplied)
        if status == "throttled":
            return _throttled()
        if status == "denied":
            return _unauthorized()
        # 已登录再提交一次正确的码：换一张新会话，不算失败（不误伤真人）。
        token = _issue_session()
        resp = web.json_response({"ok": True, "legacy": status == "legacy-pin"})
        _set_session_cookie(resp, token)
        return resp

    async def favicon(request: web.Request) -> web.Response:
        # 浏览器自动请求；没有这个路由会落到 /{pin} 兜底并 302，白白打扰一次。
        return web.Response(status=204)

    async def app_page(request: web.Request) -> web.Response:
        """旧式 ``GET /<pin>``：校验通过后立刻换成 cookie 并跳回 ``/``。

        连接码只在这一次请求的 URL 里出现；之后的页面/接口都不带它。失败（含被
        限流）一律 302 回登录页，不给爆破者 401/429 的区分信号。
        """
        status = auth_status(request)
        if status in ("pin", "legacy-pin"):
            token = _issue_session()
            target = "/?legacy=1" if status == "legacy-pin" else "/"
            resp = web.HTTPFound(target)
            _set_session_cookie(resp, token)
            return resp
        raise web.HTTPFound("/")

    async def ws_handler(request: web.Request) -> web.WebSocketResponse:
        status = auth_status(request)
        if status == "throttled":
            return _throttled()
        if status == "denied":
            raise web.HTTPUnauthorized()
        token = (request.cookies.get(SESSION_COOKIE)
                 if status == "session" else "")
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)
        app["sockets"][ws] = token or ""
        expiring = None
        if token:
            # 会话过期后服务端主动断开，不让旧页面一直挂着发消息。
            expiring = asyncio.ensure_future(_expire_socket(ws, token))
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    text = msg.data.strip()
                    if text:
                        _refresh_auth_state()
                        if token and not _session_valid(token):
                            break
                        on_web_text(text)
        finally:
            app["sockets"].pop(ws, None)
            if expiring is not None:
                expiring.cancel()
        return ws

    async def _expire_socket(ws: web.WebSocketResponse, token: str) -> None:
        exp = app["sessions"].get(token)
        delay = 0.0 if exp is None else max(0.0, exp - time.monotonic())
        try:
            await asyncio.sleep(delay)
            if not ws.closed:
                await ws.close(code=4001, message=b"session-expired")
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def upload(request: web.Request) -> web.Response:
        status = auth_status(request)
        if status == "throttled":
            return _throttled()
        if status == "denied":
            return _unauthorized()
        # Content-Length 能提前判死一批；没有长度（chunked）的由 aiohttp 的
        # client_max_size 在读体时兜住（同一个上限常量）。
        if (request.content_length is not None
                and request.content_length > max_upload_bytes):
            return web.json_response(
                {"ok": False, "error": "file-too-large",
                 "limit": max_upload_bytes}, status=413)
        saved = []
        target = ""
        tmps: list[Path] = []
        # 只接受 multipart：否则 request.multipart() 会抛 ValueError 变成 500。
        if not request.content_type.startswith("multipart/"):
            return web.json_response({"ok": False, "error": "bad-request"},
                                     status=400)
        try:
            reader = await request.multipart()
            while part := await reader.next():
                if part.name == "to":
                    target = (await part.text()).strip()
                    continue
                if part.name != "file":
                    continue
                dest_dir = Path(save_dir_fn()).resolve()
                dest_dir.mkdir(parents=True, exist_ok=True)
                # Never trust the multipart filename: aiohttp only strips a
                # leading slash, so "../../evil.txt" would otherwise escape.
                clean = os.path.basename((part.filename or "").replace("\\", "/"))
                if not clean or clean in (".", "..") or ":" in clean:
                    return web.json_response(
                        {"ok": False, "error": "bad-filename",
                         "detail": part.filename}, status=400)
                dest = (dest_dir / clean).resolve()
                if dest.parent != dest_dir:
                    return web.json_response(
                        {"ok": False, "error": "bad-filename",
                         "detail": part.filename}, status=400)
                tmp = dest.with_name(dest.name + ".flixdownload")
                tmps.append(tmp)
                size = 0
                with open(tmp, "wb") as f:
                    while chunk := await part.read_chunk(256 * 1024):
                        f.write(chunk)
                        size += len(chunk)
                os.replace(tmp, dest)
                tmps.pop()
                entry = {"name": clean, "size": size, "path": str(dest)}
                if target:
                    from .files import send_file
                    from .routing import resolve_target
                    ip, port, fp = resolve_target(store, target)
                    if ip:
                        r = await send_file(ip, str(dest),
                                            from_fp=ident["fingerprint"], to_fp=fp,
                                            port=port or DEVICE_PORT)
                        entry["forwarded"] = bool(r.get("ok"))
                    else:
                        entry["forwarded"] = False
                saved.append(entry)
        except web.HTTPRequestEntityTooLarge:
            # 中途超限：清掉半截文件再 413。
            for tmp in tmps:
                try:
                    tmp.unlink()
                except OSError:
                    pass
            return web.json_response(
                {"ok": False, "error": "file-too-large",
                 "limit": max_upload_bytes}, status=413)
        return web.json_response({"ok": True, "saved": saved})

    async def devices_json(request: web.Request) -> web.Response:
        status = auth_status(request)
        if status == "throttled":
            return _throttled()
        if status == "denied":
            return _unauthorized()
        return web.json_response({"devices": [
            {"fingerprint": d["fingerprint"],
             "alias": d.get("alias") or d["fingerprint"][:8]}
            for d in store.visible_devices(own=ident["fingerprint"])]})

    async def send_post(request: web.Request) -> web.Response:
        payload, bad = await _read_json_small(request)
        if bad is not None:
            return bad
        status = auth_status(request, payload.get("pin"))
        if status == "throttled":
            return _throttled()
        if status == "denied":
            return _unauthorized()
        to = str(payload.get("to", ""))
        text = str(payload.get("text", "")).strip()
        if not text:
            return web.json_response({"ok": False, "error": "empty"})
        if to.startswith("group:"):
            from .groupchat import send_group_text
            return web.json_response(
                await send_group_text(store, ident, to[6:], text))
        if not send_text_fn:
            return web.json_response({"ok": False, "error": "no-route"})
        return web.json_response(await send_text_fn(to, text))

    # -- group transcript view (read-only; same PIN/session auth) ---------
    async def group_list_page(request: web.Request) -> web.Response:
        if auth_status(request) not in ("session", "pin", "legacy-pin"):
            raise web.HTTPFound("/")
        return web.Response(text=GROUP_LIST, content_type="text/html",
                            charset="utf-8")

    async def group_json(request: web.Request) -> web.Response:
        status = auth_status(request)
        if status == "throttled":
            return _throttled()
        if status == "denied":
            return _unauthorized()
        return web.json_response({"groups": [
            {"id": g["id"], "name": g["name"], "members": len(g["members"])}
            for g in store.groups()]})

    async def group_page(request: web.Request) -> web.Response:
        if auth_status(request) not in ("session", "pin", "legacy-pin"):
            raise web.HTTPFound("/")
        return web.Response(text=GROUP_PAGE, content_type="text/html",
                            charset="utf-8")

    async def group_data(request: web.Request) -> web.Response:
        status = auth_status(request)
        if status == "throttled":
            return _throttled()
        if status == "denied":
            return _unauthorized()
        from .groupchat import find_group
        g = find_group(store, request.match_info["gid"])
        if not g:
            return web.json_response({"error": "no-group"}, status=404)
        try:
            after = int(request.query.get("after", "0"))
        except ValueError:
            after = 0
        aliases = {d["fingerprint"]: d.get("alias") or d["fingerprint"][:8]
                   for d in store.devices()}
        me = ident["fingerprint"]
        items = []
        for m in store.group_history(g["id"], 50):
            if m["time"] <= after:
                continue
            c = m.get("content", "")
            if not isinstance(c, str):
                c = f"[文件 {c.get('name', '?')}]"
            items.append({"time": m["time"], "self": m["from"] == me,
                          "who": ("我" if m["from"] == me
                                  else aliases.get(m["from"], m["from"][:8])),
                          "text": c})
        items.sort(key=lambda x: x["time"])
        return web.json_response({"items": items})

    app.router.add_get("/", index)
    app.router.add_post("/validate-code", validate)
    # these must register before the /{pin} catch-all
    app.router.add_get("/group", group_list_page)
    app.router.add_get("/group/json", group_json)
    app.router.add_get("/group/{gid}", group_page)
    app.router.add_get("/group/{gid}/data", group_data)
    app.router.add_get("/devices", devices_json)
    app.router.add_post("/send", send_post)
    app.router.add_get("/ws", ws_handler)
    app.router.add_post("/upload", upload)
    app.router.add_get("/favicon.ico", favicon)
    app.router.add_get("/{pin}", app_page)
    return app, push_text
