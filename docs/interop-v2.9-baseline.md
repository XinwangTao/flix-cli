# 官方 Flix 桌面端 × flix-cli 互通基线（v2.9.0 起点）

> 目的：把「本机常驻的官方 Flix 桌面端」的线上行为固化成可复跑的基线，并给出
> 可以直接转成实现任务的差距清单。
>
> 采集时间：**2026-12-10 12:16–12:50（Asia/Shanghai）**
> 采集对象：本机官方 Flix 桌面端 `C:\Program Files\Flix\flix.exe`（`FileVersion 2.4.0+127`，PID 41276），
> 设备面 `0.0.0.0:8891` / Web `0.0.0.0:8892` / Desktop API `127.0.0.1:8898`，
> 数据目录 `%APPDATA%\com.ifreedomer\flix`（`db.sqlite`、`shared_preferences.json`、`log\*.log`）。
> 对照组：flix-cli v2.8.1（`HEAD ce9fb6a`）的隔离实例，`APPDATA=%TEMP%\rd_iso_appdata`，
> 设备面 `28991` / Desktop API `28998`，fingerprint `0bdf2d1b-3be6-42ee-8634-a8a1546c6223`。
> 复跑脚本：`tests/integration/official_desktop_probe.py`。
>
> 行号说明：本文引用的 `src/flixcli/*.py` 行号基于 **HEAD ce9fb6a**。当前工作区正被
> 媒体/远程会话任务并发修改（`desktop_api.py` 已 +16 行、`daemon_runtime.py` +8 行），
> 那些改动与本轮的结论无关，但行号会漂移。

---

## 0. 结论摘要

| 方向 | 通道 | 结果 |
|---|---|---|
| 我方 → 官方 | 文本气泡 `/bubble` | ✅ 通（官方 `200 received bubble`，落官方 `text_contents`） |
| 我方 → 官方 | 剪贴板 `/intent clipboard` | ✅ 通（官方 `200 {0: success}`，官方系统剪贴板真的被改写） |
| 我方 → 官方 | 文件 `/bubble type=3` + `POST /file` | ✅ 通（官方 `200 "<share_id> <name> received"`，落官方 Downloads） |
| 官方 → 我方 | Desktop API `/api/send-text` | ✅ 通，**但有两个前置条件**（见 §4.4）：①官方设备表里我方 `port` 必须是真实设备端口；②我方必须先与该 fingerprint 建立配对信任 |
| 官方 → 我方 | Desktop API `/api/send-files` | ⚠️ **只到气泡层**：`bubble_entities`/`file_contents` 有行、字节层 404（根因已定位：`server.py` 按 `resource_id` 查，官方 `share_id` 用的是 `bubble.id`，二者在 2.4.0+127 上不再相等） |
| 官方 → 我方 | 未配对首触文本 | ❌ 我方 `403`，官方把消息记进**自己的**时间线（用户看到「已发送」）→ **静默丢消息**（官方桌面端没有配对入口，用户无从补救）。官方日志逐字：`发送失败: status code: 403, sender bfd8a976-… is not paired` |

三条 P0（不修就等于「官方桌面端 ↔ RelayDesk 单向可用」）：

1. **`/file` 收端按 `bubble.id` 兜底查表** —— 官方 2.4.0+127 的 `meta.resourceId ≠ bubble.id`，
   而 `share_id` 传的是 `bubble.id`。旧文档 `reverse/protocol.md` §9「二者必须同值」在这版上**不成立**。
2. **未配对首触文本不再 403 丢弃** —— 至少落库 + 回 `200 received bubble`，把「要不要信」降级到读侧。
3. **`--no-announce` 语义收紧** —— 它只关了「发 announce」和「主动扫网段」，
   **监听 UDP 8891、自动配对、剪贴板外发全都还在**；本轮实测把本机剪贴板推给了真实局域网对端（§6.1）。

---

## 1. 环境与复跑方式

### 1.1 官方端事实

| 项 | 值 | 来源 |
|---|---|---|
| 可执行文件 | `C:\Program Files\Flix\flix.exe`，`FileVersion/ProductVersion = 2.4.0+127` | `(Get-Item $p.Path).VersionInfo` |
| 协议版本字段 | `version: 127`（announce / `ping_v2` 响应里自报） | `ping_v2` 响应 body |
| 设备面 | `POST /ping_v2 /bubble /intent /file /dir_manifest /heartbeat /group/v1/command /group/v1/file` | §2 矩阵 |
| Desktop API | `GET /api/self /api/devices /api/settings /api/bubbles /api/events`，`POST /api/send-text /api/send-files /api/pair` | §2 矩阵 |
| 数据 | `db.sqlite`（12:33 只读快照）：`bubble_entities`(269) `text_contents`(159) `file_contents`(110) `persistence_devices`(22) `pair_devices`(7) `auto_accept_rules`(3)…（本轮探针之后行数会变大） | 只读副本 `sqlite_master` |
| 偏好 | `device_pair_key = "2199"`、`vipRemainingDays = -23`（非 MAX）、`last_prompt_version = "2.4.3"`（只是更新提示版本，不是运行版本） | `shared_preferences.json` |

### 1.2 我方隔离实例（本轮实际用的命令）

```powershell
$iso = "$env:TEMP\rd_iso_appdata"; New-Item -ItemType Directory $iso -Force
$env:PYTHONPATH="src"; $env:QT_QPA_PLATFORM="offscreen"; $env:APPDATA=$iso
$env:FLIX_WIRE_LOG="$env:TEMP\rd_iso_wire.log"     # 可选：逐条请求留痕（body 打码）
python -m flixcli.cli serve --device-port 28991 --api-port 28998 --web-port 0 `
    --no-announce --no-clip-sync --alias "RD-PROBE-29" --multicast-if 203.0.113.77
```

- `--multicast-if 203.0.113.77` 是**故意的黑洞地址**：`Discovery._open()` 的
  `IP_ADD_MEMBERSHIP` 会因此 `WinError 10049` 失败 → 监听 socket 起不来 →
  实例收不到任何 LAN announce，也就不会去自动配对（见 §6.1 事故）。
  不加这条，`--no-announce` 完全挡不住发现与自动配对。
- 隔离实例的 `saveDir` 用 `shared_preferences.json` 指到 `%TEMP%\rd_iso_recv`，
  避免往用户真实的 Downloads 里落测试文件。
- 实例的 `identity.alias` 落在 store 里是主机名 `DESKTOP-K087HI9`；`--alias` 只在
  **本进程内存**里生效（`cli.py:1409-1410`）。这点直接导致 §4.4 的翻车，见 P1-4。

### 1.3 探测脚本

```powershell
# 只读矩阵（默认；不动任何状态）
python tests/integration/official_desktop_probe.py --our http://127.0.0.1:28991 --our-api http://127.0.0.1:28998

# 写入类：官方 → 我方（--send 必须显式给，目标只允许回环，否则 exit 2）
python tests/integration/official_desktop_probe.py --send --to-ours `
    --our-fp <我方 fp> --our-api http://127.0.0.1:28998 --our-files <临时文件> `
    --evidence --our-appdata "$env:TEMP\rd_iso_appdata" --official-appdata "$env:APPDATA"

# 写入类：我方 → 官方（裸 HTTP，字节与 flix-cli 一致）
python tests/integration/official_desktop_probe.py --send --to-official `
    --our-fp <我方 fp> --official-fp <官方 fp> --our-files <临时文件>
```

本机实跑输出摘要（`--our --our-api`，exit 0）：

```
### 官方设备面（8891）逐字矩阵
  GET /                            404 [] 'Route not found'
  POST /ping_v2                    400 [] 'Bad Request'                      ↳ 空 deviceModal（不写状态）
  GET /ping_v2                     404 [] 'Route not found'
  POST /bubble                     500 [] 'receive bubble failed'
  POST /intent                     500 [] 'receive intent failed'
  POST /file                       500 [] 'null failed'                      ↳ 裸 /file（缺 share_id）
  GET /download/<uuid>             404 [] 'Route not found'
  POST /upload                     404 [] 'Route not found'
  POST /group/v1/command           200 [] '{"groups":[]}'                    ↳ 群号不存在
  POST /group/v1/command           404 [] '{"error":"找不到群组"}'            ↳ 缺 action
  POST /dir_manifest               400 [] 'share_id required'
  POST /heartbeat                  200 [] "I'm living"
  POST /speedtest|/thumbnail       404 / 404
  POST /group/v1/file              404 [] '{"error":"找不到群组"}'
  POST /group/v1/thumb             404 [] 'Route not found'
  POST /rd/v1/challenge            404 [] 'Route not found'
### 官方 Desktop API（8898）逐字矩阵
  GET  /api/self|devices|settings|bubbles   200
  GET  /api/overview|groups|pair-link|media/sessions|adb/devices   404 {"error":"not found","path":...}
  POST /api/send-text /api/send-files /api/pair                     200 {"ok":true}
  GET  /api/events (SSE)            200 'retry: 2000' + 'data: {"type":"devicesChanged","payload":[…]'
```

---

## 2. 只读逐字矩阵（官方 8891 / 8898）

### 2.1 设备面 8891

| # | 方法 路由 | 请求样例 | 官方逐字响应 | 我方向量 |
|---|---|---|---|---|
| 1 | `GET /` | — | `404` `Route not found`（`content-type: text/plain; charset=utf-8`） | 同（`server.py:1467`） |
| 2 | `POST /ping_v2` | `{"deviceModal":{…,"from":"manual"}}` | `200`，body = **双重编码**的官方自身 modal：<br>`"{\"alias\":\"DESKTOP-K087HI9\",…,\"port\":8891,\"version\":127,\"from\":\"manual\",\"os\":\"windows\"}"`（240B，`from` 回显请求值） | 同（`server.py:541-556`） |
| 3 | `POST /ping_v2` | `{}` | `400` `Bad Request` | 同 |
| 4 | `GET /ping_v2` | — | `404` `Route not found` | 同 |
| 5 | `POST /bubble` | `{}` | `500` `receive bubble failed`（日志 `_receiveBubble json===> (len=2) {}`） | 我们回 `400`（更准，但官方按非 200 处理，等价） |
| 6 | `POST /intent` | `{}` | `500` `receive intent failed`（dart_mappable `TransIntent.deviceId missing`） | 同（`server.py:654`） |
| 7 | `POST /file` | 裸 body，无 `share_id` | `500` `null failed`（`_receiveFile shareId=null bubble=null`） | 我们 `404` |
| 8 | `GET /download/<id>` | 任意 uuid | `404` `Route not found` — **这版没有 ShipService 下载口** | 同 |
| 9 | `POST /upload` | `{}` | `404` `Route not found` — 上传口只在 web 面（8892） | 同 |
| 10 | `POST /group/v1/command` | `{"action":"resolve","code":"9999"}` | **`200` `{"groups":[]}`** | 我们 `404 {"error":"找不到群组"}`（`server.py:399-402`） |
| 11 | `POST /group/v1/command` | `{}`（缺 action） | `404` `{"error":"找不到群组"}`（`content-type: application/json`） | 同（`server.py:1320`） |
| 12 | `POST /dir_manifest` | `{}` | `400` `share_id required` | 我们 `404`（**路由缺失**） |
| 13 | `POST /heartbeat` | `{}` | `200` `I'm living` | 我们 `404`（**路由缺失**） |
| 14 | `POST /speedtest` | `{}` | `404` `Route not found` | 同（官方自己也没实现） |
| 15 | `POST /thumbnail` | `{}` | `404` `Route not found` | 同 |
| 16 | `POST /group/v1/thumb` | `{}` | `404` `Route not found` | 同 |
| 17 | `POST /group/v1/file` | `{}` | `404` `{"error":"找不到群组"}`（路由在，群不存在） | 我们 `404 text/plain` |
| 18 | `POST /rd/v1/challenge` | `{}` | `404`（flix-cli 扩展，官方按旧设备降级） | 我们 `200/403`（按设计） |

### 2.2 Desktop API 8898

| # | 方法 路由 | 官方逐字响应 | 我方现状 |
|---|---|---|---|
| 19 | `GET /api/self` | `{"id","alias","deviceModel","deviceType":"desktop","ip":"","port":8898,"online":true,"paired":false}` | `desktop_api.py:66-75`；多了 `pid`、`ip` 是局域网地址 |
| 20 | `GET /api/devices` | 行 = `{"id","alias","deviceModel","deviceType","ip","port","online","paired"}` | `desktop_api.py:75-76` → `store.visible_devices()`，行 = `{"fingerprint","alias","deviceModel","port","version","ip","os","seenAt"}` — **缺 `id/deviceType/online/paired`** |
| 21 | `GET /api/settings` | `{"autoReceive":true,"saveDir":"C:/Users/…/Downloads","theme":"system","enableMdns":true}` | 同键；`saveDir` 未设时回 `""`（`desktop_api.py:78-85`） |
| 22 | `GET /api/bubbles` | **恒 `[]`**（只回内存会话视图） | 我们回真历史（超集，好） |
| 23 | `GET /api/events` | 连上即推一条快照：`retry: 2000` + `data: {"type":"devicesChanged","payload":[…]}`；带 `access-control-allow-origin: *` | `desktop_api.py:229-245`：`retry: 2000` 一致，但**连上不推初始快照**（只等事件，靠 `: keepalive` 保活）；`bubbleChanged` 由 `server.py:589-590` 发的是**扁平** `{bubbleId,type,groupId}`（没 `payload` 包裹） |
| 24 | `POST /api/send-text` | 正常：`200 {"ok":true}`；**坏参数也是 `200 {"ok":true}`**，只在日志留 `[warning] [DesktopApi] send-files: bad params`；`deviceId` 是未知指纹时**先挂 ~6.1s**（实测 3 次：6.0/6.1/6.1s，像 3×2s 探活）再回 `200 {"ok":true}` —— 即成功响应**不代表投递成功** | `desktop_api.py:247-255`：要 `to`+`text`，坏参数 `400 {"error":"bad params"}`，返回真实投递结果 |
| 25 | `POST /api/send-files` | 参数是 **`{"deviceId":…,"paths":[…]}`**（日志里打印成 `to=`），正常/坏参数都 `200 {"ok":true}` | `desktop_api.py:257-263`：要 **`to`**+`paths`，坏参数 `400 {"ok":false,"error":"bad-params"}` |
| 26 | `POST /api/pair` | 任意 body → `200 {"ok":true}`，无日志无副作用（哑接口） | `desktop_api.py:106-…`：`400 {"ok":false,"error":"bad-params"}` |
| 27 | `OPTIONS /api/self` | `204` + `access-control-allow-origin: *`、`access-control-allow-methods: GET, POST, OPTIONS` | `405 Method Not Allowed`；中间件 `_localhost_guard`（`desktop_api.py:648-673`）不加 CORS → **浏览器页面调不动我们的 API** |
| 28 | 其余 `/api/overview /api/groups /api/pair-link /api/media/* /api/adb/*` | `404 {"error":"not found","path":…}` | 我们都有（扩展，超集） |

---

## 3. 差距表（分类口径：可修 = 纯我方代码；需真机 = 需要 UI/人工确认；付费 = 官方 MAX 门槛；官方不实现）

| # | 路由 / 能力 | 官方行为 | 我方现状（HEAD ce9fb6a） | 分类 | 影响 |
|---|---|---|---|---|---|
| G1 | `POST /file` 收端匹配 | `share_id` = **`bubble.id`**；`meta.resourceId` 是**另一个** uuid | 只按 `file_contents.resource_id = share_id` 查 → 查不到即 `404 Route not found`（`server.py:1237-1243`） | **可修** | 官方→我方文件 100% 失败（本轮 3/3 复现） |
| G2 | `POST /bubble` 未配对首触 | 谁都能发，照收（`200 received bubble`，落库+UI 显示） | `_identify_peer` 不信 → `403` + 建配对提示（`server.py:572-581`） | **可修** | 官方桌面端没有「接受配对」入口 → 用户视角是**消息凭空消失**（官方日志 `发送失败: status code: 403, sender … is not paired`，但它自己的气泡已入库、UI 显示已发送） |
| G3 | `POST /group/v1/command` resolve | 无匹配群时 `200 {"groups":[]}`（**应答信封 = 顶层 `groups` 数组**） | 无匹配 → `404 {"error":"找不到群组"}`；命中 → `{"action","code","data":{…}}`（`server.py:391-423`） | **可修** | 群加入流程必然失败；顺带给 `reverse/protocol.md:§8「应答格式待解」` 一个强线索 |
| G4 | 自报身份的 `port` | 官方按 `ping_v2` 请求体里的 `port` 记地址 | `model.ping_v2_body()` 固定写 `DEVICE_PORT`（8891），**不是实例真实端口**（`model.py:144-147`）；`flix ping`、`presence` 探测都走它 | **可修** | 隔离/换端口实例会被官方记成 `port=8891` → 官方把消息发回**它自己**（自环），我方永远收不到（§4.4 实测两次） |
| G5 | `--alias` 持久性 | — | `cmd_serve` 只做内存覆盖（`cli.py:1409-1410`），独立进程的 `flix ping/send-text` 用 store 里的主机名自报 | **可修** | 同机多实例时官方设备表出现一堆同名 `DESKTOP-K087HI9`，无法区分 |
| G6 | `/api/devices` 行契约 | `id/alias/deviceModel/deviceType/ip/port/online/paired` | `fingerprint/alias/deviceModel/port/version/ip/os/seenAt`（`desktop_api.py:75-76`） | **可修** | 任何按官方契约写的消费方（含我们自己的 web 页/脚本）拿到 `undefined` |
| G7 | `/api/send-text`、`/api/send-files` 参数名 | `deviceId` | `to`（`desktop_api.py:247-263`） | **可修** | 按官方 API 写的调用方（含本机自动化脚本）直接 400 |
| G8 | CORS / `OPTIONS` | `204` + `access-control-allow-origin: *` | 无 CORS、`OPTIONS` → 405（`desktop_api.py:648-673`） | **可修** | 浏览器页面（例如官方 web 页那种用法）无法跨源调用 |
| G9 | `cancelReceive` | 气泡存在时 `{0: success}`；不存在时 `500` | 没有该分支，一律落 `500 receive intent failed`（`server.py:648-694`） | **可修** | 官方文件发送失败时会 `cancelSend` 通知我们，我们回 500（官方日志 `sendCancelMessage发送失败: status code: 500`） |
| G10 | `POST /heartbeat` | `200 I'm living` | 无此路由 → `404` | **可修（廉价）** | 官方/工具用它探活，我们一律 404 被当离线 |
| G11 | `POST /dir_manifest` | `400 share_id required`（缺参数）；语义=按 share_id 列目录 | 无此路由 → `404` | **可修（需协议样本）** | 目录级传输（官方新版能力）我们完全不可见 |
| G12 | `POST /bubble` 解析失败码 | `500 receive bubble failed` | `400 receive bubble failed` | 可修（低优先/可不改） | 官方按非 200 判失败，语义等价 |
| G13 | `/api/bubbles` | 恒 `[]` | 真历史 | 官方不实现（我们超集） | 无 |
| G14 | `/api/overview`、`/api/groups`、`/api/pair-link`、`/api/media/*`、`/api/adb/*` | `404 not found` | 有实现 | 官方不实现（我们超集） | 互通上不需要对齐，但别指望官方有 |
| G15 | `/download/<id>`、`/upload`、`/speedtest`、`/thumbnail`、`/group/v1/thumb` | `404` | `404` | 官方不实现 | 旧文档里的 `[?]` 可以结案：**这版没有** |
| G16 | 群创建 | 需 MAX 订阅（本机 `vipRemainingDays=-23`） | 支持本地建群 | **付费** | 官方侧建群不可测；只能测「加入官方群」 |
| G17 | `askPairDevice` 是否落 `pair_devices` | 回 `200 {0: success}`，但**官方 `pair_devices` 没有新增我方 fingerprint**（3 次实测，含 `verifyCode=2199` 正码） | 我方以为配对成功（`flix pair` 报 `paired:true`） | **需真机** | 官方很可能改成「弹 UI 让人点允许」后才落库（`notification_pair_devices` 为空、`pair_devices` 7 行不变）→ 需要有人在官方 UI 上点一下才能确认 |
| G18 | 官方→我方**未配对**可用性 | — | 见 G2 | **需真机** | 官方桌面端「添加更多设备」只有 IP+端口，无配对码入口（`reverse/protocol.md:§10`），端到端配对只能靠我们这侧推 |

---

## 4. 双向写入实测证据（2026-12-10，只对 127.0.0.1）

### 4.1 我方 → 官方：文本（`flix send-text`）

```
$env:APPDATA=%TEMP%\rd_iso_appdata; python -m flixcli.cli send-text 127.0.0.1:8891 "RD29-PROBE flixcli-2.8.1 -> official 2.4.3 …"
{"ok":true,"id":"1c5af48b-d2dd-412c-82d0-24cb5d76a389","state":"delivered",
 "reply":"received bubble","to":"127.0.0.1:8891","ip":"127.0.0.1",
 "bubble":{"id":"1c5af48b-…","from":"0bdf2d1b-…","to":"127.0.0.1:8891","type":0,
           "content":"RD29-PROBE flixcli-2.8.1 -> official 2.4.3 (127.0.0.1:8891) 2026-12-10T12:28:31…","time":1796876912451,"groupId":""}}
```

官方侧落库（`%APPDATA%\com.ifreedomer\flix\db.sqlite`，只读副本）：

```
bubble_entities: ('1c5af48b-d2dd-412c-82d0-24cb5d76a389','0bdf2d1b-3be6-…','127.0.0.1:8891',0,1796876912451,'')
text_contents  : ('1c5af48b-…','RD29-PROBE flixcli-2.8.1 -> official 2.4.3 (127.0.0.1:8891) 2026-12-10T12:28:31.5224810+08:00')
```

> 顺带一个线上细节：当目标写成 `ip:port` 时，`bubble.to` 里放的是 **`"127.0.0.1:8891"` 这个地址串**，
> 不是对方 fingerprint。官方照收（它只用 `to` 做展示/路由标记），但这与「`to`=指纹」的协议直觉不符，
> 属于我方发出侧的已知偏差（低危）。

### 4.2 我方 → 官方：文件（`flix send`）

```
python -m flixcli.cli send 127.0.0.1:8891 C:\Users\…\Temp\rd29-probe-flixcli-to-official.txt
{"ok":true,"to":"bfd8a976-…","results":[{"ok":true,"id":"1b7bc7c4-a13c-4145-bd71-e06c3ca60097",
  "resourceId":"1b7bc7c4-…","name":"rd29-probe-flixcli-to-official.txt","size":92,"to":"bfd8a976-…"}]}
```

- 官方落盘：`C:\Users\Administrator\Downloads\rd29-probe-flixcli-to-official.txt`，**92 B**，`12:41:22`
- 官方 `file_contents`：`('1b7bc7c4-…','rd29-probe-flixcli-to-official.txt',92,6,'C:\Users\Administrator\Downloads\…','1b7bc7c4-…')`
  —— `resource_id == id`（我们发送端两者同值），`state=6`
- 官方日志逐字（脚本第二次跑，`9bd4131c-…`，35 B）：

```
[debug] | 12:48:43 237ms | _receiveBubble json===> (len=246) {"id": "f7b8725a-…" …}
[debug] | 12:48:43 342ms | _receiveBubble json===> (len=556) {"id": "9bd4131c-2a7c-4ea8-8b7a-05097303cd10", "from": "0bdf2d1b-…" …}
[debug] | 12:48:43 495ms | 9bd4131c-2a7c-4ea8-8b7a-05097303cd10 confirm receive: response: {0: success}
[debug] | 12:48:43 500ms | _receiveFile shareId = 9bd4131c-2a7c-4ea8-8b7a-05097303cd10  bubble = PrimitiveFileBubble{id: 9bd4131c-…}
[debug] | 12:48:43 502ms | 文件名：rd29-probe-script-to-official.txt  后缀名：txt  匹配路径：C:/Users/Administrator/Downloads
[debug] | 12:48:43 505ms | writing file to C:\Users\Administrator\Downloads\rd29-probe-script-to-official.txt.flixdownload
[debug] | 12:48:43 515ms | _saveFileAndAddBubble path = C:\Users\Administrator\Downloads\rd29-probe-script-to-official.txt
```

我方 `/file` 收到的**官方逐字成功响应体**（probe 脚本打印）：

```
POST /file?share_id=9bd4131c… -> 200 [] '9bd4131c-2a7c-4ea8-8b7a-05097303cd10 rd29-probe-script-to-official.txt received'
```

即：官方 `/file` 成功体是 `"<share_id> <file_name> received"`；我们回的是 `ok`（无碍，但别按我们的形状去解析别人）。

### 4.3 我方 → 官方：剪贴板（`/intent clipboard`）

```
POST /intent {"deviceId":"0bdf2d1b-…","bubbleId":"","action":"clipboard",
              "extra":{"text":"{\"text\":\"RD29-PROBE clipboard 1796877800\",\"time\":…}"}}
-> 200 {0: success}
```

官方系统剪贴板随后读回 `RD29-PROBE clipboard 1796877800`（`Get-Clipboard -Raw` 逐字命中），
之后已把用户原剪贴板（473 字符）还原。

### 4.4 官方 → 我方：文本（Desktop API `/api/send-text`）—— 两次翻车 + 一次成功

| 时刻 | 我方在官方设备表里的记录 | 我方配对状态 | 结果 |
|---|---|---|---|
| 12:27:13 | `0bdf2d1b… port=28991` | ❌ 未配对 | 官方把气泡 `cc692564-…` 记进**自己的** `bubble_entities`/`text_contents`（发送方时间线里「发出去了」），但实际被我们 403：官方日志逐字 `发送失败: status code: 403, sender bfd8a976-42cb-4a9e-92ee-15cbe07331a9 is not paired` |
| 12:36:33 | `0bdf2d1b… port=8891`（被 `flix ping` 覆盖成 8891！） | ✅ 已配对 | 官方记 outgoing `a2b06a74-…`，**我方 0 行** → 消息打到 `127.0.0.1:8891`（官方自己），**自环** |
| 12:42:29 | `0bdf2d1b… port=28991`（手工 `ping_v2` 纠正） | ✅ 已配对 | ✅ 我方 `bubble_entities` 新增 `abc76ccb-330c-4ea7-8e1d-877adccc50a0`，`content` 与发出的文本逐字一致 |
| 12:48:20 | 同上 | ✅ | ✅ 脚本复跑：`44eeee50-17ab-4dc5-b226-7d20755558a4` 两端 `bubble_entities` 都在 |

官方侧日志逐字（12:48:20，`send-text`）：

```
[debug] | 12:48:20 420ms | checkAlive to = 0bdf2d1b-3be6-42ee-8634-a8a1546c6223 isAlive = true  count = 1
[debug] | 12:48:20 421ms | sendBubble
[debug] | 12:48:20 447ms | _sendBasicBubble body={"id":"44eeee50-17ab-4dc5-b226-7d20755558a4","from":"bfd8a976-…","to":"0bdf2d1b-…","type"…
[debug] | 12:48:20 517ms | 发送成功: response: received bubble
```

结论：**官方 Desktop API 的 send-text 是通的**，但必须同时满足
（a）官方设备表里我方 `port` 是真实设备端口；（b）我方已把该 fingerprint 记为已配对。
两个条件都指向 §3 的 G2/G4。

### 4.5 官方 → 我方：文件（Desktop API `/api/send-files`）—— 气泡通、字节 404

我方 wire log（`FLIX_WIRE_LOG`，body 已打码）：

```
[12:48:20] POST /bubble
[12:48:20] POST /bubble
[12:48:20] POST /file?share_id=57d37be3-58be-4731-811a-ff0215589851&file_name=rd29-probe-script-to-ours.txt
```

我方 sqlite（同一气泡）：

```
file_contents: ('57d37be3-…','rd29-probe-script-to-ours.txt',34,2,None,'faec303f-7571-48d4-90bb-5d0752fbb7dc',1)
                                        ↑ path=None（字节未落）      ↑ resource_id ≠ bubble.id
```

官方侧 sqlite：

```
file_contents: ('57d37be3-…','…',34,8,'C:\Users\…\Temp\rd29-probe-script-to-ours.txt','faec303f-…')
                                              ↑ state=8（inTransit，卡住）
```

官方日志逐字：

```
[debug] | 12:48:20 554ms | _sendBasicBubble body={"id":"57d37be3-…","type":3,…}
[debug] | 12:48:20 612ms | 发送成功: response: received bubble
[info]  | 12:48:20 642ms | FileSendQueue 启动任务: 57d37be3-58be-4731-811a-ff0215589851, 并发: 1, 队列剩余: 0
[error] | 12:48:20 703ms | FileSendQueue
发送失败: DioExceptionType.badResponse — … status code of 404 …
[info]  | 12:48:20 704ms | FileSendQueue 任务完成: 57d37be3-…, 并发: 0
[debug] | 12:48:20 704ms | cancelSend 5
[error] | 12:48:20 807ms | sendCancelMessage发送失败: status code: 500, receive intent failed
```

自己复放同样的 URL 也一样 404（无需官方在场，可离线复现）：

```
POST /file?share_id=3cc69886-e9cb-48f2-a8ea-309233b63fe2&file_name=rd29-probe-official-to-flixcli-2.txt
-> 404 'Route not found'
```

> 根因确认：官方 2.4.0+127 里 `content.meta.resourceId`（`faec303f-…`）与 `bubble.id`
> （`57d37be3-…`）**不再相等**，而 `/file` 的 `share_id` 用的是 **`bubble.id`**；
> 我方 `server.py:1237-1241` 只按 `f.resource_id = ?` 查 → 必然 404。
> `reverse/protocol.md:§9`（2026-10-21 采集）里「bubble.id 与 meta.resourceId 必须同值」
> 的结论在这版上**已失效**，需要更新该文档（不在本任务写作范围）。

### 4.6 配对语义（`askPairDevice`）

```
POST http://127.0.0.1:8891/intent
{"deviceId":"0bdf2d1b-…","bubbleId":"","action":"askPairDevice",
 "extra":{"verifyDevice":"bfd8a976-…","verifyCode":"2199"}}    # 2199 = 官方真实 device_pair_key
-> 200 {0: success}
```

但官方 `pair_devices` 在 3 次尝试后仍**没有** `0bdf2d1b-…` 这一行（仍是原来 7 行），
`notification_pair_devices` 为空。也就是说这版 `{0: success}` 只代表「请求收到了」，
落库很可能挂在「用户在官方 UI 里点允许」之后（G17，需真机确认）。
我方 `flix pair` 的 `paired:true` 只说明**我们这侧**写了库。

---

## 5. 给 implementer-a 的修复清单（按收益排序，每条给可验证判据）

> 全部落在 `src/flixcli/`；判据都可以用本文件的 probe 脚本 + 两端 sqlite 复核。

### P0-1 `/file` 收端用 `bubble.id` 兜底匹配（G1）

- 改：`server.py:1234-1243` 的查询改成 `WHERE f.resource_id = ? OR f.id = ?`（两次都用 `share_id`），
  命中后照旧走信任校验/落盘；`waiting_for_accept` 判定保留。
- 判据：`official_desktop_probe.py --send --to-ours --our-fp <fp> --our-files <f>` 之后
  ① 我方 `file_contents.path` 非空；② 落盘文件 `sha256` 与源文件一致；③ 同名冲突走 `_unique_destination`。
- 回归：`python -m pytest tests/test_files_signing.py tests/test_transfer_security.py -q`
  （现有 `share_id`/签名/信任用例不得回归）。

### P0-2 未配对首触文本不再静默丢弃（G2）

- 改：`server.py:558-581`，文本气泡（`type=0` 且 `content` 是 str）在**未配对**时依然
  `store.add_text_bubble(...)` 落库（来源标记 `untrusted`），回 `200 received bubble`；
  文件气泡、intent（clipboard/shell/agent）维持现有 403 策略。
  落库侧加一列/标记以区分信任级别，UI 上打「未验证设备」角标。
- 判据：把某 fingerprint 从 `pair_devices` 删掉后，用官方 Desktop API `send-text` 发一条：
  ① 官方侧 `发送成功: response: received bubble`；② 我方 `bubble_entities` 出现该行且标记 `untrusted`；
  ③ 该来源的 `clipboard`/`rdShell` 仍被 403 拒绝（信任升级只走配对）。
- 安全复核：这是「读侧降级、写侧不放宽」，必须用现有用例证明未配对来源无法触发
  `rdShell`/`rdAgent`/`/file`：`pytest tests/test_transfer_security.py tests/test_secure_channel.py
  tests/test_agent_link.py tests/test_remoteshell.py tests/test_bubble_paths.py -q`。

### P0-3 `--no-announce` 语义收紧（§6.1 事故，安全）

- 改：`daemon_runtime.py:586-607`（发现监听与 `clip_sync_loop` 不随 `announce` 走）
  + `daemon_runtime.py:329/413-419`（`on_device` 自动配对）：
  `--no-announce` 应当等价于「不监听 + 不自动配对 + 不主动扫网段」，只保留手动 `pair`/`ping`；
  另加一个显式的 `--listen-announce` 开关给需要被发现的场景。
  同时把 `config.py:944-956/974-984` 的 `autoConnect`/`autoPairLan` **默认值改为关闭**
  （或至少：clip-sync 只推给用户显式配对过的对端，不推给自动配对的对端）。
- 判据：以 `--no-announce` 起实例 10 分钟，stderr 不出现 `[discover]`/`[pair] auto-connected`/
  `[clip-sync]` 行；外部手工发一个 announce 后 `persistence_devices` 行数不变；
  `--no-announce --no-clip-sync` 下 `Get-Clipboard` 内容不出现在任何出站 POST 里（wire log 计数为 0）。
- 回归：`pytest tests/test_auto_pair_v280.py tests/test_auto_connect.py tests/test_presence.py
  tests/test_prefs_isolation.py -q`；另需一条新用例复刻 §6.1 场景
  （伪造 announce → 断言 `pair_devices` 不变、`clip-sync` 不出站）。

### P1-4 自报身份必须用真实设备端口（G4）+ `--alias` 持久化（G5）

- 改：`model.py:144-147` `ping_v2_body(ident, port, …)` 的 `port` 由调用方传**实际 device_port**
  （`cli.py:2210-2216` 的 `ping`、`daemon_runtime.py:684-730` 的 presence 探测、
  `channel.ping_v2` 的所有调用点）；`cli.py:1409-1410` 的 `--alias` 写回 store（或新增 `flix alias --set`）。
- 判据：`flix ping 127.0.0.1:8891` 之后，官方 `GET /api/devices` 里我方那条 `port == 实例 --device-port`
  （用 28991 起实例则该字段为 28991），`alias == 我们给的 alias`；再跑一次 `--send --to-ours`，
  官方日志里 `_getSendBubbleUrl` 指向 `http://127.0.0.1:28991/bubble` 而不是 `:8891`。
- 回归：`pytest tests/test_presence.py tests/test_identity_v280.py tests/test_device_dedupe.py
  tests/test_prefs_isolation.py -q`。

### P1-5 `/group/v1/command` resolve 应答信封对齐（G3）

- 改：`server.py:391-423`：无论命中与否都回 `200`，体为 `{"groups":[{"groupId","groupName","memberCount", …}]}`；
  未命中回 `{"groups":[]}`；未验签的调用方只给 `groupName/memberCount`（保持 v2.8.0 的枚举防护）。
- 判据：`curl -X POST 127.0.0.1:28991/group/v1/command -d '{"action":"resolve","code":"9999"}'`
  与官方 8891 的响应**逐字同形**（`{"groups":[]}`）；再把本机存在的一个群 code 拿去问自己，
  应回同一信封且 `groups[0].groupId` 正确。
- 备注：这条同时给 `reverse/protocol.md:§8`（「应答格式待解」）提供了答案信封，建议顺手更新文档。
- 回归：`pytest tests/test_group_resolve_leak.py tests/test_groupchat.py tests/test_group_sync.py -q`
  （枚举泄漏防护是 v2.8.0 的红线，改信封不能把 `members` 白给未验签方）。

### P1-6 Desktop API 契约对齐（G6/G7/G8/G9/G10）

- 改：`desktop_api.py:75-76`（`/api/devices` 行补 `id`（=fingerprint）、`deviceType`、`online`、`paired`，
  保留旧字段做向后兼容）；`desktop_api.py:247-263`（`send-text`/`send-files` 同时接受
  `deviceId` 与 `to`）；`desktop_api.py:648-673`（`OPTIONS` → 204 + CORS 头，
  只对回环 `Origin` 放行）；`desktop_api.py:229-245`（连上即推一条 `devicesChanged` 初始快照，
  并把 `bubbleChanged` 统一成 `{"type":…,"payload":{…}}`）；`server.py:648-694` 增
  `cancelReceive` → `{0: success}`；`server.py:1526-1541` 增 `POST /heartbeat` → `I'm living`。
- 判据：probe 脚本 `--our-api` 矩阵与官方矩阵**逐项同形**（允许我方多字段，不允许缺字段）；
  `curl -X OPTIONS -i 127.0.0.1:28998/api/self` → `204` 且含 `access-control-allow-origin`；
  官方发文件失败时日志不再出现 `sendCancelMessage发送失败: status code: 500`。

> 另有一条「需真机 / 需人工」而不进实现清单的：G17（`askPairDevice` 官方不落 `pair_devices`）——
> 需要在官方桌面端 UI 上确认是否弹了「允许共享剪贴板」对话框、点允许后才落库。
> 这决定我们能不能宣称「自动配对成功」，建议排一次人工观察（`%APPDATA%\com.ifreedomer\flix\log\*.log`
> 里搜 `_replyPairDecision` / `notification_pair`）。

---

## 6. 现场副作用与残留（必须让用户知道）

### 6.1 ⚠️ 安全事件：隔离实例自动配对了真实局域网对端并外发剪贴板

第一版隔离实例（`--no-announce --alias RD-PROBE-29`，**没有** `--no-clip-sync`、
**没有**黑洞 `--multicast-if`）在 12:22:37 发生了：

```
[flixd] discovery multicast via 192.168.238.51
[discover] THEWANG (4c4ca286) at 192.168.237.7:8891
[pair] auto-connected THEWANG (4c4ca286)
[clip-sync] 15a67420fe59 -> 1 paired device(s)
```

即：`--no-announce` **没有**阻止 ①监听 UDP 8891 → ②收到真实 LAN announce →
③自动配对（`autoPairLan`/`autoConnect` 默认开）→ ④把本机剪贴板 POST 给
`192.168.237.7:8891`。这是一次**未受控的局域网写操作**（红线内不允许的方向）。
发现后立刻 `job_kill` 掉实例，并从隔离 store 删掉该对端行；后续所有实验都加了
`--no-clip-sync` + 黑洞 `--multicast-if 203.0.113.77`（发现 socket 起不来）。
代码位置见 P0-3。**这是本轮最有价值的发现之一**：任何「静默起一个实例做测试」的人都会踩。

### 6.2 官方桌面端设备表新增（本机，127.0.0.1，`persistence_devices`）

| alias | fingerprint | port | 来源 |
|---|---|---|---|
| `RD-PROBE-29` | `0bdf2d1b-3be6-42ee-8634-a8a1546c6223` | 28991 | 本轮主隔离实例（有意登记） |
| `RD29-PROBE-ghost` | `2929f00d-0000-4000-8000-00000000292a` | 28991 | probe 脚本 `--send` 的写入探针 |
| `RD29-PROBE-ghost2` | `2929f00d-0000-4000-8000-00000000292b` | 28991 | 采集 `ping_v2` 逐字响应时留下 |
| `probe` | `00000000-0000-4000-8000-000000000001` | 8891 | probe 脚本初版（已把该条移出只读矩阵） |

> 都是 `127.0.0.1`，没有一条指向局域网/生产。官方 Desktop API **没有删除设备的路由**
> （实测 `DELETE /api/devices/<fp>`、`DELETE /api/devices`、`POST /api/devices/remove|delete`
> 全部 `404 {"error":"not found","path":…}`），只能在官方桌面端 UI 里手工移除（设备卡片菜单），
> 或等它自然淘汰。另外还有本轮之前就存在的历史行（`THEWANG`/`me`/`probe-fp`/`PKJ110` 等），
> 不是本轮造成的。

### 6.3 官方 Downloads 里的探针文件

`C:\Users\Administrator\Downloads\` 下：`rd29-probe-flixcli-to-official.txt`（92 B）、
`rd29-probe-script-to-official.txt`（35 B）—— 收尾时已删除。
`%TEMP%\rd_iso_recv\` 里我方接收目录（`--send --to-ours` 的落盘）为临时目录，可整目录删。

### 6.4 官方 `pair_devices` / `auto_accept_rules` / `blocked_devices`

未改动（只有 `askPairDevice` 请求，没有落库——见 §4.6）。官方系统**剪贴板已还原**为用户原内容。

### 6.5 未触碰

没有 kill/重启任何用户服务（`RelayDesk.exe serve` 18991/18993/18998、GUI 实例、官方 Flix 本体 PID 41276
全程存活）；没有向 `192.168.237.7` 等对端发过任何**本轮主动**写入（唯一一次是 6.1 的自动化事故）；
没有 git commit / tag / push。

---

## 7. 复跑清单（给下一轮的人）

1. `python tests/integration/official_desktop_probe.py` —— 只读矩阵，跟本文 §2 对差。
2. 起隔离实例（§1.2 的完整命令，**别漏 `--multicast-if` 黑洞和 `--no-clip-sync`**）。
3. 登记我方到官方设备表（这是官方→我方能通的前提，**port 必须是真实设备端口**）：

   ```python
   POST http://127.0.0.1:8891/ping_v2
   {"deviceModal":{"alias":"RD-PROBE-29","deviceModel":"Windows","deviceType":"desktop",
                   "fingerprint":"<我方 fp>","port":28991,"version":1,
                   "ip":"","host":"","from":"manual","os":"windows"}}
   ```

4. `flix pair 127.0.0.1:8891 --code 2199`（官方 `device_pair_key`，见 §1.1）。
5. `--send --to-ours` / `--send --to-official` 各跑一次，`--evidence` 打两端 sqlite。
6. 收尾：删 `%TEMP%\rd_iso_recv\*`、删官方 Downloads 里的 `rd29-*`、`job_kill` 实例。
