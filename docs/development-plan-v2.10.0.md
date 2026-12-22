# flix-cli v2.10.0 详细改进开发计划

- 日期：2026-12-15（Asia/Shanghai）；2026-12-22 提交前更新。
- 仓库：`C:\Users\Administrator\Documents\deepseek-harness\default-workspace\relaydesk\flix-cli`。
- 实际 Python 包目录：`src/flixcli/`；分发名：`flixcli`；项目版本：`2.10.0`。
- 本文是开发执行合同，不是验收通过报告。已有修复、待修问题、环境故障与最终门禁分别记录。
- 2026-12-22 提交前更新：用户已授权 git commit + push（分支 `audit/v2.10.0`）；全量复跑 `1039 passed, 8 skipped, 96 warnings, 93 subtests passed in 370.03s (0:06:10)`（exit 0，隔离 APPDATA/TEMP、offscreen GUI）；远端 CI 尚未观测。

## 1. 目标与工作边界

完成现有审计问题的最小修复、GUI/后台服务集成、确定性回归测试、可重跑性能基线、版本一致性检查、证据化能力对照和发布准备材料。所有结论必须能定位到代码、测试或一手外部来源。

原计划不含 git 提交/推送；2026-12-22 用户明确授权 git commit + push（分支 `audit/v2.10.0`，提交/推送已获授权）。仍不执行 tag、Release、部署、issue 评论或生产验证。不得停止、重启、替换用户正在运行的 RelayDesk；最近已确认 PID 15516 仍监听 0.0.0.0:8891。测试使用隔离 APPDATA/TEMP、合成数据库与临时回环端口，禁止复用用户数据库。未知未跟踪目录不清理、不覆盖。

保留用户已决定的 LAN 自动配对策略；配对只默认授予 message，exec/screen/control 仍要求本机显式授权。不得用修复之名放宽验签、重放防护或授权检查。官方 Flix 2.5.0 实机互通仍是单独待决定事项。

## 2. 事实基线与状态分层

### 2.1 已实现、已通过最终验收

| 编号 | 实现 | 现有证据 | 收口结果（2026-12-22） |
|---|---|---|---|
| B1 | bindcheck 当前进程识别为 self；Desktop API 使用实例 channel_port；按端口缓存、single-flight、6 秒最大等待 | 本轮实测 `test_bindcheck.py` 25 passed、`test_desktop_api_port_state.py` 8 passed（audit §3.3/§3.4） | 具体地址假绿已修；发布文档已定稿 |
| B2 | signed/paired 各自独立的每指纹滚动小时额度；最早恢复时间考虑小时窗口；统一 trust 日志 | 本轮实测 `test_heal_limiter.py` 14 passed（含集成层与「坏签名仍 403」铁律） | 限频后特权请求限制说明已写入 README / SECURITY / 发布文档（见 §6） |
| B3 | 默认路由排序、重复 ifIndex 保留最佳排名、严格 RFC1918 判断 | 本轮实测 `test_iface_select.py` 32 + `test_network_selection.py` 22 passed | 不宣称已证明 issue #4 根因；对端在线验收另计 |
| B4 | 气泡时间索引、分组时间复合索引、批量 trust 派生、旧库补索引 | 本轮实测 `test_bubble_query_perf.py` 10 passed（断言查询计划与语句数，不断言绝对耗时） | 升级说明与微基准证据规范已写入发布文档 |
| B5 | GUI 候选端口并发探测、上一成功端口缓存、版本/build 核验 | 本轮实测 `test_gui_api_discover.py` 18 + `test_gui_startup_budget.py` 12 passed；**`gui.py` 已由 task-15 冻结**（17:42，worker 报 76 passed），已通过 Lead 最终验收 | 总预算、显式端口优先级、慢 overview 冲突和启动循环均已落地并通过最终验收 |

以上是本轮实测（命令与时间见 audit §6），定向计数不替代最终完整测试（最终全量见下）。此前转述的 worker 自报数字
（36 / 80 / 65 / 113 passed 等）**没有归档的命令输出**，本表已一律换成本轮可复跑的值；
**worker 自报不作证据**，也不得写进发布材料。

Lead 在隔离 APPDATA/TEMP 下复跑过核心组合：219 passed + 6 subtests + 1 failed（17.57 秒），
唯一失败是安装元数据 2.8.1 与项目 2.10.0 不一致。该**环境项**已经收口：`pytest tests/test_version.py -q` → 3 passed（我 17:03 复跑），
且 `.venv` 里现在**只剩 1 份** `flixcli-2.10.0` dist-info（task-32 清掉了重复的 2.8.1，
`tools/verify_editable.py` → PASS / exit 0）。
**本轮全量已绿（2026-12-22 复跑）**：隔离 APPDATA/TEMP、`QT_QPA_PLATFORM=offscreen` 下
`1039 passed, 8 skipped, 96 warnings, 93 subtests passed in 370.03s (0:06:10)`，exit 0
（命令见 audit §0）。GUI 的「多段启动预算叠加」与「retry 主线程 30 秒」已通过最终验收。
**边界照写**：8 skip + 96 warnings 未清零；远端 CI 尚未观测（2026-12-22 已授权 commit+push，
推 `audit/v2.10.0` 不触发 workflow）、官方互通 N/A。原始日志为 Lead 本机证据（`.audit/`、`reports/`
gitignored，不随仓库分发）。
不用历史数字、也不用子集冒充全量。

### 2.2 已确认、纳入开发

| ID | 优先级 | 问题与影响 | 责任切片 |
|---|---|---|---|
| I01 | P1 | discover 缓存探测未扣总预算；缓存可能压过用户指定端口 | GUI 集成 |
| I02 | P1 | discover 单口 1.5 秒，而首次 overview 端口诊断可等 6 秒，活 daemon 可能被误判离线 | GUI 与 API 集成 |
| I03 | P1 | 启动前 30 次同步发现、旧服务逐口 30 秒 HTTP 等待可使 GUI 无响应 | GUI 集成 |
| I04 | P1 | overview 每轮设备列表查询缺乏缓存，ADB 调用需确认线程/事件循环位置 | ADB 快照 |
| I05 | P1 | 多个 GUI 测试 import 时覆盖全局方法且不还原，联合收集出现 9 个失败 | 测试隔离 |
| I06 | P2 | Windows 具体地址 listener 可能被 wildcard bind 快速检查漏掉，诊断假绿 | 端口诊断 |
| I07 | P2 | 端口缓存回填与删除 in-flight 的次序存在竞争窗口；过期缓存让整份 overview 等待 | API 缓存集成 |
| I08 | 环境项（非产品缺陷；只影响「全绿」声明） | editable 元数据与 pyproject 版本不一致 | 环境/基准 |
| I09 | P2 | Windows GUI CI 覆盖、测试退出线程清理和超时护栏不足 | CI/GUI 测试 |
| I10 | P2 | README 限频正文与注释不同步、探测 deadline/轮询频率/迁移说明过时 | 文档 |
| I11 | P2 | 官方当前版本与历史互通结果混写，指标缺少样本与统计口径 | 竞争证据 |

P1 在此表示应优先关闭的可靠性或发布问题，不等于已证明可利用的安全漏洞。竞态推断需用确定性同步测试验证，不把推断写成已复现事实。

## 3. GUI 发现、启动和重连设计

### 3.1 入口与端口优先级

修改位置以实际 `src/flixcli/gui.py` 的 `LocalApi.discover`、`_candidate_ports`、`_verified`、`_sweep` 和 `MainWindow.start_local_daemon` 为准。

保留调用方兼容签名：

```python
LocalApi.discover(first_port=8898, *, timeout=None, budget=None, identity=None)
```

优先级：有效 `FLIX_API_PORT` → 调用端口 → 内置候选，去重但保持先后次序。成功端口缓存是优化提示，不能改变显式用户选择。若希望区分默认参数与用户显式传入，先审查所有调用点，再选兼容表示，不凭空引入破坏式语义。

**预算必须分阶段，别写成「一整轮一个 deadline」。** 用户已定的模型是：

- **闸门阶段**：每口 `PROBE_TIMEOUT` 1.5 s，整段封顶 `PROBE_BUDGET` 2.5 s；这一段只回答
  「`/api/self` 有没有人答话」。缓存检查、全量候选探测、等待前序高优先级结果都用
  `remaining = max(0, deadline - monotonic())`，任何阶段不得重新获得同一段预算。
- **身份核对**：另起一段 `IDENTITY_TIMEOUT` 7 s（`/api/overview` 的 `version` + `build`）。
  它**不是**闸门预算的一部分，但必须大于端口探测的 6 s 硬 deadline。

因此 `LocalApi.discover()` 的墙钟上界是 `discover_ceiling() = PROBE_BUDGET + IDENTITY_TIMEOUT`
= **9.5 s**。**禁止**在文档里写成「2.5 秒整轮墙钟上限」——2.5 s 只是闸门段。不引入新 endpoint。

### 3.2 轻量身份识别与 overview 解耦

**已落地方案（不是待选选项）**：`/api/self` 只做**闸门** —— 快速回答「这个端口上到底有没有
东西应答」，单口预算 `LocalApi.PROBE_TIMEOUT = 1.5` 秒；身份仍必须用 `/api/overview` 核对
`version` + `build` 两个字段，核对窗口是独立的 `LocalApi.IDENTITY_TIMEOUT = 7.0` 秒。

7 秒这个值不是随手取整：它必须**大于**端口探测的 6 秒硬 deadline（`_PORT_DEADLINE_S`），
否则「端口活着但本机 netstat 慢」的机器会被判成离线 —— 升级后窗口一直空着就是这么来的。

不新增端点、不放宽既有守卫：Host/Origin/Content-Type 检查照旧；**HTTP 200 本身不足以**
接受一个服务，官方 Flix 或旧 build 的响应必须被拒（用例见 §3.4）。

### 3.3 并发与生命周期

网络探测的 socket 必须有超时。返回候选应符合优先级，不能把最快返回当作最高优先级。预算到达后不创建新线程；遗留探测须在自身有限 socket 超时后退出，不无限堆积。

启动前的“等待已启动服务”使用一个整体 deadline，禁止 30 次完整 discover 叠加。每次剩余等待只用剩余预算。需要持续等待时用既有 Qt timer/worker 机制推进，避免主线程 sleep 循环。旧 daemon 清理的候选 HTTP 也需显式小超时，但不改变有权停止哪些进程的规则。

测试只 mock Popen/os.kill 等生命周期动作，不执行真实启停。任何基于端口返回 PID 的停止逻辑都要单独审查产品身份与自进程保护，不能扩大范围。

**本轮明确「不做」的两条（写成已知限制，不要偷偷算成已完成）**：

1. 用户点「启动本机服务」时的 attach 仍在 **GUI 线程同步**跑 `discover`，最坏
   ≈ `ATTACH_PROBE_BUDGET` 0.8 + `IDENTITY_TIMEOUT` 7 = **7.8 s**，这段时间窗口无响应；
2. 失败后的 **stale cleanup 仍有有界等待**（有界 ≠ 零）。

因此文档只能写「启动/重连主路径已不阻塞」，**不能**写「GUI 所有路径都不卡」。

### 3.4 红绿用例

- 缓存端口静默，后续健康端口可发现，总耗时仍受同一个 budget 控制。
- 缓存与用户指定端口同时健康，选择用户指定端口。
- 官方/旧 build/foreign response 均拒绝。
- overview 的诊断耗时超过 1.5 秒时，真实同 build daemon 仍可被正确识别。
- 一组静默候选不会造成 N 倍等待；多次发现后探测线程退出。
- start/retry 不真实启动或杀进程，有限预算下能回到可交互状态。
- **徽标三态各一例**（缺一不可）：①`degraded=True`（`in_use_foreign` / `check_failed`）一直可见；
  ②**诊断未知**（带 `probe_error` 或 `diagnostic="refresh-pending"`）只显示「状态未知」，
  **不置 `degraded`、不提占用者**；③有正常结论且无诊断时，提示必须**被清掉**（只加不清会让用户
  分不清现在到底坏没坏）。
- **诊断失败 ≠ 端口被占**：`check_failed` / 刷新失败只能表达「不知道」，**不得**渲染成「被占用」
  或指向某个占用者。

验收：

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_gui_api_discover.py tests/test_gui_startup_budget.py tests/test_gui_navigation.py tests/test_gui_port_badge.py -q
```

## 4. ADB 只读设备快照与 overview 设计

### 4.1 结构与所有权

仅缓存设备枚举，不缓存 push/pull/shell/install 等操作。建议将实现放在小型 `src/flixcli/adb_snapshot.py`，由每个 Desktop API app 持有一个缓存实例，避免全局缓存污染不同 app、测试或事件循环。最终字段应服从现有返回协议。

建议内部状态：`last_success`、`fetched_at_monotonic`、`inflight_future`、`last_error`。用受锁保护的不可变快照或一次性替换字典，不能先更新时间再单独改 payload。

**已落地值（不是建议）**：`adb_snapshot.SNAPSHOT_TTL_S = 5.0`（约两个 GUI 轮询周期）、
`adb_snapshot.SNAPSHOT_DEADLINE_S = 3.0`（只限「无缓存首拉」的等待，不 cancel 共享刷新）。
两个值都已对照适配器自带的 subprocess timeout（10 s）核过：deadline 只结束这一次等待，
底层 loader 与子进程继续跑完并回填，因此不会出现「每轮超时再起一个新进程」的堆积。
`deadline` 取 3 s 而不是 2 s，是因为首拉要等一次真实的 `adb devices` 往返；取值仍受上表
状态机约束，改它必须同时改本文与发布文档。

### 4.2 状态机

| 状态 | 请求处理 | 后台行为 |
|---|---|---|
| fresh | 立即返回当前成功快照 | 不查询 ADB |
| stale 且无任务 | 立即返回旧快照，附 stale 信息 | 启动唯一一次刷新 |
| stale 且有任务 | 立即返回同一旧快照 | 复用现有任务 |
| cold 且无任务 | 发起任务并最多等待首次预算 | 完成后原子回填 |
| cold 且超时 | 返回明确 pending/error；不能伪装“无设备”成功 | 任务继续，后续请求复用 |
| 刷新失败 | 保留旧成功数据，记录错误 | 按 TTL/重试冷却避免错误风暴 |

阻塞 ADB 调用移出 aiohttp 事件循环。请求 timeout/cancel 只停止该请求等待，不取消共享刷新；底层子进程仍须自身 timeout。不能在每轮 HTTP 超时后再创建一个新的底层任务。

设备行的 serial/state/model 等原字段保留；顺序规则沿用现有行为。错误与 stale 元数据应向后兼容。没有现成的用户强制刷新语义时，暂不新增绕过缓存的任意 query 参数。

### 4.3 确定性测试

注入 fake clock 与 fake loader；用 threading/asyncio Event 控制刷新完成。覆盖 TTL 边界、20 个并发请求只触发一次 loader、首次失败不假成功、旧快照保留、超时后继续复用任务、完成回填、不同 app 隔离、事件循环仍可处理轻量请求。

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_adb_snapshot.py tests/test_desktop_overview_v210.py -q
```

## 5. 端口诊断与缓存并发设计

### 5.1 监听判定

`bind(0.0.0.0)` 成功不能普遍证明没有具体地址 listener。Windows 上用 `netstat` 的 TCP LISTENING 记录作为占用证据，正确处理 `127.0.0.1:port`、`0.0.0.0:port`、IPv6 和不同空白格式。命令失败/解析无法可靠判断时返回 check_failed，而不是假绿。

保留当前 PID 恒属于 self 的规则；显式 self_pids 是补充集合，不能排除当前进程。进程名获取失败仍应保留已确定的监听占用信息。

优先复用已有有界 procutil 调用，不重复增加无超时子进程；没有必要时不为每个缓存请求运行 netstat/tasklist。

### 5.2 端口状态缓存

缓存 key 必须包含实际 channel_port。fresh 快照直接返回；有 stale 快照时立即返回，并 single-flight 后台刷新。首次无快照允许最多等待既定 6 秒，超时返回明确未知/stale 状态。

完成回调在同一临界区内校验当前 in-flight token、写完整快照、移除任务。较早完成的任务不得覆盖较新快照。不在锁内 await，不把 asyncio Future 跨 loop 复用；测试多个 loop 和并发调用。

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_bindcheck.py tests/test_desktop_api_port_state.py tests/test_desktop_overview_v210.py -q
```

真实回环测试只 bind 自己创建的临时端口，退出时只关闭自己的 socket。Windows/POSIX 结果分开记录，不能用单平台结果外推全部系统。

## 6. 地址自愈与安全边界

保持既定策略：`signed` 和 `paired` 独立，每个指纹每条通道滚动 3600 秒最多 3 次获准写回，最小间隔 60 秒；失败退避 60→120→240→480→900 秒，成功清退避、不清窗口计数。

下一次可写时间取冷却/退避截止与窗口中最早额度释放时刻的最大值。被抑制尝试不消耗新额度。日志包含 channel/reason 和受限长度指纹；overview 统计字段保持兼容。

- 有效签名通过后仍按能力授权处理；限频只抑制地址写回，不把验签成功改成失败。
- bad/expired/replay/mismatched 签名不能降级到无签名路径。
- unsigned 敏感请求来源漂移仍拒绝；配对不隐式获得 exec/screen/control。
- paired 额度被用完不能消耗 signed 额度。
- 文档必须说明：被限频后地址可能仍旧，unsigned 特权请求会继续来源不匹配而 403，不能笼统宣传“所有操作不受影响”。保持当前配额策略，不擅自移除 signed 上限。
- **403 的触发条件必须写准**：它取决于「记录地址是否已等于来源地址」，**不取决于「第几次换址」**。
  无有效签名 + 特权路由 + 漂移 → 立刻 403；带有效签名（`secure_channel.OK`）验签通过即放行，
  特权路由也一样。配额/退避只抑制**那次写回**，所以配额用尽会把 403 的持续时间**拖长**；
  消息等基础能力不受配额影响。

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_heal_limiter.py tests/test_identity_v280.py tests/test_secure_channel.py tests/test_transfer_security.py tests/test_capability_grants.py -q
```

安全审查仅使用 mock/合成对象与隔离回环测试，不形成对第三方系统的攻击步骤。

## 7. SQLite 与网卡选择收口

两条索引写成完整 DDL（不要把索引名和列名混读——这是本轮最容易写错的一处）：

```sql
CREATE INDEX IF NOT EXISTS bubble_entities_time ON bubble_entities(time);
CREATE INDEX IF NOT EXISTS bubble_entities_group_time ON bubble_entities(group_id, time);
```

索引名分别是 `bubble_entities_time` 与 `bubble_entities_group_time`，表都是 `bubble_entities`。
旧库重开应保留所有历史、路径与分组关系；新增索引是兼容数据库结构更新，不能写“无任何 schema 变化”。首次建索引失败应有明确诊断并退化为慢查询，不把启动整个应用变成失败。

`trust_levels` 批量计算必须与逐条 presence.trust_level 等价；涉及查询失败时保守显示但不授予任何能力。验证查询计划无全表排序、SQL 次数不随 100 条气泡线性增长。

网卡纯函数覆盖重复 ifIndex、route metric、粘滞接口、OS 路由源、严格 RFC1918 边界、非法地址与非 Windows 候选；测试不枚举真实网卡。选卡修复不能被表述为已经证实 issue #4 的唯一根因。

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_bubble_query_perf.py tests/test_presence.py tests/test_network_selection.py tests/test_iface_select.py tests/test_target_resolution.py tests/test_netcheck_firewall.py -q
```

## 8. 测试隔离、线程清理与 CI

### 8.1 收集期全局污染

禁止在测试模块 import 阶段永久执行 `gui.LocalApi.discover = ...` 或替换 MainWindow 生命周期方法。将 mock.patch 移至 setUp/tearDown、setUpModule/tearDownModule 或有明确作用域的 fixture，保存并恢复真实 descriptor。

不能用收集后 autouse fixture 才拍快照：此时真实方法可能已被别的模块覆盖。不能用 reload(gui) 掩盖污染。通过混合收集和不同文件次序验证真正隔离，不能只拆开命令绕过失败。

### 8.2 QThread 生命周期

测试退出前等待自己创建的 worker 完成，准确断开回调/清理窗口；不在真实后台工作仍未结束时销毁 QThread。测试修复先定位线程来源，不能为了通过而全局屏蔽异常或永久禁用远程功能。

**边界（别把「测试修完」说成「产品修完」）**：测试侧的 `join_workers` / `settle` 只保证
「测试自己起的线程」被等干净，**不改变产品行为**；真实窗口关闭时线程仍在跑是**产品侧**问题，
由 task-15 在 `gui.py` 的 `closeEvent` 里修（`_closing` 闸门 + CLOSE_WAIT 等待 + 把 linger 中的
worker 引用到 `finished`）。两件事分开写：测试侧 task-24..28，产品侧 task-15。

### 8.3 时序断言

逻辑退避与 TTL 用 fake clock，竞争用 Event/Barrier，避免 sleep 猜测。真实端口预算保留少量集成测试，给出宽度有理据的护栏与整体测试 timeout。标记 timing 只用于分类，最终报告仍列其结果，不能默认排除后宣称完整全绿。

### 8.4 CI

Windows 安装实际项目及 `[gui]` extra，设置 `QT_QPA_PLATFORM=offscreen`，添加 job 级 timeout。测试矩阵与 release 构建职责分开：exe --version 只能证明可运行，不能代替 GUI 测试。新增 pytest marker 要在 pyproject 注册；没有 pytest-timeout 依赖时不能凭空加不存在的参数。

## 9. 本地元数据、依赖与可复跑基准

先确认 `.venv` 为本仓库解释器与本地 setuptools 可用，再离线执行：

```powershell
.\.venv\Scripts\python.exe -m pip install -e . --no-deps --no-build-isolation
.\.venv\Scripts\python.exe -m pytest tests/test_version.py -q
```

不得更改项目版本以迎合旧安装，不改全局 Python。工具从 pyproject 读取实际 distribution 名 `flixcli`，用 importlib.metadata 比较已安装版本。

冷启动基准使用 15 个独立子进程，仅运行 --help/--version 等无业务副作用命令。所有子进程隔离 APPDATA、LOCALAPPDATA、TEMP/TMP，保留解释器/OS/版本/命令/样本原始值、p50/p95、时间与 timeout。错误码基准验证无效参数等确定性场景，不发网络消息、不启动服务。

气泡微基准使用合成 100,000 行临时库，先验证结果等价与查询计划，再测预热和重复样本。历史 worker 报过的单次微基准数字（未归档、未做 A/B、未取 p50）不能标成同条件产品对比，也不得用于宣传。**性能结论只留两条**：查询计划走新索引、SQL 次数是常数（由 `test_bubble_query_perf.py` 断言）。

依赖审计先检查 pip-audit 是否已安装；缺失/离线无法查询时记录未执行原因。不为填“安全通过”临时下载未知依赖，不把未发现与未检查混淆。

## 10. 官方 Flix 证据与指标合同

版本证据：官网 download/changelog 在 2026-12-15 抓取显示 2.5.0、更新 2026-12-04；历史 Windows 互通版本为 2.4.0+127，见 interop-v2.9。官方公开 flix-pro/flix-mcp 仓库已确认，具体工具覆盖在 README 未取得前标未验证。

能力矩阵每行包含：capability_id、RelayDesk supported/partial/absent、源码 file:line、官方版本、URL 与抓取时间、差距、行动。协议兼容、功能存在、质量/性能是三种不同证据，不互相替代。

metrics.yaml 至少包含：method、samples、statistic、unit、relaydesk_value、official_value、target、evidence、gate，**建议再加 `as_of`**（每条数字的观测时间 —— 同一指标会在不同轮次得到不同值，没有 `as_of` 就无法判断是哪一次）。无同条件官方数据时 official_value/target 为空并明确 unverified。吞吐、配对时延、续传成功率、远控延迟、音视频质量不作优胜宣传。

交付真源：`docs/competitive/filix-identity.md`、`capability-matrix.md`、`metrics.yaml`。既有竞争草稿保留导航或历史标签，不形成相互矛盾的双权威。

## 11. 并发任务 DAG 与写范围

| 任务 | 子 Agent | 独占写范围 | 本轮收口状态（2026-12-15 冻结；2026-12-22 提交前更新） |
|---|---|---|---|
| 15 | integrate-gui-budget | gui.py、test_gui_api_discover.py、test_gui_startup_budget.py | **已通过最终验收**（17:42 冻结；fresh GUI 终审 62 passed / 30.69 s） |
| 16 | review-core-fresh | 只读 | completed；其「177 passed」是**自报、无归档输出**，不作证据 |
| 17 | ci-gui-gate | ci.yml、pyproject.toml、test_gui_remote.py | completed（Windows GUI job 已补；**2026-12-22 已授权 commit+push，分支 `audit/v2.10.0` 推送不触发 workflow，远端 CI 尚未观测**） |
| 18 | cache-adb-overview | adb_snapshot.py、desktop_api.py、test_adb_snapshot.py | completed（含 `_closed` 终止态 / `probe_error` / refresh pending；**`probe_error` 仅 API 侧，GUI 未消费**） |
| 19 | Lead 文档集成 | 上述 9 个文档 | **已移交 task-31 并定稿**（Lead 停止写这批文件） |
| 20 | isolate-gui-test-mocks | adaptive/copy/scroll/update/navigation 五个测试文件 | **已拆解**：实际由 24-28 落地，20 不再单独写入 |
| 21 | evidence-competitive | docs/competitive/* 与既有矩阵导航 | completed（单一真源三件套；`official_value` 全 `null`） |
| 22 | baseline-cli-environment | scripts/bench/*、verify_editable.py、环境记录与 reports/bench | **已由 task-32 接管并完成** |
| 23 | fix-bind-specific-address | bindcheck.py、test_bindcheck.py | **已通过验收**：先 8 红 → 现 **25 passed**；那 8 条加固用例是回归资产，不许删 |
| 24 | fix-gui-theme-lifecycle | tests/test_gui_theme.py | completed（退出期 abort） |
| 25 | fix-gui-adaptive-lifecycle | tests/test_gui_adaptive.py | completed（退出期 abort） |
| 26 | fix-gui-copy-lifecycle | tests/test_gui_copy.py | completed（退出期 abort） |
| 27 | fix-gui-navigation-lifecycle | tests/test_gui_navigation.py | completed（import 期 mock 隔离 + 线程收尾） |
| 28 | fix-gui-scroll-update-tests | tests/test_gui_scroll.py、tests/test_gui_update.py | **已通过最终验收**（并入最终全量） |
| 29 | review-api-integration-final | 只读 | **已通过最终验收**（64 passed / 7.93 s；30 条 `RuntimeWarning` 提升为 error 也过，旧代码 mutation 会红） |
| 30 | review-plan-evidence-final | 只读 | completed（本文 21 条纠错来源） |
| 31 | finalize-development-evidence | 这 9 个文档 | **completed**（最终数字/命令/相对链接已统一；`check_docs` 24 条 → exit 0） |
| 32 | finish-cli-baseline | tools/verify_editable.py、scripts/bench/*、reports/bench | **completed**（`verify_editable` PASS、单一 dist `flixcli-2.10.0`、15 样本基准） |
| 33 | fresh GUI 评审 | 只读 | **completed**（62 passed / 30.69 s；留下两条未异步化路径作已知限制） |

**本轮收口（除两项外全清）**：任务的实现与验收已完成，2026-12-22 全量复跑
`1039 passed, 8 skipped, 96 warnings, 93 subtests passed in 370.03s (0:06:10)`，exit 0。
**唯二未验证**：远端 CI（2026-12-22 已授权 commit+push；分支 `audit/v2.10.0` 不触发 workflow，结果尚未观测，G5）与官方 Flix 2.5.0 互通（G4，本轮 N/A）。
**编号别再按旧表理解**：24-28 是「GUI 测试修复」，不是评审；真正的 fresh 评审是 29/30/33。
旧版计划把 24/25 写成「待派 fresh 评审」是错的（那两个号已被占），引用旧号会直接指错人。

并发不设人为人数或成本上限；按真实模块继续增加独立实现/复核切片。工具平台容量按实际可用值调度，超容量排队；不为增加人数制造无意义任务。同一文件只有一个写者，冲突范围通过 task revision/消息转交。

执行波次：

1. 并发开发 GUI、ADB/API、bindcheck、GUI测试隔离、CI、证据和基准。
2. 接口稳定后 Lead 组合定向复测，解决跨模块预算和测试污染。
3. fresh reviewer 分别审核运行行为与证据文档；有真实缺陷退回对应写者。
4. 隔离环境完整 pytest、timing 复核、check_docs、diff检查；修复后重跑受影响范围。
5. 汇总发布准备与剩余差距；本地待审后，2026-12-22 用户授权 git commit + push（限该授权范围，不 tag / 不 Release / 不部署）。

## 12. 完整验收与失败处理

所有测试从仓库根显式运行，先断言 pyproject 存在。Lead 创建 `.audit/lead-regression` 或新的隔离目录，为测试进程设置 APPDATA、TEMP/TMP、PYTHONPATH 与 offscreen。旧版本日志不能替换本轮结果。

最终命令由只读隔离检查确认测试收集不会访问真实官方客户端后执行：

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q --ignore=tests/e2e.py --durations=25 -p no:cacheprovider
.\.venv\Scripts\python.exe tools/check_docs.py
.\.venv\Scripts\python.exe -m pytest tests/test_version.py -q      # 3 passed
.\.venv\Scripts\python.exe tools/verify_editable.py                # PASS
git diff --check
```

**本轮最终证据（2026-12-22 复跑）**：隔离 APPDATA/TEMP、`QT_QPA_PLATFORM=offscreen` 下
`1039 passed, 8 skipped, 96 warnings, 93 subtests passed in 370.03s (0:06:10)`，exit 0（Lead 汇总）。
原始日志为本机证据：`.audit/`、`reports/` 目录均被 gitignore、不随仓库分发，仅本机可查；
2026-12-15 的旧冻结记录（本机 `.audit/final-frozen/`）已被本次复跑取代。
中间快照 `1011` / `1002` 一律**不作验收值**。

**可执行性（已核实，不是承诺）**：`tools/verify_editable.py` 现已存在并可跑 —— 我实测
`PYTHONPATH=src .venv\Scripts\python.exe tools/verify_editable.py` → **PASS，exit 0**
（同名 dist 只有 1 条 `flixcli-2.10.0`，import 解析到本仓库 `src/flixcli`）；
基准脚本 `scripts/bench/bench_startup.py`、`scripts/bench/bench_exit_codes.py` 也已落盘。
2026-12-22 用户已授权 commit+push，`tools/` 与这批文档随本轮提交纳入版本库（提交/推送已获授权）；远端 CI 尚未观测（分支 `audit/v2.10.0` 不触发 workflow），「能跑」目前仍只有本机证据。

若 integration 目录含真实设备入口，先核对测试收集与 skip 条件，再选择明确的安全测试集，并在报告列出排除项；不能把排除集称为全部功能验收。真实预算测试如标记 timing，另列重复结果，不能隐藏失败。

完成要求：0 个未解释失败；跳过原因逐项明确；安全边界无退化；旧库数据不丢；GUI mock污染关闭；所有常量文档一致；用户PID15516/8891保持原样。测试数量只按本轮实际统计，**不拿历史值凑数**：v2.9.0 的真实历史档有**两笔、且互不相同** —— `docs/interop-v2.9.md` 记 2026-12-10 全量 `793 passed / 12 skipped / 0 failed`（300.12 s，exit 0）；`docs/RELEASE-v2.9.0.md` 记 2026-12-11 全量 `800 passed / 3 failed / 12 skipped`（3 条失败是本机 ztsm 进程创建超时）。两笔都不是本轮结果，也不得合并成同一个「基线」。

worker末行提交STATUS JSON；Lead解析回执、读取实际diff、自行构造命令复跑。完成任务板不是通过验收。HTTP502等服务中断记作中断，不记为代码通过；恢复从现有文件继续，失败不丢弃已保存成果。

## 13. 文档与发布准备交付

- 本开发计划：技术设计、任务DAG、边界、验收合同。
- `docs/audit/v2.10.0-audit.md`：七维发现总表，状态为修复/待验证/接受风险/后续路线。
- `docs/release/v2.10.0-readiness.md`：本轮实际测试、性能样本、兼容性与未验证项、授权范围（git commit + push）与远端 CI 待观测项。
- `docs/audit/p6-p7-p8-decision.md`：GUI HTTP/CLI混用、端口策略分散、大文件拆分的收益/风险和渐进路线。本轮不因行数大而做无证据大拆。
- 旧 audit/release 草稿保留导航/历史说明；README、SECURITY、CHANGELOG 的用户语义一致。

没有实际测量的启动、内存、音视频或官方互通数据明确留空。任何P1核心可靠性缺陷未关、测试失败未解释或文档门禁红，都维持“候选/未完成”，不写“可直接发布”。

## 14. 知识沉淀

最终收尾时先核实有效 Obsidian 库与其 SKILL.md/AGENTS.md；只写可复用命令、根因、设计决策和验证方式，单会话笔记不超过1.5KB、总写入不超过30文件，不移动未知原文、不触发同步。路径不明确时先核实，不盲写两个库。
