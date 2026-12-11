# 官方 Flix 桌面端互通收口（v2.9.0）

> 输入：`docs/interop-v2.9-baseline.md`（t1 的差距表与逐字取证）+ `tests/integration/official_desktop_probe.py`。
> 本文回答三件事：**哪些差距关掉了、每项的「修复前 → 修复后」证据是什么、哪些明确不做及原因**。
> 复跑：`$env:PYTHONPATH="src"; python tests/integration/official_desktop_interop.py`
> 采集时间：2026-12-10 13:0x–13:3x（Asia/Shanghai），官方 Flix `2.4.0+127`（PID 41276，设备面 8891 / Desktop API 8898）。

口径：**能只靠我方代码修好的（可修）本轮全关**；需要官方 UI/真机确认（需真机）、需要 MAX 订阅（付费）、官方自己也没实现的（官方不实现）逐条写明并附证据，不硬做。

---

## 0. 结论摘要

| 方向 | 通道 | v2.8.1 | v2.9.0 |
|---|---|---|---|
| 我方 → 官方 | 文本 / 剪贴板 / 文件 | ✅ 通 | ✅ 不变（未改发送侧协议） |
| 官方 → 我方 | 文本（已配对） | ✅ 通 | ✅ 不变 |
| 官方 → 我方 | 文本（**未配对首触**） | ❌ 403，官方 UI 仍显示已发送 → **消息凭空消失** | ✅ `200 received bubble` + 落库标记 `unverified` + 仍然发配对提示（读侧降级，能力不放宽） |
| 官方 → 我方 | 文件 `/file` | ❌ 100% `404 Route not found`（按 `resource_id` 查表） | ✅ 按 `bubble.id` 兜底匹配，真实落盘（sha256 一致） |
| 官方 → 我方 | 群解析 `/group/v1/command` | ❌ 命中回错信封、未命中回 404 | ✅ 顶层 `{"groups":[…]}`，未命中逐字 `{"groups":[]}` |
| 官方 → 我方 | `/heartbeat`、`cancelReceive`、`/dir_manifest` | ❌ 404 / 500 | ✅ `I'm living` / `{0: success}` / `400 share_id required` |
| 双端 API | `/api/*` 契约（G6/G7/G8） | ❌ 缺字段、参数名不同、无 CORS | ✅ 官方字段全覆盖 + `deviceId` 兼容 + OPTIONS/CORS（守卫不变） |
| 安全 | `--no-announce` | ❌ 只关了「发」，仍在监听/自动配对/扫网段/往对端写 ping_v2 | ✅ 不发/不收/不自动配对/不扫网段/不 presence 探测；另加 `--listen-announce` |

验收脚本本机实跑：**22 项全 PASS**（见 §7）。

---

## 1. 逐项「修复前 → 修复后」

行号基于 HEAD `ce9fb6a` + 本轮改动；`file:line` 以当前工作区为准。

### G1 `POST /file` 收端匹配（P0，可修 → 已关）

**根因**：官方 2.4.0+127 里 `meta.resourceId ≠ bubble.id`，而 `/file?share_id=` 传的是 **bubble.id**；v2.8.1 只按 `file_contents.resource_id` 查 → 必然 404。

| | 证据 |
|---|---|
| 修复前（t1 复放，无需官方在场） | `POST /file?share_id=3cc69886-…&file_name=rd29-probe-official-to-flixcli-2.txt` → `404 'Route not found'`；官方日志 `FileSendQueue 发送失败: … status code of 404`，随后 `sendCancelMessage发送失败: status code: 500` |
| 修复前（我方 sqlite） | `file_contents: ('57d37be3-…','rd29-probe-script-to-ours.txt',34,2,None,'faec303f-…',1)` —— `path=None`（字节没落） |
| 修复后（验收脚本） | `POST /bubble`（bubble.id=`…`, meta.resourceId=`…`≠bubble.id）→ 200；`POST /file?share_id=<bubble.id>` → **200**，落盘 `…\rd29-interop-*/downloads/RD29-INTEROP-132741.txt`，`sha256=12684e677e2ce6bf…` 与源字节逐字一致 |
| 修复后（回归） | `tests/test_transfer_security.py::OfficialDesktopWireTests::test_official_file_bubble_lands_by_bubble_id`（落盘 + sha256 + `file_contents.path` + `resource_id` 不被改写） |

实现：`server.py` `file_post` 的查询改为 `WHERE f.resource_id=? OR f.id=?`（两处都用 `share_id`，`ORDER BY (f.resource_id=?) DESC` 保证旧语义优先），并把收尾的 `UPDATE … WHERE resource_id=?` 改为按**命中的行 id** 更新（否则按 bubble.id 命中的行永远写不回 `path`）。既有语义不变：仍走 `_identify_peer` 验签/配对+来源地址、仍校验 `file_name` 与声明大小、同名仍走 `_unique_destination`、重复提交仍 409。

### G2 未配对首触文本不再静默丢弃（P0，可修 → 已关，**读侧降级**）

**根因**：官方桌面端**没有任何「接受配对」入口**，我们回 403 时官方 UI 仍显示「已发送」，用户视角就是消息消失（官方日志逐字 `发送失败: status code: 403, sender bfd8a976-… is not paired`）。

| | 证据 |
|---|---|
| 修复前 | `POST /bubble`（未配对、来源已在设备表）→ `403 sender … is not paired`；我方零入库 |
| 修复后（验收脚本） | `POST /bubble` 同上 → **200 `received bubble`**，落库且 `bubbleChanged.trust == "unverified"`，`store.is_paired(fp)` 仍为 **False** |
| 修复后（陌生来源不变） | 设备表里没有的 `from` → 仍 `403 … is not paired`、零入库（`test_unknown_sender_is_still_403_and_stores_nothing`） |
| 修复后（地址不符不变） | 设备表登记 `192.168.137.9`、实际来源 `127.0.0.1` → 仍 **403**、零入库（`test_wrong_source_address_is_still_403`） |
| 修复后（限流） | 同一来源 60 s 内第 21 条 → **429 `unverified sender rate limited`**（`_UNVERIFIED_BUDGET=20`，滑窗 60 s） |

放行条件（缺一不可）：`bubble.type == 0` **且** `content` 是字符串 **且** 请求**完全没带签名头**（`X-Rd-Fp/Ts/Nonce/Sig` 一个都没有）**且** `persistence_devices` 里该 fingerprint 的记录**就在本次请求的来源地址上**。

> 「没带签名」这一条是本轮修完第一次跑全量才发现的回归：第一版实现只看「不 trusted」，于是**坏签名/过期/重放**的请求也被收进了这条弱路径（`test_secure_channel.py` 的两条用例直接变红）。现在由 `server._carries_signature()` 先判：带了签名却验不过的一律保持 403，坏签名绝不会因为这条降级而绕开签名层。两条回归用例：`test_bad_signature_never_falls_into_the_unverified_path`、`test_replayed_nonce_never_falls_into_the_unverified_path`。

**能力边界一个字都没松**（同一来源的每条都被钉住）：

| 通道 | 未配对来源结果 | 测试 |
|---|---|---|
| 文本气泡 | 200 + `unverified` 落库 | `test_same_address_unpaired_text_is_kept_and_flagged` |
| 文件气泡（写侧） | **403** | `test_unverified_sender_gets_no_privileged_channel` |
| `/file` 字节上传 | **403**（仍需 `store.is_paired(from_device)`） | 同上 + `test_unpaired_and_source_mismatch_cannot_upload` |
| `/intent clipboard` | **403**（剪贴板一次都没被改写） | `test_unverified_sender_gets_no_privileged_channel` |
| `/intent rdShell` | **403**（先配对、再 `capability_grants` 的 `exec`） | 同上；`shell_audit()` 为空 |
| `/intent rdAgent` | **403**（`agent.py:131` 的 `is_paired` 闸门没动，未验证文本进不了 agent） | 同上；`agent_inbox()` 为空 |
| `capability_grants` | 空（`store.grants(fp) == []`） | `test_same_address_unpaired_text_is_kept_and_flagged` |

标记方式（**读侧派生，不落库、不做 schema 迁移**）：`presence.trust_level(store, fp)` 返回 `paired` / `unverified` / `unknown`，三处消费：

1. `Store.bubbles()` 的每条记录带 `trust` —— 所以 **GUI 历史、`/api/bubbles`、`/api/overview` 都自动带上**（它们都走这一个函数）；
2. `bubbleChanged` 事件带 `trust="unverified"`，实时视图立刻能打标；
3. GUI 聊天视图对 `trust == "unverified"` 的**接收**文本行加一行 `未验证设备 · 这条消息的来源尚未配对` 徽标（`gui.py` 的 `_bubble`，仅此一处改动）。

**为什么派生而不是落库**：`pair_devices` 是唯一的信任来源。落一个 `trust` 列就会产生「库里说 unverified、配对表说已配对」的分裂状态，而且需要迁移。派生值天然满足「设备后来配对了，**历史消息的 trust 随之升级**为 paired」——`tests/test_bubble_paths.py::BubbleTrustTests` 与 `tests/test_desktop_pair.py::test_bubbles_expose_the_trust_level` 都钉住了这条升级行为。GUI 的行签名里也带上了 `trust`，所以升级时徽标会真的消失（否则行不会重建）。

**并发前提与失败姿态**：`trust_level()` 跑在 GUI 的渲染路径上（`Store.bubbles()` 里）。两个实例共用一个 state 目录、WAL checkpoint、杀毒软件句柄都可能造成瞬时 `sqlite3.OperationalError: database is locked`。所以它是 `never raises` 的：任何读失败都退化成 `unverified`（保守方向 = 多显示一个角标），而不是把整个聊天列表打断。这个退化**不会**放宽任何东西——真正的信任判定仍在写侧的 `pair_devices`。用例：`test_sqlite_error_never_breaks_the_bubble_list`。

残余风险（有意接受，必须写下来）：同网段主机只要先 announce（进入设备表），就能让我们**收下**它的文本并显示；这正是官方 Android 客户端的行为，也是「官方桌面端没有配对入口」这一事实逼出来的取舍。写侧（文件/剪贴板/exec/agent）没有跟着放宽。

### G3 `/group/v1/command` resolve 应答信封（P1，可修 → 已关）

| | 证据 |
|---|---|
| 修复前 | 未命中 → `404 {"error":"找不到群组"}`；命中 → `{"action","code","data":{…}}`（官方解析不到） |
| 修复后（未命中，验收脚本逐字对比） | 官方 `200 {"groups": []}` / 我方 `200 {"groups": []}` —— **逐字同形** |
| 修复后（命中） | 我方 `200 {"groups":[{"groupId":"d1daab9f-…","groupName":"RD29-INTEROP 群","memberCount":1}], "action":"resolve","code":"8929","data":{…}}` |

安全不变量（v2.8.0 红队 H 的红线）保持不变：未验签的调用在 `groups[]` 里只拿 `groupId/groupName/memberCount`，**没有** `members`；只有群成员本人在记录地址上（或带有效签名）才拿完整成员表。顶层仍保留旧的 `action/code/data` 三件套，v2.8.x 的调用方不破。回归：`tests/test_group_sync.py::GroupResolveEnvelopeTests`、`tests/test_group_resolve_leak.py`（后者的「未命中」断言按官方信封从 404 改为 200/`{"groups":[]}`，安全断言一条没动）。

> 提醒：命中时 `groups[]` 里**除 `groupId/groupName/memberCount` 之外的字段名**仍无官方样本（官方建群要 MAX 订阅，见 G16），所以按 baseline 的建议只发这三个字段，不猜 `code`/`owner` 等键。

### G4 自报身份用真实设备端口（P1，可修 → 已关）

| | 证据 |
|---|---|
| 修复前 | `model.ping_v2_body()` 的 `port` 一律取 `DEVICE_PORT(8891)`；`routing.resolve_live()` 也硬写 `device_port=DEVICE_PORT` → 官方把我们记成 `port=8891`，随后把消息发到 **它自己的** 8891（自环） |
| 修复后（验收脚本） | 我方 `/ping_v2` 应答 `fp=0bdf2d1b… port=58993`，与实例真实设备端口 **58993** 一致（脚本每次随机取空闲端口，所以这条不可能靠巧合通过） |
| 修复后（单测） | `test_resolve_live.py::AdvertisedPortTests` 6 条：`FLIX_DEVICE_PORT` 优先 / 取本机 daemon 真实端口 / 缺省回落 8891 / `resolve_live` 自报真实端口 / 显式 `device_port=` 优先 / `flix ping` 默认与显式开关 |

端口来源（从便宜到显式）：`FLIX_DEVICE_PORT` → 回环 Desktop API `/api/overview` 的 `self.port`（缓存 10 s）→ `DEVICE_PORT`。**只认 `/api/overview`**：官方 8898 也答 `/api/self`（且报的是它自己的 API 端口），若拿 `/api/self` 判会把我方设备端口误写成 8898 —— 这条有专门用例（`test_official_desktop_api_is_not_mistaken_for_ours`）。

### G5 `--alias` 持久化（P1，可修 → 已关）

| | 证据 |
|---|---|
| 修复前 | `cli.py:1409-1410` 只做内存覆盖，独立进程（`flix ping`/`send-text`/GUI 自己的调用）仍自报 store 里的主机名 |
| 修复后 | `flix serve --alias RD-PROBE-29` 把 alias 写回 `prefs.identity.alias`（fingerprint 不动），其它进程 `load_or_create_identity` 立即看到新名字；`test_desktop_pair.py::AliasPersistenceTests` 钉住「改名不改身份 / 另一进程可见 / 空别名不改动」 |

### G6/G7/G8 Desktop API 契约（P1，可修 → 已关，**只做加法**）

| 差距 | 修复前 | 修复后 | 证据 |
|---|---|---|---|
| G6 `/api/devices` 行 | `fingerprint/alias/deviceModel/port/version/ip/os/seenAt` | 追加 `id`(=fingerprint)/`deviceType`/`online`/`paired`，**旧字段全留** | 验收脚本：`official_row_keys=['alias','deviceModel','deviceType','id','ip','online','paired','port'] / missing_in_ours=[]` |
| G6 `/api/self` | 已含官方 8 键（多 `pid`） | 不变 | `missing_in_ours=[]` |
| G7 `/api/send-text`、`send-files` 参数 | 只认 `to` | `to` 或 `deviceId`（两个都试，旧的优先）；缺两者仍 `400 bad-params` | `deviceId -> 400 results=1`（进投递流程，不是参数错）/ 缺 key → `400 'bad-params'` |
| G8 CORS / OPTIONS | `OPTIONS` → 405，无 CORS 头 | `204` + `Access-Control-Allow-Origin: <回环 Origin>` + `Allow-Methods/Headers`/`Vary`；**非回环 Origin 仍 403** | 官方 `204 acao='*'` / 我方 `204 acao='http://127.0.0.1:8892'`；`Origin: https://evil.example` → `403` |

**守卫没有放宽**（这是本项唯一值得强调的事）：`_localhost_guard` 的 Host 检查、Origin 检查、mutation 必须 `application/json`（415）三条全部保留且**先于** OPTIONS 分支执行；CORS 只回显**回环** Origin，**不**发 `*`、**不**发 `allow-credentials`（无认证的回环 API 上发通配源就是 DNS-rebinding 洞）。用例：`test_foreign_origin_is_still_forbidden`（GET/OPTIONS 双验）、`test_mutations_still_require_json`。

### G9 `cancelReceive`（P1，可修 → 已关）

| | 证据 |
|---|---|
| 修复前 | 无该分支，一律 `500 receive intent failed`；官方日志 `sendCancelMessage发送失败: status code: 500` |
| 修复后（不存在） | 官方 `500 'receive intent failed'` / 我方 `500 'receive intent failed'` —— 同非 200 语义 |
| 修复后（存在） | 我方 `200 {0: success}`，并把该行的 `waiting_for_accept` 置 0（`path` 保持 NULL，UI 不会显示成「已下载」） |

安全：状态变更入口，所以要求被引用的 file 气泡的 `from_device` **已配对**；未配对/伪造来源保持 500（`test_cancel_receive_keeps_500_for_missing_or_unpaired` 钉住「未配对来源不得改动待收状态」）。

### G10 `POST /heartbeat`（P1，可修 → 已关）

官方 `200 I'm living` / 我方 `200 I'm living`（验收脚本逐字对比）。不要求配对、不落任何状态。

### G11 `POST /dir_manifest`（可修但**需协议样本** → 部分实现，如实标注）

| | 证据 |
|---|---|
| 修复前 | 无路由 → `404 Route not found` |
| 修复后（缺参数） | 官方 `400 'share_id required'` / 我方 `400 'share_id required'` —— **逐字一致** |
| 修复后（已知 share_id） | 我方 `200 {"share_id":…,"files":[{"name","size","received"}]}`（**best-effort，无官方样本**） |
| 修复后（未知 share_id） | 我方 `404 Route not found` |

**为什么停在「部分实现」**：我们只握有「缺参数」这一条逐字证据；带 `share_id` 的正常响应形状、以及「目录级传输」的语义（官方新版能力）从未采集到。凭空造一个形状比诚实标注更糟——调用方会以为我们支持目录传输。所以：缺参数按官方逐字回，其余明确标注**未验证**，等下一轮拿到协议样本再补。

### G12 `POST /bubble` 解析失败码（可修/低优先 → 明确不改）

官方 `500 receive bubble failed`，我方 `400 receive bubble failed`。两者都是非 200，官方按非 200 判失败，语义等价；改成 500 会让「我们的解析错误」和「我们内部崩了」混在一起，**故意保留 400**。

### G13/G14/G15 官方不实现（我方超集，不动）

- G13 `/api/bubbles`：官方恒 `[]`（只回内存视图），我方回真历史 —— 超集，保留。
- G14 `/api/overview`、`/api/groups`、`/api/pair-link`、`/api/media/*`、`/api/adb/*`：官方 `404 {"error":"not found","path":…}`，我方有实现 —— 互通上不需要对齐。
- G15 `/download/<id>`、`/upload`、`/speedtest`、`/thumbnail`、`/group/v1/thumb`：双向都 404，**这版官方确实没有**，旧文档里的 `[?]` 可以结案。

### G16 群创建（付费 → 不做）

需要官方 MAX 订阅（本机 `vipRemainingDays=-23`）。官方侧建群不可测，`/group/v1/command` 也只能做「加入/解析已有群」这一半。**不支持**：我们不宣称能参与官方建群流程。

### G17 `askPairDevice` 是否落官方 `pair_devices`（需真机 → 不做）

3 次实测（含正确 `verifyCode=2199`）官方都回 `{0: success}`，但官方 `pair_devices` **没有**新增我方 fingerprint（仍 7 行）、`notification_pair_devices` 为空。**结论：不支持自动配对官方客户端**，需要有人在官方 UI 上点「允许」才可能落库。要确认得有人在官方桌面端前台盯一次对话框（`%APPDATA%\com.ifreedomer\flix\log\*.log` 搜 `_replyPairDecision` / `notification_pair`）。

### G18 官方 → 我方「未配对可用」（需真机 → 已用 G2 绕开一半）

官方桌面端「添加更多设备」只有 IP+端口、没有配对码入口，端到端配对只能由我们这侧推。G2 之后**文本**在未配对下也能到达并被标记；但文件名/剪贴板/执行仍然需要配对，这一半必须等官方 UI 有入口（或 G17 有结论）才能宣称「互通」。——**不支持**：未配对下的文件/剪贴板/远程能力。

---

## 2. `--no-announce` 语义收紧（P0-3，安全项 → 已关）

### 2.1 事故回顾（必须让每个起隔离实例的人看到）

t1 起的第一版隔离实例只加了 `--no-announce`（**没有** `--no-clip-sync`、没有黑洞多播口），12:22:37 发生了：

```
[flixd] discovery multicast via 192.168.238.51
[discover] THEWANG (4c4ca286) at 192.168.237.7:8891
[pair] auto-connected THEWANG (4c4ca286)
[clip-sync] 15a67420fe59 -> 1 paired device(s)
```

即 `--no-announce` 只关了「发 announce」，**监听 UDP 8891、自动配对、剪贴板外发全都还在**，于是把一个真实局域网对端自动配了，并把本机剪贴板发了一次。这是本轮最有价值的发现。

### 2.2 现在的语义矩阵

| 模式 | 发 announce | 监听/处理 announce | 自动配对 | 主动扫 /24 | 周期广播 | presence 探测 | 入站服务 |
|---|---|---|---|---|---|---|---|
| 默认 | ✅ | ✅ | ✅ | ✅（60 s） | ✅（30 s） | ✅（60 s） | ✅ |
| `--no-announce` | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | ✅（`/bubble` `/intent` `/file` `/api/*` 照常可达） |
| `--no-announce --listen-announce` | ❌ | ✅（只记设备表/刷新 presence） | ❌ | ❌ | ❌ | ❌ | ✅ |

默认值一律没改（`autoPairLan` / `autoConnect` 仍为开）；被改的只有「`--no-announce` 到底关了什么」。手动 `flix pair` / `flix ping` 在任何模式下都能用。

**presence 探测为什么也要停**：它每 60 秒对设备表里的每一条发一次 `/ping_v2`，而 `ping_v2` 的官方语义是「把请求体里的 `deviceModal` upsert 进**对端**设备表」——也就是一条出站写操作（G4 的现场就是这么暴露出来的）。隔离实例若还带着上一次实验留下的设备表，这个循环就会持续往局域网对端写。借助临时 `APPDATA` 它本来就是空转，但把语义说清楚比依赖「正好没数据」更可靠。

守卫是**双保险**：`Discovery.start()` 不调用（socket 都不开），且 `on_device` 在 `listen=False` 时直接 return（将来若有人把发现回调接到别的来源上，也不会改本地状态）。`/api/discover/scan` 在隔离模式下回 `503 scan-disabled`（`scan_fn=None`）。

> `config.py` **未改**：队长裁决「默认值一律不改」，所以 `autoConnect`/`autoPairLan` 的默认值保持为开，隔离由 `daemon_runtime` 的出入口闸门实现（单一位置、可测、不影响用户现有 LAN 用法）。

测试（`tests/test_auto_pair_v280.py::NoAnnounceIsolationTests`，跑真 `run_daemon`、只把 Discovery/服务/自动配对换成假件）：
- 默认模式：`started=True`、有 announce、`scan_fn` 非空、发现即配对（旧行为不变）；
- `--no-announce`：`started=False`、`announces==[]`、`scan_fn is None`、**硬塞一个 announce 进回调也不配对、不写设备表**、presence 探测日志不出现；
- `--listen-announce`：`started=True`、`announces==[]`、不配对，但设备被记进表。

### 2.3 隔离实例操作清单（照抄）

```powershell
$iso = "$env:TEMP\rd_iso_appdata"; New-Item -ItemType Directory $iso -Force
$env:PYTHONPATH="src"; $env:QT_QPA_PLATFORM="offscreen"; $env:APPDATA=$iso
python -m flixcli.cli serve --device-port 28991 --api-port 28998 --web-port 0 `
    --no-announce --no-clip-sync --multicast-if 203.0.113.77 --alias RD-PROBE-29
```

四条都要有：`--no-announce`（不发不收不配对不扫）+ `--no-clip-sync`（**剪贴板同步是独立开关，`--no-announce` 不关它**）+ 黑洞多播口（双保险）+ 临时 `APPDATA`（别用它读你真实的配对表）+ 28xxx 端口（别撞用户正在用的 18991/18998）。写入类探测只允许 `127.0.0.1`。

为了让人不会漏掉第 2 条，隔离模式下若 `clip_sync` 仍开着，daemon 会在 stderr 打一行：

```
[flixd] WARNING --no-announce does not disable clipboard sync: already-paired devices still receive your clipboard. Add --no-clip-sync for an isolated experiment.
```

---

## 3. 新增 / 变更行为一览

| 位置 | 变更 |
|---|---|
| `server.py` `file_post` | `/file` 按 `resource_id` **或** bubble id 匹配；收尾 UPDATE 按命中行 id；`share_id`/`file_name`/大小/同名/重复提交的既有校验不变 |
| `server.py` `bubble_post` | 未配对文本（同址已登记）→ 落库 + `trust=unverified` + 200 + 仍发配对提示；每来源 20 条/60 s 预算，超出 429 |
| `server.py` `_group_resolve` | 恒 200，顶层 `{"groups":[…]}`；未命中逐字 `{"groups":[]}`；保留 `action/code/data` |
| `server.py` `intent_post` | 新增 `cancelReceive` 分支（存在→`{0: success}`，不存在/未配对→500） |
| `server.py` 路由 | 新增 `POST /heartbeat`、`POST /dir_manifest` |
| `presence.py` | 新增 `TRUST_*` 常量与 `trust_level(store, fp)`（读侧派生，不落库） |
| `config.py` | `Store.bubbles()` 每条记录带 `trust`（派生），因此 GUI 历史 / `/api/bubbles` / `/api/overview` 一致透出 |
| `gui.py` | **仅新增** unverified 徽标渲染：`_bubble(..., trust=)` 对 `unverified` 的接收文本行显示「未验证设备 · 这条消息的来源尚未配对」，并让 `trust` 进时间线行签名（配对后徽标自动消失）。其它一处未动 |
| `routing.py` | 新增 `local_advertised_port()`（`FLIX_DEVICE_PORT` → `/api/overview` self.port（10 s 缓存）→ 8891）；`resolve_live(..., device_port=)` 用真实端口自报 |
| `cli.py` | `flix ping --device-port` 默认改为「本机真实设备端口」（显式仍优先）；`serve --alias` 持久化；新增 `serve --listen-announce` |
| `daemon_runtime.py` | `--no-announce` = 不发 / 不收 / 不自动配对 / 不扫网段 / 不 presence 探测；`--listen-announce` 只收不发；隔离模式剪贴板告警 |
| `desktop_api.py` | `/api/devices` 追加 `id/deviceType/online/paired`；`send-text`/`send-files` 兼容 `deviceId`；`OPTIONS` → 204 + 回环 CORS（守卫先执行，不放宽） |

---

## 4. 明确不做 / 做不到的（附证据）

| # | 项 | 分类 | 本轮处置与证据 |
|---|---|---|---|
| G16 | 官方建群 | 付费 | 本机 `vipRemainingDays=-23`，官方建群不可测；我们只支持本地建群 + 解析/加入已有群（resolve） |
| G17 | 自动配对官方客户端 | 需真机 | 3 次 `askPairDevice`（含正确码）后官方 `pair_devices` 无新增；需人在官方 UI 点「允许」。**不支持**自动配对官方 |
| G18 | 未配对下的文件/剪贴板/远程 | 需真机 | 官方桌面端无配对入口；文本已按 G2 处理，其余仍需配对（能力边界不降级） |
| G11 | 目录级传输 `dir_manifest` 的响应形状 | 需协议样本 | 只有「缺参数」逐字证据；已知 `share_id` 的返回是 best-effort、**未验证**，不宣称支持 |
| G13-G15 | `/api/bubbles`、扩展路由、`/upload` `/download` `/speedtest` `/thumbnail` | 官方不实现 | 双向 404 / 官方恒空数组；我方保留超集，不对齐 |
| G12 | `/bubble` 解析失败码 400 vs 500 | 可修但故意不改 | 两者都非 200，语义等价；400 更能区分「报文错」与「服务崩」 |
| — | `/api/events` 连上即推初始 `devicesChanged` 快照、`bubbleChanged` 统一包 `payload` | 本轮未做 | baseline §2.2 #23 的真实差异，但不在本任务 G6/G7/G8 范围内，且不影响任何投递路径；已记录为下一轮候选 |
| — | 发送侧 `bubble.to` 放地址串（而非指纹） | 已知低危偏差 | 官方照收（只用它做展示/路由标记），本轮不动发送侧协议 |

---

## 5. 写作范围例外（逐条记录 + 为什么不算放宽）

t5 的原始写作范围是 `server.py/files.py/groupchat.py/presence.py/routing.py/cli.py` + 部分测试；实际改了 7 个范围外文件：`desktop_api.py`、`daemon_runtime.py`、`config.py`、`tests/test_auto_join.py`、`gui.py`（以上队长已 amend / 专项授权）、`tests/test_group_resolve_leak.py`、`tests/test_desktop_pair.py`（G3/G6-G8 的连带测试改动，队长已复核并入契约）。逐条记录于此。

### 5.1 `src/flixcli/desktop_api.py`（G6/G7/G8）

- **为什么**：t5 的验收要求 `official_desktop_interop.py` 断言「我方 Desktop API 关键路由与官方 `/api/*` 形状一致」，而这三项差距的实现文件就是它；不授权则验收只能靠 SKIP 通过。
- **只做了什么**：`/api/devices` 追加 4 个官方字段（旧字段全留）；`send-text`/`send-files` 增加 `deviceId` 别名（`to` 仍优先）；`OPTIONS` → 204 + 回环 Origin 的 CORS。
- **怎么证明没放宽**：`_localhost_guard` 的三条检查（Host 回环 / Origin 回环 / mutation 必须 JSON）一行没删且**先于** OPTIONS 执行；CORS 只回显回环 Origin，不发 `*`、不发 `allow-credentials`；`/api/media/sessions` 等 t3 新增路由与契约未触碰。用例：`test_foreign_origin_is_still_forbidden`、`test_mutations_still_require_json`、`test_options_preflight_is_204_with_loopback_cors`（明确断言不是 `*`）。

### 5.2 `src/flixcli/daemon_runtime.py`（P0-3 安全项）

- **为什么**：`--no-announce` 的实际语义完全由这里决定（`Discovery.start()`、`clip_sync_loop`、`startup_scan`、`_maybe_auto_connect`）。不碰它就无法关闭 §2.1 的事故路径。
- **默认值**：一个都没改（`autoPairLan`/`autoConnect` 仍开、`announce=True` 仍是默认）。
- **怎么证明没放宽**：默认模式行为不变的用例（`test_default_mode_still_does_everything_it_did`）；隔离模式三条反向用例（监听未开 / 公告为空 / 扫描入口为 None / 硬塞 announce 不配对不写表）。

### 5.3 `tests/test_auto_join.py`（队长已追认）

- 唯一改动：`FirstContactTests::test_first_message_prompts_then_pairs` 的期望从「403 + 零入库」改为「200 + 落库 + 仍未配对 + 仍发配对提示」。这是 G2 的**同一行为**的另一面，不改这条用例就等于不允许修 G2。
- 同文件 `test_forged_sender_never_prompts`（伪造 from → 403、无提示）**未改**，继续守住写侧边界。

### 5.4 `tests/test_group_resolve_leak.py`（未在 amend 清单里，如实记录）

- 唯一改动：`test_unknown_code_keeps_official_404_shape` → `test_unknown_code_keeps_official_envelope`，断言从 `404 {"error":"找不到群组"}` 改为 `200 {"groups":[]}`（G3 的官方信封）。
- 该文件的**安全断言一条没动**：未验签命中时不得出现 `members`、不得出现成员 fingerprint；签名成员仍拿完整表 + `you`。改名 + 改一条状态码，是「信封对齐」不可避免的连带修改。

### 5.5 `tests/test_desktop_pair.py`（队长已追认并入契约）

- 这是仓库里唯一的 Desktop API 测试文件（`make_desktop_app` 的真实 aiohttp 夹具）。新增 `DesktopContractTests`（G6/G7/G8 + 守卫 + `/api/bubbles` 的 trust 透出）与 `AliasPersistenceTests`（G5），既有 4 条 `PairApiTests` 未改。

### 5.6 `src/flixcli/gui.py`（队长专项授权，仅一处）

- **为什么**：`trust` 只出现在 API/事件里时，桌面上那条陌生来源的消息和可信消息长得一模一样——「标记」等于没做。
- **只做了什么**：`_bubble()` 多收一个 `trust` 参数，`unverified` 的**接收**文本行在正文与时间之间插一行「未验证设备 · 这条消息的来源尚未配对」；`_timeline_items()` 的行签名带上 `trust`（配对后徽标必须真的消失，否则同一行不会被重建）。
- **没做什么**：`gui.py` 其它任何逻辑（布局、发送、媒体、设置、通知）一行未动；没有新增样式表条目（走既有 QLabel objectName `bubbleTrust`，未命中样式时按默认样式渲染，不会破主题）。用例：GUI 既有 102 条（`test_gui_*.py`）全绿。

---

## 6. 安全边界复核（一句话版）

| 通道 | 需要配对 | 需要能力授权 | 本轮是否变化 |
|---|---|---|---|
| 文本气泡 | 否（同址已登记则收下并标 `unverified`） | — | **是**（G2，读侧） |
| 文件气泡 / `/file` 字节 | **是** | — | 否 |
| 剪贴板 intent | **是** | — | 否 |
| `rdShell` exec | **是** | `exec` | 否 |
| `rdAgent` | **是** | — | 否 |
| `rdGroupSync` | **是**（或已是群成员） | — | 否 |
| `/shell/pty`、`/webrtc/*` | **是** | `exec` / `screen` / `control` | 否 |
| 群 resolve 成员表 | 未验签只给群名 + 人数 | — | 否（信封变，粒度不变） |
| `cancelReceive` | **是**（被引用气泡的发送方必须已配对） | — | 新增，取最严 |

验签（有密钥时必须过、坏签名不降级）、来源地址自愈（仅基础通道、仅私有网段）、特权通道地址漂移拒绝 —— 三条 v2.8.0 契约均未改动，相关测试（`test_secure_channel.py`、`test_identity_v280.py`、`test_hardening.py`、`test_capability_grants.py`）全绿。

---

## 7. 验收命令与结果

```powershell
cd C:\Users\Administrator\Documents\deepseek-harness\default-workspace\relaydesk\flix-cli
$env:PYTHONPATH="src"; python tests/integration/official_desktop_interop.py
# 最后有效验证：2026-12-10 13:46 与 14:00（官方 Flix 桌面端 PID 41276，2.4.0+127）
#   两次都是 合计 22 项：22 PASS / 0 FAIL，exit 0
# 2026-12-10 15:21 起：官方客户端已退出（15:05:54 之后 8891/8892/8898 全部拒绝），
#   脚本按设计打印 [ENV] 并 exit 3 —— **这是预期行为，不是回归**。

$env:PYTHONPATH="src"; $env:QT_QPA_PLATFORM="offscreen"; python -m pytest tests -q --ignore=tests/e2e.py
```

### 7.0 退出码（约定）

| code | 含义 | 该做什么 |
|---|---|---|
| 0 | 全部 PASS | 互通验收通过 |
| 1 | 官方在线，但有断言 FAIL | 看逐项证据定位互通/代码问题 |
| 2 | 安全阈值（非回环目标） | 改目标；本机连着真实局域网对端，不许外发 |
| 3 | **环境缺失**：官方客户端不在线，或认不出它的身份 | 启动官方 Flix 桌面端再重跑。**3 永远不等于通过** |

「环境缺失」两种形态都归 3：① 8891/8898 连不上；② 端口能连上但不是官方（本机
13:46 之后 8891 被旧版 RelayDesk 2.6.5 占着）。后者由身份锚点判定：官方
`/api/self` **不带 `pid`**、字段覆盖官方 8 键，且 `/api/overview` → 404（那是我们的
扩展）。缺这个锚点就不认任何设备面，也就不会「拿错的对端自我背书」。

全量测试：

```powershell
$env:PYTHONPATH="src"; $env:QT_QPA_PLATFORM="offscreen"; python -m pytest tests -q --ignore=tests/e2e.py
# 2026-12-10 14:02 实跑：793 passed / 12 skipped / 0 failed（300.12s，exit 0）
# 基线（2026-12-10，t1 记录）是 717 passed / 7 failed / 6 skipped：那 7 条环境型红
# 已由审计轮（t4）收口，本轮新增的是互通用例，**没有新增失败**。
```

验收脚本逐项（全 PASS）：

```
ping_v2 官方对空 deviceModal 回 400 Bad Request
ping_v2 官方应答是双重编码的 deviceModal（可解析）
ping_v2 我方应答同形且自报真实设备端口（G4）
POST /bubble 回 200 'received bubble' 并落库
未配对首触文本被收下并标记 unverified（P0-2），且仍未配对
/intent clipboard 回 {0: success} 且本机剪贴板被写入
/intent clipboard 对未配对来源仍 403（能力边界未放宽）
POST /file 按 bubble.id 匹配并真实落盘（G1，sha256 一致）
POST /file 未知 share_id 仍 404 Route not found
/group/v1/command 未命中群时与官方同形（G3）
/group/v1/command 命中群时用顶层 groups 数组回群信息
POST /heartbeat 与官方逐字一致（G10）
POST /dir_manifest 缺 share_id 与官方逐字一致（G11，部分实现）
cancelReceive 气泡不存在时与官方同为 500（G9 非 200 语义一致）
cancelReceive 气泡存在时回 {0: success}（G9）
GET /api/self 字段集覆盖官方契约（G6）
GET /api/devices 行字段覆盖官方契约（G6，旧字段保留）
GET /api/settings 字段集覆盖官方契约
OPTIONS 预检 204 + 回环 Origin 的 CORS（G8）
非回环 Origin 仍被拒（守卫未放宽）
/api/send-text 接受官方 deviceId（G7）
/api/send-files 接受官方 deviceId（G7），缺 key 仍 bad-params
```

脚本的安全边界（写死在代码里）：只允许回环目标（非回环 `exit 2`）；不启动 daemon（进程内 `make_app`/`make_desktop_app`，无 UDP、无自动配对、无剪贴板外发）；对官方只做 `POST /ping_v2` 一次——用**固定测试身份** `RD-PROBE-29 / 0bdf2d1b-…`（官方设备表里本来就有这条），**不新增身份**、不写官方的时间线/下载目录/剪贴板。

### 7.1 新增/变更的单元测试（守卫清单）

| 文件 | 用例 | 钉住什么 |
|---|---|---|
| `tests/test_transfer_security.py` | `OfficialDesktopWireTests`（6 条） | `/file` 按 bubble.id 落盘 + sha256、未知 share 仍 404、`cancelReceive` 存在/不存在/未配对、`/heartbeat`、`/dir_manifest` |
| 同上 | `UnverifiedTextTests`（7 条） | 同址未配对 200 + `unverified`；陌生来源 403 零入库；地址不符 403；坏签名/重放 nonce **不**降级；未配对来源对剪贴板/rdShell/rdAgent/文件全部 403；限流 429 |
| `tests/test_desktop_pair.py` | `DesktopContractTests`（7 条）+ `AliasPersistenceTests` | `/api/devices` 官方字段 + 旧字段、`deviceId` 兼容、OPTIONS/CORS（且不是 `*`）、外来源仍 403、mutation 仍要 JSON、`/api/bubbles` 透出 `trust` 且配对后升级、alias 持久化不改身份 |
| `tests/test_resolve_live.py` | `AdvertisedPortTests`（7 条） | 真实设备端口自报的优先级链；官方 8898 不会被误认成我们；`flix ping` 默认与显式开关 |
| `tests/test_group_sync.py` | `GroupResolveEnvelopeTests`（2 条） | 未命中逐字 `{"groups": []}`；命中用顶层 `groups` 且未验签不吐成员指纹 |
| `tests/test_auto_pair_v280.py` | `NoAnnounceIsolationTests`（3 条） | 默认模式不变；`--no-announce` 不监听/不发/不配对/不扫/不探测；`--listen-announce` 只收 |
| `tests/test_bubble_paths.py` | `BubbleTrustTests`（4 条） | `bubbles()` 带 `trust`；`unverified` → 配对后**历史行升级**为 `paired`；陌生来源 `unknown`；DB 报错（`database is locked`）退化成 `unverified` 且不打断列表 |
| `tests/test_group_resolve_leak.py` | 1 条断言按官方信封更新 | 未命中 404 → 200/`{"groups":[]}`（安全断言一条没改） |
| `tests/test_auto_join.py` | `FirstContactTests` 1 条按 P0-2 更新 | 未配对首触 200 + 落库 + 仍未配对 + 仍发提示 |

### 7.2 复跑注意

- 官方桌面端不在跑时，脚本 FAIL 一条「自动发现」并 `exit 1`（这是互通验收，官方不在场就没有可验收的对象）。
- 每次运行会创建一个临时目录（`%TEMP%\rd29-interop-*`）并在其中落一个测试文件，结束时整目录删除；`--json` 可拿到机器可读的逐项结果。
- 官方设备表里 `RD-PROBE-29` 那行的 `port` 会被本次 `ping_v2` 刷新成脚本当次的随机回环端口（这是 `ping_v2` 的官方语义），alias/fingerprint 不变。

---

## 8. 残留与需要用户手工处理的事

1. **官方设备表里 4 条 127.0.0.1 垃圾行**（t1 残留，`RD-PROBE-29` / `RD29-PROBE-ghost` / `RD29-PROBE-ghost2` / `probe`）：官方 Desktop API **没有删除路由**（`DELETE /api/devices/<fp>`、`DELETE /api/devices`、`POST /api/devices/remove|delete` 全 404），只能在官方 Flix 桌面端的设备卡片菜单里手工移除，或等它自然淘汰。本轮的验收脚本有意复用 `RD-PROBE-29`，**没有再新增身份**。
2. 官方 Downloads 里 t1 的探针文件已删除；本轮不动官方 Downloads（文件落盘只发生在我方临时目录）。
3. 未 commit / 未 tag / 未 push；没有 kill/重启任何用户服务（`RelayDesk serve` 18991/18993/18998、GUI、官方 Flix PID 41276 全程存活）。
4. 本轮唯一一次对外部进程的写入是 §2.1 记录的历史事故（已 kill 并清理），本任务期间**没有**向 `192.168.237.7` 或任何局域网对端发过任何消息/文件/剪贴板。
