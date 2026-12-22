# 官方 Flix × RelayDesk 能力与证据矩阵（competitive 单一真源 · 2/3）

> 对象身份与版本基线见 [filix-identity.md](filix-identity.md)；量化口径见 [metrics.yaml](metrics.yaml)。
> 本文只回答两件事：**官方自述有什么**、**本仓库源码里能指到哪个符号**。没有证据的地方写 `未验证`，不写推测。

## 0. 证据编号与口径

| 编号 | 来源 | 抓取时间 | 版本锚点 |
|---|---|---|---|
| **C1** | <https://flix.center/download> | 2026-12-15 | V2.5.0（2026-12-04） |
| **C2** | <https://flix.center/changelog> | 2026-12-15 | 2.5.0 及各历史版本条目 |
| **C3** | <https://api.github.com/repos/flix-pro/flix-mcp> | 2026-12-15 | 仅仓库元数据（README 未取） |
| **I9** | 本地记录 `docs/interop-v2.9.md` | 2026-12-10 | 官方 Windows **2.4.0+127** |

口径约定：
- **官方侧**：`C1/C2/C3` 是产品发布说明，只能支持「官方自述发布了该功能」，**不能**支持协议细节与性能数值。
- **RelayDesk 侧**：只认源码**符号名**（常量 / 函数 / 类 / 表 / 索引 / 路由）。行号会随并行改动漂移，
  因此**正文不写行号**，行号集中在文末 [§4 证据快照](#4-证据快照行号仅此处) 并带时间戳。
- **互通状态**：`I9` 的 `✅` 只对 **2.4.0+127** 有效；**2.5.0 全部为 `未验证`**。
- **比较对象不对称**：官方是面向人的成品客户端；RelayDesk 是 CLI/daemon + MCP + 桌面控制台。差异部分是产品形态，不默认记作缺陷。

状态符号：`✅ 互通`（I9 实测双向/单向通过）· `◐ 部分`（只覆盖一部分通道或仅一侧）· `⊘ 无等价证据`（仓库内未找到实现或证据）· `? 未验证`（有实现但未对照官方）· `× 官方未披露`

## 1. 能力矩阵

| # | 能力 | 官方证据（来源 · 版本 · 条目） | RelayDesk 源码证据（符号名） | 互通状态 | 结论与边界 |
|---|---|---|---|---|---|
| 1 | 支持平台 | C1 · 2.5.0 · Android 7+/iOS 15+/HarmonyOS 5+/Windows 10+/macOS 12+/Debian 11+/Ubuntu 20.04+ | `pyproject.toml`（`requires-python`、Windows/Linux 分类器）、`android/app/build.gradle.kts` 的 `applicationId`；打包脚本 `RelayDesk.spec`、`RelayDesk-macos.spec`、`RelayDesk-linux.spec` | `◐ 部分` | 官方公开清单含 iOS/HarmonyOS，本仓库无对应产物；Windows/macOS/Linux 桌面 + Android 工程在仓内可查。平台数不能直接比大小（官方成品 vs 仓库源码） |
| 2 | 局域网发现（组播公告） | C2 · 官方未逐字披露发现协议（`×`）；仅各版本反复出现"设备发现"优化条目（0.1.5/1.4.0/2.0.4） | `discovery` 模块（常量 `MULTICAST_GROUP`/`DEVICE_PORT`/`ANNOUNCE_BURST`；`build_announce`、`Discovery.start`、`Discovery.announce`） | `✅ 互通` | 广播/组播报文形状来自逆向与实机复放（本地记录），非官方文档；官方侧协议细节 `×` |
| 3 | 手动添加设备（ping_v2 握手） | C2 · 0.9.1 · 「新增手动连接设备，可扫码配对或手动输入 IP 和端口配对」；2.4.4 修复手动添加设备重启后无法自动重连 | `server.ping_v2_post`（路由在 `server.make_app`）；CLI `flix ping`（`cli.main` 注册） | `✅ 互通` | I9 记录官方 UI 添加成功（`README.md` 功能矩阵「手动添加」行，2.4.0+127） |
| 4 | 配对 / 信任与能力授权 | C2 · 0.9.1（扫码或 IP+端口配对）；2.5.0「新增…扫一扫入口，快速配对设备」 | `config` 的 `pair_devices` 表与 `Store.grants`；`server._accept_pair_secret`、`server._pair_intent`、`server._group_sync_intent`；`secure_channel.verify_headers`；`pairgate.PairGate`；`presence.trust_level` | `✅ 互通` | I9 记录双侧 `pair_devices` 落库（2.4.0+127）。官方桌面端无"接受配对"入口（`docs/interop-v2.9.md` §G2）→ 自动配对官方不可保证（§G17） |
| 5 | 文本消息（气泡） | C2 · 0.1.0（「像聊天一样传文件」首版）、1.5.1「文字内容转发」 | `server.bubble_post`；`outbox.send_text`、`outbox.flush`（失败排队 + 30 s 重投） | `✅ 互通` | I9：双向文本通过；未配对首触为读侧降级（落库 + `trust=unverified`），能力未放宽 |
| 6 | 文件传输（bubble + POST /file） | C2 · 0.1.0（图片/视频/任意文件）、0.6.5（发送文件夹）、2.1.3（文件夹不再压缩-解压） | `server.file_post`；`files` 模块（落盘与命名）；`webapp` 的 `.flixdownload` 原子写 | `✅ 互通` | I9：按 `bubble.id` 兜底匹配后真实落盘、sha256 一致（`docs/interop-v2.9.md` §G1） |
| 7 | 文件夹 / 目录级传输 | C2 · 0.6.5 发送文件夹；2.1.3 文件夹传输不再压缩-解压；2.2.1 修复多层文件夹嵌套 | `server.dir_manifest_post`（缺参数按官方逐字 `400 'share_id required'`，已知 `share_id` 的响应形状 **best-effort 无官方样本**） | `◐ 部分` | 只有"缺参数"一条逐字对齐证据；目录级语义未采集样本，不宣称支持目录传输（`docs/interop-v2.9.md` §G11） |
| 8 | 断点续传 / 离线预发送 | C2 · 1.5.1「新增文件预发送，设备离线状态时可预先发送文件」；2.2.1 修复"文件夹传输的断点续传异常"；0.5.2 新增文件断点续传 | 文本侧：`outbox.send_text` / `outbox.flush`（失败排队 + 30 s 重投 + TTL）。文件侧：检索 `server`、`files` **未见** `Range`/续传实现 | `⊘ 无等价证据` | 只能确认"文本离线队列"；文件的断点续传/预发送在仓库内没有可指的源码证据 → 记为无等价证据，不记为缺陷 |
| 9 | 跨设备剪贴板 | C2 · 0.6.0「新增跨设备复制粘贴功能」；1.3.0/2.2.3 多次修复 | `server.intent_post` 的 `ACTION_CLIPBOARD` 分支；`daemon_runtime.clip_sync_loop`、`daemon_runtime.set_clipboard_text`；`server.make_desktop_app` 的 `/api/send-clipboard` | `✅ 互通` | I9：剪贴板 intent 到达并写入本机剪贴板；未配对来源 `403`（能力边界未放宽） |
| 10 | 群组（建群 / 成员 / 群文本） | C2 · 2.4.0「新增群组同传，可建立群组批量传文件」 | `groupchat.new_group`、`groupchat.send_group_text`；`server.group_command_post`、`server._group_resolve`；`server.make_desktop_app` 的 `/api/groups*`；CLI `flix group create/add/join/leave/list/send/history` | `◐ 部分` | 官方建群需 MAX 订阅、不可测（§G16）；我们只对齐"解析/加入已有群"的信封（`docs/interop-v2.9.md` §G3）。不宣称完整群组兼容 |
| 11 | 群组文件同传（批量传文件） | C2 · 2.4.0「可建立群组批量传文件」 | 仓库内只找到**群文本**逐成员发送（`groupchat.send_group_text`；CLI `flix group send` 帮助文本为 "send text to every member"），未找到群内批量传文件的实现 | `⊘ 无等价证据` | 官方自述有群组批量传文件；RelayDesk 侧无源码证据 → 并列记录，不声称等价、也不声称官方实现有问题 |
| 12 | 群组会议 / 多人音视频 / 屏幕共享 | C2 · 2.4.0「新增群组会议，可快速建立多人视频通话及屏幕共享」「语音/视频通话支持缩小为悬浮窗」 | 媒体会话为**一对一**：`media_session.VALID_CAPABILITIES`、`media_session.MEDIA_CAPABILITY_GRANTS`、`media_session.SessionManager.request`；信令 `server.media_session_post`、`server.media_signal_post` | `⊘ 无等价证据` | 官方为多人会议形态；本仓库会话模型是一对一且自研协议，群组会议无等价证据 |
| 13 | 一对一投屏（屏幕共享） | C2 · 投屏首见 **2.0.4**「新增投屏」；2.1.4「新增投屏、远程控制等功能全面免费开放」；2.5.0「优化投屏和屏幕扩展的画面清晰度」「优化投屏的画面尺寸」 | `desktop_capture.grab_below`（macOS 窗口捕获）；`MEDIA_CAPABILITY_GRANTS`（`view → screen` 授权）；`server.make_desktop_app` 的 `/api/media/*` | `? 未验证` | 有自研实现在仓，但**不与官方媒体协议互通**，也未做双机长时间图像验证（`docs/interop-v2.9.md` 结论段）；只对 flixcli↔flixcli 有意义 |
| 14 | 屏幕扩展 / 副屏 | C2 · 2.0.4「新增副屏扩展」；2.5.0「修复屏幕扩展功能异常」「优化投屏的画面尺寸」 | 检索 `src/flixcli` 未见副屏/扩展屏专用实现 | `⊘ 无等价证据` | 官方有明确条目；本仓库无对应能力证据。产品形态不同（远端窗口 vs 系统级扩展屏），不做体验比较 |
| 15 | 远程控制（鼠标/键盘注入） | C2 · 2.0.4「新增远程控制」；2.3.0「优化远程控制界面显示效果」；2.1.4 免费开放 | `control.validate_event`（字段/序列/范围白名单）、`control.apply_event`（Windows `SendInput`）；能力映射 `MEDIA_CAPABILITY_GRANTS`（`control → control`） | `? 未验证` | 白名单式受限控制（不执行命令）；只 flixcli 间，未与官方远控对照 |
| 16 | 远程文件浏览（浏览并下载对方目录） | C2 · **2.1.4**「新增远程文件功能，可远程浏览并下载对方设备目录的文件」；2.4.3「修复远程文件子目录背景色异常」 | 无目录浏览路由；`server.dir_manifest_post` 仅"接收端清单 best-effort"；CLI 只有本地选文件发送（`flix send`） | `⊘ 无等价证据` | 官方有公开条目，本仓库没有等价的"远程浏览对方目录"能力证据；不写成"我们没有所以官方多"以外的结论 |
| 17 | 虚拟摄像头 | C2 · **2.4.4**「新增桌面端虚拟摄像头 beta（macOS / Windows），手机或相机画面可作为电脑摄像头使用」 | 检索 `virtual camera` / `vcam` 在 `src/flixcli` 零命中 | `⊘ 无等价证据` | 官方 beta 功能，本仓库无实现 |
| 18 | 网页版传输（对方免装 App） | C2 · **1.2.1**「新增网页版传输，另一端无需下载 APP 即可开启传输」；1.3.0「网页版支持加密连接/修改端口」 | `webapp.PIN_LENGTH`、`webapp.AuthThrottle`、`webapp` 的 `.flixdownload` 原子写；威胁模型 `docs/web-pin-threat-model.md`；CLI `flix serve --web-port` | `? 未验证` | 双方都有"浏览器即可用"的入口，但**不是同一套实现/协议**，不可能互访；官方网页版是否加密连接的强度未取证 → 不做安全性比较 |
| 19 | 消息同步 / 通知流转 | C2 · 2.0.4「新增消息同步」；2.0.5「跨设备复制粘贴和通知流转设备列表可手动删除」 | 收件历史 `Store.bubbles`；测试旁证 `tests/test_gui_notify.py`（本地通知） | `? 未验证` | 本仓库有本地通知与历史，但没有"通知流转到另一台设备"的可指实现；官方语义（跨端通知）与我们不同，`未验证` |
| 20 | MCP / AI 接口 | C3 · `flix-pro/flix-mcp` 公开、`archived:false`、TypeScript、2026-04-01 建仓；README 未取 | `mcp_server.TOOLS`（23 个工具：self/discover/devices/probe/send_text/send_clipboard/bubbles/send_files/group_*/pair/status/adb_*/agent_*/shell）、`mcp_server.serve`；CLI `flix mcp` | `? 未验证` | **MCP 不是 RelayDesk 独有**：官方组织也有公开 MCP 仓库。双方工具清单未同环境对照 → 覆盖度/可靠性 `unknown`，不宣称我们更全 |
| 21 | CLI / 状态 API / 运维诊断 | C1、C2 均未提及 CLI、状态 API 或脚本化诊断（`× 官方未披露`） | CLI `flix netcheck`、`flix self`；`server.make_desktop_app` 的 `/api/overview`、`/api/events`（SSE）；`bindcheck.check_port`（`_NETSTAT_TIMEOUT`/`_TASKLIST_TIMEOUT`） | `× 官方未披露` | **不能**据此断言"官方没有"：只是公开资料未披露。可断言的是本仓库这一面有源码证据 |
| 22 | 自动更新 | C2 · 2.5.0「新增软件内自升级，将在后续版本生效」 | `autoupdate` 模块（GitHub Release 单文件替换）；CLI `flix update` | `? 未验证` | 两者都有更新通道但机制不同（官方应用内升级 vs 我们 GitHub Release）；2.5.0 的自升级官方标注"后续版本生效"，即当前未生效 |
| 23 | Android / ADB 联调 | C1（Android 7+ 客户端）、C2 未提 ADB（`×`） | `adb`、`adb_wireless`、`adb_snapshot`（`SNAPSHOT_TTL_S` / `SNAPSHOT_DEADLINE_S`）；CLI `flix adb` 子命令；`server.make_desktop_app` 的 `/api/adb/*` | `× 官方未披露` | 官方是给普通用户的 APK；ADB 工具面是本仓库的运维/联调能力，没有官方对照物 |
| 24 | 消息历史与持久化 | C2 · 1.7.0「新增历史记录保存时长，超过设定时长后会自动清除」；1.8.0「新增删除聊天记录时可选直接删除本地文件」 | `Store.bubbles`（带 `trust` 派生）；索引 `bubble_entities_time`、`bubble_entities_group_time`；成本口径见 `tests/test_bubble_query_perf.py` | `✅ 超集` | I9：官方 `/api/bubbles` 恒返回 `[]`（只有内存视图），我方返回真历史（`docs/interop-v2.9.md` §G13）。这是**实现差异**，不是官方缺陷 |
| 25 | 隐私与信任模型 | C1/C2 无隐私政策正文（未抓取）→ `未验证`；C2 出现"MAX 订阅"字样 | `SECURITY.md`；`docs/web-pin-threat-model.md`；`docs/interop-v2.9.md` §6（通道×配对×授权表）；`secure_channel.verify_headers`、`server._carries_signature` | `? 未验证` | 非同口径：官方按产品政策描述，我方按攻防与授权矩阵自证；**不做"更安全"的结论**，也不宣称第三方审计 |

## 2. 结论（只写证据支持的部分）

1. **官方覆盖更广的功能面**（C2 逐字可查）：iOS/HarmonyOS 平台、群组会议（多人视频通话 + 屏幕共享）、副屏扩展、远程文件浏览、虚拟摄像头 beta、文件预发送/断点续传。本仓库在这些项上要么无等价证据（`⊘`），要么只是一对一的自研替代（`?`）。
2. **不能把 MCP/AI 接入说成 RelayDesk 独有**：C3 已证明官方组织有公开 MCP 仓库；双方工具覆盖面 `unknown`。
3. **互通证据只在 2.4.0+127**：文本/文件/剪贴板/配对/群解析的 `✅` 均受此版本约束；对 **2.5.0** 一律 `未验证`。
4. **不宣称"全面超过"**：第 1 条已列出官方更宽的六项；本仓库的加法集中在 CLI/MCP/ADB/历史/运维（第 20–24 行），属于形态差异，不是体验更优的证明。
5. **`× 官方未披露` 与 `⊘ 无等价证据` 不可互换**：前者是"我们查不到官方有没有"，后者是"我们仓库里找不到实现"。混用会制造假缺陷。

## 3. 明确未验证清单（写作用，逐条对账）

| 项 | 为什么未验证 |
|---|---|
| 与 2.5.0 的任何互通 | 未安装 2.5.0 复测（见 [filix-identity.md](filix-identity.md) §3） |
| 官方 MCP 工具清单/成熟度 | C3 只有元数据；README 拉取超时 |
| 官方发现/配对/群组协议细节 | 官方不公开协议文档，我们的报文形状来自逆向 |
| 官方网页版的加密强度 | 未抓取官方帮助/隐私页正文 |
| 目录级传输（`dir_manifest` 正常响应） | 无官方样本，我方为 best-effort |
| 投屏/远控的时延、帧率、画质 | 无双机同条件测量（见 metrics.yaml 的 `null` 条目） |
| 群组会议、虚拟摄像头、远程文件浏览 | 我方无对应实现，无法对照，也不需要"证明官方不好" |
| 文件断点续传/预发送 | 仓库内无源码证据 |

## 4. 证据快照（行号仅此处）

> 行号随并发改动漂移。**核对时以符号名为准**；本表只记录「2026-12-15 17:30 时长什么样」，并附当时文件长度以便判断漂移幅度。

快照时间：**2026-12-15T17:30+08:00**（Asia/Shanghai）

| 符号 | 文件 | 行 | 当时文件长度 |
|---|---|---|---|
| `_PORT_TTL_S` | `src/flixcli/desktop_api.py` | 58 | 1167 |
| `_PORT_DEADLINE_S` | `src/flixcli/desktop_api.py` | 63 | 1167 |
| `make_desktop_app` | `src/flixcli/desktop_api.py` | 335 | 1167 |
| `LocalApi.PROBE_TIMEOUT` | `src/flixcli/gui.py` | 276 | 5632 |
| `LocalApi.PROBE_BUDGET` | `src/flixcli/gui.py` | 277 | 5632 |
| `LocalApi.IDENTITY_TIMEOUT` | `src/flixcli/gui.py` | 286 | 5632 |
| `LocalApi.discover_ceiling` | `src/flixcli/gui.py` | 301 | 5632 |
| `MainWindow.ATTACH_PROBE_TIMEOUT` | `src/flixcli/gui.py` | 1983 | 5632 |
| `MainWindow.ATTACH_PROBE_BUDGET` | `src/flixcli/gui.py` | 1984 | 5632 |
| `_NETSTAT_TIMEOUT` / `_TASKLIST_TIMEOUT` | `src/flixcli/bindcheck.py` | 92 / 93 | 282 |
| `check_port` | `src/flixcli/bindcheck.py` | 206 | 282 |
| `SNAPSHOT_TTL_S` / `SNAPSHOT_DEADLINE_S` | `src/flixcli/adb_snapshot.py` | 51 / 58 | — |
| `TOOLS` / `serve` | `src/flixcli/mcp_server.py` | 26 / 459 | 524 |
| `Store.bubbles` | `src/flixcli/config.py` | 654 | 1172 |
| `bubble_entities_time` / `bubble_entities_group_time` | `src/flixcli/config.py` | 226 / 227 | 1172 |
| `make_app` | `src/flixcli/server.py` | 657 | 1816 |
| `_group_resolve` / `_accept_pair_secret` / `_carries_signature` | `src/flixcli/server.py` | 452 / 499 / 572 | 1816 |
| `ping_v2_post` / `bubble_post` / `intent_post` | `src/flixcli/server.py` | 668 / 685 / 810 | 1816 |
| `ACTION_CLIPBOARD` 分支 | `src/flixcli/server.py` | 818 | 1816 |
| `file_post` / `group_command_post` | `src/flixcli/server.py` | 1433 / 1515 | 1816 |
| `media_session_post` / `media_signal_post` | `src/flixcli/server.py` | 1552 / 1625 | 1816 |
| `dir_manifest_post` | `src/flixcli/server.py` | 1691 | 1816 |
| 路由注册块（`/ping_v2` … `/file`） | `src/flixcli/server.py` | 1782–1799 | 1816 |
| `verify_headers` | `src/flixcli/secure_channel.py` | 245 | 422 |
| `PairGate` | `src/flixcli/pairgate.py` | 18 | 77 |
| `trust_level` | `src/flixcli/presence.py` | 27 | 67 |
| `send_group_text` / `new_group` | `src/flixcli/groupchat.py` | 38 / 117 | 130 |
| `send_text` / `flush` | `src/flixcli/outbox.py` | 20 / 73 | 94 |
| `VALID_CAPABILITIES` / `MEDIA_CAPABILITY_GRANTS` | `src/flixcli/media_session.py` | 42 / 64 | 748 |
| `SessionManager.request` | `src/flixcli/media_session.py` | 521 | 748 |
| `validate_event` / `apply_event` | `src/flixcli/control.py` | 55 / 123 | 147 |
| `grab_below` | `src/flixcli/desktop_capture.py` | 82 | 128 |
| `set_clipboard_text` / `clip_sync_loop` | `src/flixcli/daemon_runtime.py` | 149 / 199 | 821 |
| `PIN_LENGTH` / `AuthThrottle` | `src/flixcli/webapp.py` | 41 / 71 | 766 |
| `.flixdownload` 原子写 | `src/flixcli/webapp.py` | 633 | 766 |
| CLI 注册：`discover`/`send-text`/`update`/`send`/`clipboard`/`ping`/`netcheck`/`self`/`pair`/`group`/`adb`/`mcp`/`serve` | `src/flixcli/cli.py` | 2168 / 2176 / 2208 / 2247 / 2252 / 2275 / 2283 / 2290 / 2314 / 2331 / 2385 / 2427 / 2448 | 2513 |
| `applicationId` | `android/app/build.gradle.kts` | 22 | — |

复核命令（无需新增依赖）：

```bash
python -c "import yaml; yaml.safe_load(open('docs/competitive/metrics.yaml', encoding='utf-8'))"
```
