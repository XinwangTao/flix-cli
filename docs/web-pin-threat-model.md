# `/web` 上传面的威胁模型（v2.7.2）

> 一句话：PIN 面是局域网里的「方便门禁」，不是安全边界。本版把连接码从 4 位换成
> 6 位、把连接码从 URL 里拿掉、把限流做成服务端状态，让「能连到端口」不再等于
> 「能收发文件、能在线把码试出来」。
>
> 全部结论来自红队第二轮真跑 PoC（`.tmp/adversarial-review-v2.7.1.md` F 节，
> 脚本 `.tmp/rt2-web.py`），不是代码推演。

## 攻击面与信任边界

| 项 | 现状 |
|---|---|
| 暴露面 | `flix serve --web-port` 默认绑 `0.0.0.0`，局域网任意主机可达；明文 HTTP，无 TLS |
| 信任的材料 | 连接码（prefs 明文 + 启动日志打印）、验码后下发的 `HttpOnly` 会话 cookie |
| 不信任的材料 | URL / 请求体里的 `pin`（只作旧客户端兼容入口）、来源 IP（只用于限流分桶，**不当身份**） |
| 不在本面的 | 设备通道身份（配对密钥 + HMAC，`server.py`）；`/webrtc/v1/*`、`/group/v1/command` 等旧信令面（见交接清单） |

## 为什么 4 位 → 6 位

- 4 位只有 10^4 种。红队第二轮实测：**4.9 秒**试完 10000 个（`.tmp/rt2-web.py brute`）。
- 根因不是「阈值太松」，而是 `/ws?pin=` **完全没进失败计数**：每个请求新建连接，
  计数只盖住了 `/validate-code`、`GET /<pin>`、`/upload`、`/devices` 四个入口。
  所以「换连接继续猜」可以无限打。
- 6 位是 10^6 种；配合下表限流，在线爆破 ≥ 34 天不间断，且中途一定触发 429。
  旧的 4 位空间即使只加限流也只要约 8.3 小时（20 次/分钟），这就是必须升位的原因。

## 限流参数（`src/flixcli/webapp.py` 顶部常量，注释写了原因）

| 常量 | 值 | 含义 / 为什么 |
|---|---|---|
| `PIN_LENGTH` | 6 | 10^6 种；4 位已实测 4.9 秒可破 |
| `IP_FAIL_LIMIT` | 5 | 单来源**连续**失败 5 次即锁 |
| `IP_LOCKOUT_S` | 300 | 锁 5 分钟；单 IP 打满空间约 694 天 |
| `GLOBAL_FAIL_LIMIT` | 20 | 所有来源合计每分钟最多 20 次失败，防换 IP 分布式爆破 |
| `GLOBAL_WINDOW_S` | 60 | 全局预算的滑动窗口 |
| `SESSION_TTL_S` | 12 h | 会话有效期；过期需重新验码 |
| `MAX_UPLOAD_BYTES` | 512 MiB | `/upload` 整包上限 |

- 计数挂在 `web.Application` 上、按 `request.remote` 分桶：**换 TCP 连接、换 aiohttp
  session 都绕不过去**（`tests/test_web_pin.py::test_five_failures_lock_source_even_on_new_connection`）。
- 锁定期间**正确的连接码也返回 429**（`/validate-code`、`/ws`）：否则「正确码能过」
  就是给爆破者的试金石。代价是同一 IP 后面的真人要等 5 分钟；局域网单机场景可接受。
  兼容路径 `GET /<pin>` 一律 `302` 回登录页（成功/失败/被限流不做区分），不给探测信号。
- 已登录的会话不受锁定影响（已鉴权直接放行），避免别人爆破把真用户锁在门外。
- 验码成功只清**本来源**的连败计数，不清全局预算（不把攻击者花掉的额度还回去）。

## 连接码不进 URL

- 新流程（页面里没有任何连接码）：

  ```
  GET  /                                  -> 连接码输入页（6 位数字输入框）
  POST /validate-code {"code":"123456"}    -> 200 + Set-Cookie: flix_web_session=…; HttpOnly; SameSite=Lax; Path=/
  GET  /                                  -> 发送页（cookie 鉴权）；JS 不持有连接码，所有 fetch 都不带 pin
  ```

- 旧链接兼容：`GET /<4 位码>` 校验通过 → `302 /?legacy=1` + 会话 cookie，页面顶部
  提示「你正在用旧链接进入，建议改用新方式」。连接码只在该书签自身的 URL 里出现
  （已存在的历史无法回收，只能停止新增；跳转目标里不含连接码）。
- 老库迁移：启动时若 prefs 的 `web_pin` 还是 4 位，立即换成 6 位（旧值仅作迁移
  入口保留到进程结束）。
- `?pin=` 仍被 `/devices`、`/upload`、`/ws`、`/group*`、`/send` 接受（旧客户端兼容），
  但新页面/新链接不再生成这种 URL。

## `/upload` 上限与鉴权

- 鉴权：会话 cookie 或旧式 `?pin=`，两者都没有 → 401。
- 上限：512 MiB（multipart 总和）。两道闸：Content-Length 预检 + aiohttp
  `client_max_size`（chunked 无长度时兜底）。超限 → 413
  `{"ok":false,"error":"file-too-large","limit":536870912}`，并清掉半截 `.flixdownload`。
- 文件名仍按 `basename` 化 + `resolve()` 校验，不能逃出 `saveDir`（沿用旧测试
  `test_hardening.py::test_upload_filename_cannot_escape_save_dir`）。

## 仍然不解决的问题（所以定位「方便」不是「安全」）

1. **明文 HTTP**：同网段可嗅探连接码、cookie 与文件内容。要真安全必须走设备通道
   （配对密钥 + HMAC）或给 web 面加 TLS——本轮都不做。
2. **来源 IP 不是身份**：web 面只按 IP 做限流分桶，不做身份绑定；ARP/DHCP 层冒充
   不在本面防护范围。
3. **4 位兼容入口**：迁移窗口内仍接受旧 4 位码（同一限流保护，但强度低于 6 位）。
   建议下一版删除（见交接清单）。
4. **连接码明文落盘/落日志**：prefs 与 `[flixd] ... PIN: 123456` 启动日志。能读这些
   文件的人本来就有本机权限，但别把启动日志贴到工单里。
5. **无失败审计/告警**：只有 429，没有「谁在试、试了几次」的记录。
6. **CSRF**：cookie 用 `SameSite=Lax`，跨站 POST 不带 cookie；同站 XSS 不在本面范围。

## 红队复现（隔离实例，实测输出）

```text
# 起隔离实例（临时 APPDATA，18900 段端口，别碰生产 8891/18993）
flix serve --device-port 18901 --api-port 18902 --web-port 18900 --no-announce --no-clip-sync

# 1) /ws 爆破：每个猜测一条新连接（v2.7.1 的洞）
GET /ws?pin=<10 个错误猜测>  -> [401, 401, 401, 401, 401, 429, 429, 429, 429, 429]
GET /ws?pin=<正确码，锁定后> -> 429 {"ok": false, "error": "too-many-attempts", "retry_after": 300}
POST /validate-code <正确码> -> 429（同一份计数，入口之间不再各自为政）

# 2) 未鉴权上传 / 超限
POST /upload（无 cookie/pin）            -> 401 {"ok": false, "error": "unauthorized"}
POST /upload Content-Length=512MiB+1     -> 413 {"ok": false, "error": "file-too-large", "limit": 536870912}

# 3) 连接码不进页面/后续 URL
GET /（带 cookie）-> 200，页面里没有连接码，也没有 "pin="
GET /1234（旧 4 位链接）-> 302 /?legacy=1（跳转目标里没有连接码）

# 4) 4.9 秒爆破的成本变化
10^6 种 / 20 次每分钟 = 50000 分钟 ≈ 34.7 天不间断
```

回归：`pytest tests/test_web_pin.py -q`（本机实测 25 passed）。改参数请只动
`src/flixcli/webapp.py` 顶部常量，不要把数字散落回各 handler。
审计脚本 `scripts/audit_rounds.py` 的 R09 用同一个 `make_web_app` 工厂做活体断言：
6 位码、`/validate-code` 换 `HttpOnly` cookie、`/ws` 未鉴权 401 / 带 cookie 101、
页面与 WS 地址均不含连接码（原断言盯 `"/ws?pin="` 的实现已随 4→6 位失效，已改）。
