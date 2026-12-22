# RelayDesk v2.10.0 — 出问题时，能自己看出来

> 这一版把 `docs/audit-v2.9.md` 里挂着、且**本机就能闭环验证**的技术债收掉，主题是一个：
> **别让用户对着「设备时有时无」猜**。
> 证据：`docs/audit/v2.10.0-audit.md`（每条都带可复跑命令，含本轮实测数字）。
> 发布口径与已知阻塞：`docs/release/v2.10.0-readiness.md`。计划：`docs/development-plan-v2.10.0.md`。
>
> **2026-12-22 提交前更新**：用户已授权 git commit + push（分支 `audit/v2.10.0`）；全量复跑
> `1039 passed, 8 skipped, 96 warnings, 93 subtests passed in 370.03s (0:06:10)`（exit 0，隔离 APPDATA/TEMP、offscreen GUI）。远端 CI 尚未观测（推 `audit/v2.10.0` 不触发 workflow）。

## 一句话

端口被谁占了、地址为什么没刷新、多网卡到底选了哪条、文档里的数字还算不算数 —— 现在都能看出来。

## 1. 8891 被占用，界面直接告诉你（R3）

`8891` 是设备通道。被官方 Flix 或另一份 RelayDesk 占住时，我们只能「主动发现 + 发送」，
**入站消息和文件全部不可达**。旧版只往 stderr 打一行日志，用户看到的现象是「设备时有时无」。

现在三处可见：

| 位置 | 你会看到 |
|---|---|
| 桌面端状态栏 | 常驻「设备通道 8891 被另一个 RelayDesk 占用 · 仅发送模式」，端口恢复后自动消失 |
| `flix self` | `devicePort` 字段 + 告警，区分「官方 Flix 占用」与「另一个 RelayDesk 占用」 |
| `GET /api/overview` | `ports.device`：`state` / `owner_pid` / `owner_name` / `degraded` |

> 探针只查 **TCP** 8891，这是刻意的：TCP 绑定独占，被占就是真损坏；UDP 8891 是多播发现端口，
> 代码刻意用 `SO_REUSEADDR` 与对端**共存**，被占并不构成降级 —— 拿它当信号只会误报。
>
> 判据不止「能不能 bind」：Windows 上别人只在 `127.0.0.1:8891` 或 `[::1]:8891` 上监听时，
> 通配 bind **照样成功**（会假报「一切正常」）。所以现在以 `netstat` 的 `LISTENING` 行为权威；
> 采不到 netstat 时宁可报「不知道」（`check_failed`），也不宣称 `ok`。我们和外人同时听同一端口
> 算外人占——受损的是我们的入站。
>
> **状态栏徽标是三态，别把「不知道」画成「被占」**：①降级（`in_use_foreign` / `check_failed`）
> 一直可见并给出占用者；②**诊断未知**（`probe_error` / 刷新还在失败）只写「状态未知」，
> **不置降级、不提占用者** —— daemon 那边已经把这种情况叫「假绿」；③恢复正常后提示**必须消失**。
> 诊断坏了和端口被占是两件事，不要混成一句。

overview 是 GUI 心跳（**2.5 秒**一拉），所以做了 **10 秒缓存 + 6 秒硬 deadline**（deadline 必须大于
心跳周期，否则本机终端防护下 `netstat` 慢几秒就会永远 `stale`）；TTL 内直接命中缓存、不重复探测，
**本轮不引用任何单次毫秒采样**（既不是 p50、也没做 A/B），所以 2.5 秒一次的心跳不会把界面拖成
幻灯片（**不含**下面「已知边界」里那条**点击启动服务**的同步 attach 路径）。探测超时复用
上次结论并标 `stale`，**不会**把「坏了」洗成「正常」；
同一端口 single-flight，超时只决定「这次回答用不用旧值」，探测跑完照样回填缓存。
缓存还按端口分槽：隔离实例（28991/18991）的徽标指向**自己**那个口，不再误报 8891。

## 2. 地址自愈现在真的限频了（R1）

基础通道上「验签通过 + 来源地址漂移」会把新地址写回设备表。这一步以前**没有任何限制**，
而 README 早就写着「每小时最多 3 次」——文档承诺了代码没做的事。

现在：同一指纹**每条通道各自**每小时最多 3 次、两次至少隔 60 秒；写库连续失败按
60→120→240→480 秒退避、**900 秒封顶**，成功一次即清零退避。

两条通道是 `signed`（验签通过）与 `paired`（仅配对 + 私有来源的兼容路径），**额度互相独立**。
分开的理由是攻击面不对称：指纹在 announce / `ping_v2` 上就是公开的，同网段任何主机都能刷
`paired` 这条；若两条路共用额度，攻击者把它刷光，真持密钥的对端换地址时也修不回来——
限频器反而成了针对「修复能力」的拒绝服务工具。

三个关键判断：

- **被限频时消息照常投递**，只是这一次不刷新地址缓存，绝不因此变成 403。
- **被拦下的尝试不消耗小时配额** —— 否则刷几次就能让合法设备一小时都等不到写回，
  限频器自己成了拒绝服务工具。
- **限频只拦写库，不参与验签结论**：坏签名 / 过期 / 重放仍一律 403；**无有效签名**的特权请求
  在地址漂移时仍拒绝（**带有效签名的验签通过即放行**，不受这条 403 影响，见下）。

### 代价（必须说清，别指望它没有）

**先纠正一个容易写错的直觉：403 不看「第几次」，看「记录地址有没有被刷新」。**
无有效签名（仅配对）的特权请求在「来源地址 ≠ 记录地址」时**立刻** 403
`address-drift-needs-repair`；只有在**基础通道**上成功写回新地址之后才会消失。而那次写回要过额度
（滚动小时 3 次、两次 ≥60 秒，失败按 60→…→900 秒退避），**配额用尽或退避中就会被拦**，
记录停在旧值 → **403 被拖长**，直到窗口滚动或有人把地址改对。**带有效签名的请求不受这个 403
影响**（验签通过即身份成立、直接放行）；基础能力（气泡 / 文件 / 剪贴板 / 群同步 / 接收确认）
也始终 200。

这是已批准的限频策略的**已知代价**，不是新缺陷。

**窗口内换址失败是预期行为，不是配置错误。** 不要为此调大配额、重装配对或绕过限频（`signed`
3 次/小时是已批准策略）。要立刻恢复敏感能力只有三条路：等窗口滚动（≤1 小时）、确认对端地址后
人工重试、或改用带密钥配对 —— `signed` 通道有独立额度，验签通过即身份成立，不依赖记录地址。

`GET /api/overview` 的 `heal` 段用来区分「被限频拦住」和「真的没发生漂移」，不用翻日志。

## 3. 多网卡选错（R4，与 issue #4 现象高度一致的候选根因，**未实证**）

三处真错：

1. 默认路由网卡池是**无序 `set`**，且「OS 实际选中的源地址」排在它后面 → 两条默认路由并存时，
   硬编码序（`192.168` > `10` > `172`）会盖掉 OS 自己的选择；
2. 多条默认路由之间**没有按 route metric 排序** —— 带底座笔记本同时插网线与 Wi-Fi 时选错那条，
   组播就发到对端不在的链路上，这正是 issue #4 的现象；
3. **非 Windows 上候选列表恒为空**（只读 Windows 网卡表），于是 macOS/Linux 的「粘滞」和
   「默认路由优先」全是死代码，每次调用退化成裸的 routed IP。

现在优先级是：**粘滞 → OS 实际源地址 → 默认路由按 metric → 其余可用网卡**。选卡抽成纯函数，
可离线验证（32 个用例）。**这里不给「本机已选中正确网卡」的实例句**：历史记录里
`192.168.238.51`（以太网）恰恰是**错出口**（对端在 `192.168.237.0/23` 的 WLAN 上），
要验收得靠对端在线，不能拿一次本机选卡结果当证据。

## 4. 文档里的数字现在有 CI 看着（R2）

新增 `tools/check_docs.py`（**本地已绿**；CI step 已写好。2026-12-22 用户已授权 commit+push，
脚本与这批文档随本轮提交纳入版本库；推送 `audit/v2.10.0` 不触发 workflow，**远端 CI 尚未观测**，
所以只写「随本轮提交 + 本地通过」，不写「远端已生效」）：README / SECURITY / 本目录的 `RELEASE-*.md` 里凡是绑定了
代码常量的数字（当前 **24 条、9 份文档**），都会和 `src/` 里的真实默认值比对，不一致就红并指出行号。

它不是假绿 —— 这一轮它**真的抓到过**一处：README 自愈段把「两次写回至少隔 60 秒」的正文丢了
（只剩下一行的退避序列），被精确报成：
```
README.md:L69 注释写 60，但同一行正文里没有独立的 60（正文改了、注释没跟着改）
```
（上面引的是**当时那次**的输出：行号会随文档变动，别把它当固定锚点。）

退出码三分：`0` 一致 / `1` 有漂移 / `2` 检查器自己坏了。

## 5. 另外两处变快的地方（不显眼，但用户会感觉到）

**气泡历史轮询**（`Store.bubbles`，GUI / Desktop API / agent 共用）原来两处成本随**历史条数**增长，
而不是随 `LIMIT`：`ORDER BY time DESC LIMIT n` 没有可用索引（成本随历史条数线性增长，而 GUI
每 2.5 秒就要一次；**本轮不引用未归档的单次毫秒采样**），
且每条气泡各查两次设备表判断来源可信级（`LIMIT=200` 就是 400 次 SQL 往返）。

现在：新增两条**纯增量**索引（`bubble_entities_time`、`bubble_entities_group_time`），
可信级改为「按不同来源批量算一次」。10 万条合成库的 10 个用例断言的是**查询计划与语句数**，
不是绝对耗时（机器快慢不同，计划才是稳定信号）。

**GUI 启动的空白窗口**原来逐端口串行探测、每次 30 秒超时：端口被「只 accept 不回复」的进程占着时，
一次启动要等 6×30 秒。现在**明确分阶段**：闸门阶段逐口 **1.5 秒**、整段封顶 **2.5 秒**（`/api/self`
只回答「有没有人答话」）；身份核对**另算 7 秒**（`/api/overview` 要过 `version` + `build`，必须大于
端口探测的 6 秒，否则活着的守护进程会被判成离线 —— 升级后窗口一直空着就是这么来的）。所以
`LocalApi.discover()` 的墙钟上界是 `discover_ceiling()` = **9.5 秒**，**不再写成「2.5 秒整轮」**。

**`/api/overview` 不再每轮起 `adb devices`**。设备快照改为 5 秒 TTL 缓存：过期时先返回旧快照
（带 `stale` 标记、`age` 秒数）并后台刷新一次，刷新失败保留旧数据并带 `error`，**绝不假报「无设备」**；
没有旧快照时最多等 3 秒，超时如实返回 `devices: null` + 错误原因。端口探测与 ADB 快照在 overview 里
并发，最坏耗时 ≈ max(6s, 3s)，不再相加。`/api/adb/devices` 仍走实时查询（明确用户请求语义）。

## 6. 已知边界（诚实清单）

| 项 | 状态 |
|---|---|
| 本轮全量测试 | **`1039 passed, 8 skipped, 96 warnings, 93 subtests passed in 370.03s (0:06:10)`**（2026-12-22 复跑；隔离 APPDATA/TEMP，`QT_QPA_PLATFORM=offscreen`，exit 0）。证据为 Lead 本机记录；`.audit/`、`reports/` 下的原始证据均被 gitignore、不随仓库分发，仅本机可查。skip 性质见审计 §6.2；`1011` / `1002` 是更早的中间快照，不作验收值 |
| GUI 启动预算叠加 | **已通过最终验收**（task-15 冻结；fresh GUI 终审 62 passed / 30.69 s）：分阶段为闸门 2.5 + 身份 7 = `discover_ceiling()` **9.5 秒**；仍不写「预算已收口」 |
| retry 主线程 30 s | **已通过最终验收**：retry 改 async 去重 + `_closing` 闸门；仍不写「启动 / 重连不卡」 |
| 启动本机服务（attach 路径） | **已知限制（本轮未异步化）**：点「启动本机服务」仍在 GUI 线程同步 `discover`，最坏 ≈ **7.8 秒**（0.8 + 7），期间窗口无响应 —— **不写「所有 GUI 操作不卡」** |
| 失败后 stale cleanup | **已知限制**：仍有**有界**等待，不并入「零阻塞」宣传 |
| ~~端口占用加固（bindcheck）~~ | **已修**：Windows 以 `netstat` 的 `LISTENING` 为权威，bind 成功不再单独宣称 `ok`（25 用例，先红后绿）。代价：空闲端口也会先跑一次 netstat，由 10 秒缓存 + 单口 single-flight + 6 秒 deadline 兜住 |
| 官方 Flix 互通回归 | **N/A（本轮不覆盖）**：本机 8891 被用户自己的 RelayDesk 实例（PID 15516）占用，官方客户端起不来；脚本按设计 exit 3。改动对协议是加法，但重跑过之前不宣称「零回归」；要跑需用户授权窗口 |
| 官方客户端版本口径 | 官网 2.5.0 于 2026-12-04 发布；本机互通实测基线是 **2.4.0+127**（12-10 取证）。新版**未复测**，不宣称「全面优于」或「MCP 独有」 |
| 真实双机持续视频帧 / 音频 | 未验收（本机缺 `aiortc`） |
| GUI 退出期 abort（**测试侧**） | **已通过最终验收**：theme/adaptive/copy/navigation 已按 `join_workers` + `settle` 修（task-24..27），scroll/update 亦已通过最终验收；CI 已按 `tests/test_gui_*.py` 目录 glob 全量收集（无排除项） |
| GUI 关窗线程销毁（**产品侧**） | **已通过最终验收**：task-15 的 `closeEvent`（`_closing` 闸门 + CLOSE_WAIT 200 ms + linger worker 引用到 `finished`）。**测试修完 ≠ 产品修完**，两条分开写 |
| ADB 快照关闭路径 | **已通过最终验收**：`_closed` 终止态、fastpath 错误走 `stale`、`probe_error` 记账、refresh pending。**`probe_error` 只在 API 侧，GUI 尚未消费**（别写成「界面已透出」） |
| 真实 CI（Windows GUI job） | **未验证（pending）**：2026-12-22 用户已授权 commit+push（分支 `audit/v2.10.0`）；推送该分支不触发 workflow（只监听 push main / pull_request / workflow_dispatch），远端结果尚未观测；本地同命令已绿（13 个 GUI 测试文件） |
| 官方建群 / 自动配对官方客户端 | 仍不支持（需 MAX 订阅 / 需真机确认），见 `docs/interop-v2.9.md` §4 |

## 7. 怎么验

```powershell
cd relaydesk\flix-cli
$env:PYTHONPATH="src"; $env:QT_QPA_PLATFORM="offscreen"

# 全量：必须先把 APPDATA/TEMP 指到工作区内可写目录
# （否则 test_autoupdate 的 UpdateLock 会去写你真实的 AppData 而被拒，假红 6 条）
$base = Join-Path 'C:\Users\Administrator\Documents\deepseek-harness\default-workspace' ('.tmp\full-' + [guid]::NewGuid().ToString('N').Substring(0,8))
New-Item -ItemType Directory -Path $base -Force | Out-Null
$env:APPDATA=$base; $env:LOCALAPPDATA=$base; $env:TEMP=$base; $env:TMP=$base
python -m pytest tests -q --ignore=tests/e2e.py --durations=25 -p no:cacheprovider   # 1039 passed, 8 skipped, 96 warnings, 93 subtests（370.03 s；2026-12-22 复跑）

# 本轮逐项可跑（全绿）
python -m pytest tests/test_iface_select.py -q                 # R4：32 passed
python -m pytest tests/test_network_selection.py -q            # R4 边缘：22 passed
python -m pytest tests/test_heal_limiter.py -q                 # R1：14 passed
python -m pytest tests/test_desktop_api_port_state.py -q       # R3 逐端口/single-flight：8 passed
python -m pytest tests/test_desktop_overview_v210.py -q        # R3 字段：12 passed
python -m pytest tests/test_gui_port_badge.py -q               # R3 徽标：14 passed
python -m pytest tests/test_bubble_query_perf.py -q            # 气泡索引：10 passed
python -m pytest tests/test_gui_api_discover.py tests/test_gui_startup_budget.py -q   # 预算：计数已并入全量
python tools/check_docs.py                                     # R2：24 条 / 9 份文档 / exit 0
python -m pytest tests/test_version.py -q                      # 环境：3 passed
python tools/verify_editable.py                                # 环境：PASS（单一 dist 2.10.0）
python tests/integration/multihome_probe.py                    # 选卡实测；77=环境不具备，非失败
```

## 8. 升级注意

1. 旧配对、旧密钥、旧数据目录照旧。**唯一的数据层变化是两条索引**
   （`bubble_entities_time`、`bubble_entities_group_time`）：只增不删、不动历史行、无数据迁移；
   老库首次启动会原地补建一次，历史越多耗时越久（一次性）。
2. 地址自愈真的限频了：同一指纹、每条通道每小时最多 3 次写回，两次至少隔 60 秒。
   被限频不影响消息投递，只是路由缓存可能暂时指向旧地址。
3. **如果你依赖「设备换 IP 后立刻用远程能力」**：关键是**记录地址有没有被刷新**，不是「第几次」。
   无有效签名的特权请求在「来源≠记录」时立刻 403，只有基础通道成功写回新地址后才消失；写回受
   额度约束，配额用尽或退避中会被拦，403 因此**被拖长**。**带有效签名的不受这个 403 影响**；
   消息 / 文件 / 剪贴板 / 群同步始终正常。这不是 bug，是限频的代价。
4. 状态栏出现「仅发送模式」说明端口冲突，腾出 8891 后重启 `serve` 才能恢复双向互通；
   徽标现在指向**本实例**的端口，隔离实例不再把它误报成 8891。
5. 如果脚本里写死了「地址自愈无限制」的假设，现在需要按上面的限频语义调整预期。
