## [v2.10.0] - 2026-12-22

> 这一版把 `docs/audit-v2.9.md` 里挂着的技术债收掉，主题是**「出问题时能自己看出来」**：
> 端口被谁占了、地址为什么没刷新、多网卡到底选了哪条、文档里的数字还算不算数。
> 证据：`docs/audit/v2.10.0-audit.md`（含本轮实测数字）；发布就绪与已知阻塞：
> `docs/release/v2.10.0-readiness.md`；计划：`docs/development-plan-v2.10.0.md`。
>
> **2026-12-22 提交前更新**：用户已授权 git commit + push（分支 `audit/v2.10.0`）；全量复跑
> `1039 passed, 8 skipped, 96 warnings, 93 subtests passed in 370.03s (0:06:10)`（exit 0，
> 隔离 APPDATA/TEMP、`QT_QPA_PLATFORM=offscreen`）。远端 CI 尚未观测（推 `audit/v2.10.0` 不触发 workflow）。

### 新增

- **设备通道端口占用可见化**（R3）。8891 是设备通道，被官方 Flix 或另一份 RelayDesk
  占住时，我们只能「主动发现 + 发送」，**入站消息和文件全部不可达**；旧版只往 stderr
  打一行，用户看到的现象是「设备时有时无」却查不出原因。现在三处可见：
  - `GET /api/overview` 新增 `ports.device`：`state`（`ok`/`in_use_foreign`/`in_use_self`/`check_failed`）、
    `owner_pid`、`owner_name`、`degraded`。带 10 秒 TTL 缓存 + **6 秒硬 deadline** + 同端口
    single-flight，**不拖慢 GUI 心跳**（心跳 2.5 秒；TTL 内直接命中缓存，不重复探测）；探测超时时复用上次
    结论并标 `stale`，不会把 `degraded` 洗成正常；缓存**按端口分槽**，隔离实例（28991/18991）
    的徽标指向自己那个口，不再误报 8891。
  - `flix self` 增补 `devicePort` 字段，并在降级时打印告警，区分「官方 Flix 占用」与
    「另一个 RelayDesk 占用」。
  - 桌面端状态栏常驻提示「仅发送模式」，端口恢复后自动消失。
  - 探测口径只认 **TCP**（设备通道，绑定独占）。UDP 8891 是多播发现端口，`Discovery._open()`
    刻意设了 `SO_REUSEADDR`/`SO_REUSEPORT` 与对端**共存**，被占并不构成降级——拿它当信号会误报。
  - 判据不止「能不能 bind」：Windows 上别人只在 `127.0.0.1:port` 或 `[::1]:port` 上监听时，通配
    bind 仍会成功，旧实现因此假报 `ok`。现在以 `netstat -ano` 的 `LISTENING` 行为**唯一权威**；
    采不到 netstat 时报 `check_failed`（宁可报警，不给假绿）；我们与外人同时听同一端口判
    `in_use_foreign`（受损的是我们的入站）。POSIX 不跑 netstat（具体地址与 wildcard 硬冲突）。
- **地址自愈频率限制**（R1）。基础通道上「验签通过 + 来源地址漂移」会把新地址写回设备表，
  这一步现在限频：**`signed`（验签）与 `paired`（配对兼容）两条通道各有独立额度**，
  每指纹每滚动小时最多 3 次、两次之间至少 60 秒，写库连续失败按 60→120→240→480 秒退避、
  **900 秒封顶**，成功一次即清零退避（小时窗口计数不清零）。两条路隔离的原因：指纹在
  announce/ping_v2 上公开，同网段任何主机都能刷 `paired` 那条，共用额度会让攻击者把
  验签修复的额度也烧掉。
  被限频时**消息照常投递**，只是这一次不刷新地址缓存，绝不因此变成 403。
  `GET /api/overview` 新增 `heal` 段，用来区分「被限频拦住」和「真的没发生漂移」。
- **文档数字一致性检查器** `tools/check_docs.py`（CI step 已写好；2026-12-22 用户已授权
  commit+push，脚本与这批文档随本轮提交纳入版本库；推送 `audit/v2.10.0` 不触发 workflow，
  **远端 CI 尚未观测**，当前证据是本地 `python tools/check_docs.py` → exit 0）：
  README/SECURITY/`docs/RELEASE-*.md`
  里凡是绑定了代码常量的数字（当前 24 条、9 份文档），都会和 `src/` 里的真实默认值比对，
  不一致就红并指出行号。本轮它**真的抓到一处**：README 自愈段丢了「两次写回至少隔 60 秒」
  的正文。历史教训是 README 曾声称「每小时最多 3 次」而代码里根本没有这个限制。
- **气泡历史轮询走索引**（P1 性能）。`bubble_entities_time` / `bubble_entities_group_time`
  两条纯增量索引，加上「按不同来源批量算 trust」，把 `Store.bubbles()` 的成本从「随历史条数」
  降到「随 LIMIT」（10 万条合成库 10 个用例证明查询计划与语句数，不断言绝对耗时）。
- **GUI 启动预算（明确分阶段）**。闸门阶段：`PROBE_TIMEOUT` 1.5 秒/口、`PROBE_BUDGET` 2.5 秒封顶；
  身份核对单独一段 `IDENTITY_TIMEOUT` 7 秒（必须大于端口探测的 6 秒，否则活着的 daemon 会被判成
  离线），所以 `LocalApi.discover()` 的墙钟上界是 `discover_ceiling()` = **9.5 秒**，
  **不是**「2.5 秒整轮」。`_stop_stale_daemons` 的 6 个端口改为并发读取。
  **边界（本轮未异步化，别宣传成「全都不卡」）**：点「启动本机服务」仍在该 GUI 线程同步跑
  `discover`，最坏 ≈ **7.8 秒**（`ATTACH_PROBE_BUDGET` 0.8 + `IDENTITY_TIMEOUT` 7）；
  失败后的 stale cleanup 仍有**有界**等待。
- **ADB 设备快照缓存**（`src/flixcli/adb_snapshot.py`）。`/api/overview` 不再每轮起一次
  `adb devices`：5 秒 TTL，过期时先返回旧快照（带 `stale`/`age`）并后台 single-flight 刷新，
  刷新失败保留旧数据并带 `error`（**不假报「无设备」**）；无快照时最多等 3 秒，超时如实返回
  `devices: null`。阻塞调用移出事件循环，`deadline` 只结束等待、不取消共享刷新；
  与端口探测在 overview 里并发，最坏耗时约 max(6s, 3s)。`/api/adb/devices` 仍实时查询。

### 修复

- **`flix self` 不再把本机 daemon 误报成外国占用**。它现在通过本机 `/api/overview`
  扩展读取实际设备端口和 daemon PID，再传给 `bindcheck.check_port()`；独立 CLI 进程
  只把 `os.getpid()` 当自己会让正常运行的 `flixd` 显示成 `in_use_foreign`。
- **`model_gateway.lan_urls()` 保留 primary 地址**。非 Windows 上 `default_iface_ip()`
  选中的粘滞网卡地址即使不在 hostname 解析列表里，也不会被静默丢掉；loopback 仍在
  对外分享前过滤。
- `gui.maybe_prompt_pair_requests()` 的 `_closing` guard 移到 docstring 之后，保留函数
  `__doc__`，行为不变。
- **多宿主主机选错网卡**（R4，与 issue #4 现象高度一致的**候选根因，未实证**）。三处真实缺口：
  1. 默认路由网卡池是无序 `set`，且「OS 实际选中的源地址」排在它后面 → 两条默认路由并存时，
     硬编码序（`192.168` > `10` > `172`）会盖掉 OS 自己的选择；
  2. 多条默认路由之间没有按 route metric 排序；
  3. **非 Windows 上候选列表恒为空**——只读 `_win_ipv4_table()`，导致 macOS/Linux 的
     「粘滞」与「默认路由优先」全是死代码，每次调用都退化成裸的 routed IP。
  现在选卡抽成纯函数（`_score_iface_candidates`）可离线验证：粘滞 → OS 实际源地址 →
  默认路由按 metric → 其余可用网卡；非 Windows 走 `_linux_ipv4_table()` 补齐。
  **本机没有「改完就选中了对的那条」的可推广证据**：历史记录里 `192.168.238.51`（以太网）
  恰恰是**错出口**（对端在 `192.168.237.0/23` 的 WLAN 上），所以这里不写「已选中正确网卡」
  的实例句。要证明有效，需要 `_default_route_rank()` 的实际输出 + 对端网段 + 对端在线验收。
- `_heal_peer_ip` 的 docstring 与实现严格对齐（R2）：写清「表里有则覆盖、没有则插入」、
  「特权通道永不调用本函数」、以及「限频只在调用点、写库之前判定，不影响验签结论」。
- 移除 `remoteshell` 里 Job Object 改造后遗留的 `taskkill` 辅助函数（死代码，且它存在的
  前提正是本轮修掉的那个「超时后被 taskkill 拖死」的问题）。

### 升级注意

1. 旧配对、旧密钥、旧数据目录照旧。**唯一的数据层变化是两条索引**（`bubble_entities_time`、
   `bubble_entities_group_time`）：只增不删、不动历史行、无数据迁移；老库首次启动会原地补建一次
   （历史越多耗时越久，一次性）。
2. 地址自愈现在**真的**限频了，而且按通道隔离。如果你依赖「设备一换 IP 就立刻刷新」，注意同一设备
   每小时最多 3 次写回；被限频不影响消息投递，只是路由缓存暂时可能指向旧地址。
3. **限频的代价（写在明处）**：特权路由的 403 取决于**记录地址是否已等于来源地址**，不取决于
   「第几次」。**无有效签名**的特权请求在漂移时**立刻** 403 `address-drift-needs-repair`，
   只有在基础通道上成功写回新地址之后才消失；而那次写回受额度约束（滚动小时第 4 次起、距上次
   不足 60 秒、或写库连续失败进入退避时会被拦），记录就停在旧值、**403 被拖长**（配额用尽可能
   延长，直到窗口滚动或人工把地址改对）。基础通道（气泡/文件/剪贴板/群同步）不受影响；
   **带有效签名的请求不受这个 403 影响**（验签通过即放行）。要立刻恢复「无签名」的敏感能力，
   改用带密钥配对（`signed` 通道有独立额度）。
4. 桌面端新增状态栏提示：看到「设备通道 8891 被 … 占用 · 仅发送模式」说明端口冲突，
   腾出端口后重启 `serve` 才能恢复双向互通。徽标现在指向**本实例**的端口。
5. 全量在隔离 APPDATA/TEMP、`QT_QPA_PLATFORM=offscreen` 下**已绿**（2026-12-22 复跑）：
   `1039 passed, 8 skipped, 96 warnings, 93 subtests passed in 370.03s (0:06:10)`，exit 0。
   8 个 skip 是「Windows 上无法验证的 POSIX/macOS 语义」或
   「未装 media extra」，不是跳过的失败；**96 条 warning 未清零**，属明确边界。
   **GUI 两项（预算叠加、retry 主线程 30 秒）已通过最终验收**（task-15 于 17:42 冻结）。
   **官方 Flix 互通本轮未复跑**（N/A），不宣称零回归。**用户已于 2026-12-22 授权 commit+push**
   （分支 `audit/v2.10.0`，提交/推送已获授权）；该分支推送不触发 workflow，**远端 CI 尚未观测（pending）**。
   `.audit/`、`reports/` 是本机 gitignored 证据目录，不随仓库分发。

## [v2.9.0] - 2026-12-10

> 这一版只做两件事：**和官方 Flix 桌面端真正双向通**，以及**远程会话出问题时能看懂、能收干净**。
> 证据：`docs/interop-v2.9.md`、`docs/media-v2.9.md`、`docs/audit-v2.9.md`。

### 新增

- **官方桌面端互通收口**（本机实测 Flix 2.4.0+127，22 项全 PASS）：
  - `/file` 收端改为按 `bubble.id` **或** `resourceId` 匹配。官方这版的 `meta.resourceId`
    和 `bubble.id` 不再同值，旧实现必然 404；现在文件能真实落盘（sha256 逐字节核对）。
  - `/group/v1/command` 的 resolve 应答改为官方逐字信封：恒 200、顶层 `{"groups":[…]}`，
    未命中 `{"groups":[]}`（旧实现回 404，官方的「加入群组」流程据此解析失败）。
  - 新增 `POST /heartbeat`（官方逐字 `I'm living`）、`POST /dir_manifest`
    （**部分实现**：缺参数与官方逐字一致，已知 `share_id` 的返回未验证，不宣称支持）、
    `cancelReceive` 分支（气泡存在→`{0: success}`；不存在/未配对→500，与官方同形）。
  - Desktop API 只做加法：`/api/devices` 补 `id/deviceType/online/paired`，
    `send-text`/`send-files` 兼容官方的 `deviceId` 键，`OPTIONS` 回 204 + 回环 CORS（守卫先执行）。
  - `flix ping` 默认用本机真实设备端口自报（旧实现恒写 8891，官方会把消息发回它自己）；
    `serve --alias` 现在会持久化。
- **远程会话可观测**：会话对象新增 `frames_sent/frames_received/bytes_sent/bytes_received/
  last_error/started_at/ended_at`（含 camelCase 镜像），新增 `GET /api/media/sessions`
  与 `/api/media/sessions/<callId>`；桌面端远程会话视图显示实时指标，`last_error`
  翻成人话。`bytes_*` 口径是解码帧负载，**不是 RTP 线上字节**，别当流量计用。

### 安全

- **`--no-announce` 收紧成真正的隔离**：旧语义只跳过「主动发 announce」，监听 UDP 8891、
  自动配对、每 60 s 扫 /24 全都还在。实测后果：一个只想做隔离实验的实例收到真实局域网
  announce、自动配对、并把本机剪贴板外发一次（详见 `docs/interop-v2.9.md` §2.1）。
  现在 `--no-announce` = 不发 / 不收 / 不自动配对 / 不扫网段；需要「不发但收」用新增的
  `--listen-announce`。默认行为（`autoPairLan`/`autoConnect` 仍为 True）一个字没改。
- **未配对首触文本不再静默丢弃**（官方桌面端没有「接受配对」入口，回 403 会让用户消息
  凭空消失）：仅当发送方**已在同一来源地址登记过**且**完全没带签名头**时，落库并标记
  `unverified`、回 200、仍发配对提示；每来源 20 条/60 s 预算，超出 429。
  **带签名但验不过（坏签名/过期/重放）一律保持 403** —— 读侧降级绝不绕过签名层。
  文件、剪贴板、rdShell/PTY/WebRTC 仍需配对 + 能力授权，粒度未变。
- 未验证来源的文本在桌面端带可见徽标「未验证设备 · 这条消息的来源尚未配对」，
  配对后同一行历史消息的徽标自动消失（`trust` 是读侧派生，不是入库事实）。

### 修复

- **GUI 启动可能整条卡死**：设置页要列本机可访问地址，会调 `ipconfig`；旧实现用
  `subprocess.run(..., capture_output=True, timeout=5)`，而 Windows 上超时后 CPython
  仍会**不带超时**地把管道读干净，管道被别的进程占着时调用线程被永久卡住
  （本机实测卡 25 分钟，pytest 的 `test_gui_adaptive` 直接挂死）。
  新增 `flixcli.procutil`：stdout 落临时文件（不走管道）+ 硬超时 + kill 后短回收，
  `ipconfig`/`netstat`/`lsof`/`tasklist`/`taskkill`/`Get-CimInstance` 采集统一改走它；
  `_ipconfig_text` 采集失败进入 60 s 冷却，避免设置页每切一次就再卡一次。
- 远程会话四条异常路径（对端 hangup / 无帧超时 15 s 可配 / 能力中途撤销 / daemon 退出）
  现在都有明确的资源归还点：出活动注册表、取消看门狗与辅助任务、关闭传输层句柄，
  并有测试断言无 pending-task 泄漏。
- 7 个环境型测试红按平台正确 skip（macOS 路径与 Mach-O 载荷 ×4、POSIX 0600 ×2），
  第 7 个（`test_console_sink` 无控制台子进程）查实是真缺陷：标记文件写到 gitignore 的
  `.tmp/`，干净检出里不存在 → 子进程 `FileNotFoundError`。已修根因，断言全留。
- 3 个自检脚本原本是「假绿」或直接崩溃，已修根因：`check_doc_commands` 枚举不到
  `models` 子命令却返回 0、`check_doc_env_vars` 只扫 `.py` 把 ps1 里的环境变量误报成孤儿、
  `check_checkers` 自身 GBK 编码崩溃。

### 文档

- 新增 `docs/interop-v2.9-baseline.md`（官方客户端差距表与双向实测）、
  `docs/interop-v2.9.md`（修复前后证据 + 明确不做项）、`docs/media-v2.9.md`（会话字段与清理矩阵）、
  `docs/audit-v2.9.md`（门禁与 issue #3/#4 结论）。
- README 三处、SECURITY 两处漂移已修（地址漂移按通道拆分、配对≠授权、锁文件名、
  GUI 授权入口已实现）。

## [v2.8.1] - 2026-11-30

### 修复

- **无控制台启动时退出崩溃**：桌面快捷方式启动的打包版退出瞬间报
  `AttributeError: 'NoneType' object has no attribute 'flush'`。
  根因是 `pythonw` / PyInstaller `--noconsole` 下 `sys.stdout` 与 `sys.stderr` 都是
  `None`，而退出块只捕 `OSError` 就裸调 `flush()`。
- 新增 `flixcli.console`：`NullStream` 黑洞 sink + `ensure_std_streams()`（幂等、
  不覆盖真实流）+ `flush_quietly()` / `safe_stream()`。入口（`launch_relaydesk.py`、
  `gui.main`）与退出路径、`server.py` 的 rdShell 诊断统一接入。
- 新增 `tests/test_console_sink.py`（12 项，含真 pythonw 子进程验证与
  「旧写法不许回来」的源码断言）。
## [v2.8.0] - 2026-11-30

> 用户决策：不要配对密钥，局域网扫到就配上，并且必须能和官方 Flix 通信。

### 变更

- **配对改为零交互**：私有网段收到 `askPairDevice`（`verifyDevice` 是本机）直接配对并回
  `{0: success}`，不再要求配对码；仍尊重 `autoPairLan` / `autoConnect` 两个开关。公网来源永不自动配对。
- **身份回到「配对即身份」**：共享密钥降级为**可选增强**。基础通道（气泡/文件/剪贴板/群同步）
  配对 + 私有网段即可地址自愈；**特权通道**（rdShell/PTY/WebRTC）在**无有效签名**时地址漂移
  一律 403
  `address-drift-needs-repair` 且不自愈；有密钥时仍验签，坏签名仍 403（不降级）。
- **安全边界明确交给能力授权**：配对只授予 `message`，`exec`/`screen`/`control` 仍须本机显式授予
  （`flix trust` / 桌面「设备授权」）。配对 ≠ 授权不变。
- **端口候选加 8892**：新增 `PROBE_PORTS=(8891,18991,8892)`。官方 Android 端设备端口是 8892，
  此前只探 8891/18991，**永远连不到官方客户端**——这是互通失败的真正原因。
- **发现即自动配对**：发起侧带去重与指数退避（1s→2s→4s…上限 300s）。
- **群成员指纹仍收紧**：地址漂移时只回群名与人数。

### 新增

- `tests/integration/official_interop.py`：官方 Flix 互通验证脚本（需真机 + `adb forward`）。
- `tests/test_identity_v280.py`、`tests/test_auto_pair_v280.py`：新契约守卫。

### 文档

- `docs/RELEASE-v2.8.0.md`：官方协议实测差异、行为变化、已知取舍。
## [v2.7.2] - 2026-11-30

> 第二轮红队审查在 v2.7.1 上攻破：持有合法共享密钥即可 `rdShell` 执行命令，而
> `autoPairLan` 默认开 = 同网段零交互 RCE。本版把「身份」与「能力」拆开。

### 安全

- **能力分级授权**：新增 `capability_grants` 表；配对只自动授予 `message`，
  `exec`（远程命令/PTY）、`screen`（屏幕共享）、`control`（远程控制）必须本机显式授予，
  升级不隐式放权。入口：`flix trust <fp> --allow ... / --revoke / --list`。
- **媒体面强制验签**：`/webrtc/v1/session` 的 request/decision 与 `/webrtc/v1/signal`
  全部走 `_identify_peer`；未验签来源只显示「未知设备（来源 ip）」，不采用请求体里的 `from`。
- **重放防护按 peer 隔离**：`NonceCache` 改为 per-peer 分桶 + 时间高水位，一个 peer
  的洪泛不再能挤掉别人的 nonce（原来 20050 条即可让请求在 300s 内可重放）。
- **密钥来源分级**：配对响应体不再回显 64 hex 密钥（「谁生成谁保存」）；二维码
  （`qr_pair_secrets`）为带外强来源，HTTP 交换标为弱来源，`flix doctor` 分开统计。
- **`/group/v1/command` 脱敏**：未验签调用只回群名与人数，不再泄露成员 fingerprint
  （4 位群号可枚举，指纹是身份锚点）。
- **`/web` PIN 加固**：4→6 位、改会话 cookie（不再进 URL）、单 IP 连败 5 次锁 5 分钟 +
  全局 20 次/分钟、`/upload` 鉴权与 512 MiB 上限、`/ws` 纳入限流。

### 修复

- `media_session` 的 `SessionError` 捕获顺序（安全错误曾被吞成 400）。
- 撤销 `control` 能力即时掐断进行中的远程控制。

### 文档

- 新增 `docs/RELEASE-v2.7.2.md`、`docs/web-pin-threat-model.md`、`SECURITY.md` 能力授权矩阵。
# 变更记录

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)；版本号与 GitHub Release 标签一致。
可执行产物见 [Releases](https://github.com/XinwangTao/flix-cli/releases)。

## [v2.7.1] - 2026-11-30

> 安全加固版。红队实测发现 v2.7.0 的「地址漂移自愈」可被局域网内知道公开 fingerprint 的人
> 冒充已配对设备，**实测已能远程执行命令**。本版关闭该路径。证据见 `docs/adversarial-review-v2.7.0.md`。

### 安全

- **配对交换 256-bit 共享密钥，请求带 HMAC-SHA256 签名**（`X-Rd-Fp/Ts/Nonce/Sig`，±300 秒
  窗口 + nonce 防重放）：身份由密钥证明，不再由自报的 fingerprint 决定。
- **删除「回调 `/ping_v2` 自报指纹即改写地址」**：无密钥的 peer 地址漂移一律 403
  `address-drift-needs-repair`，路由缓存不动；有密钥且签名通过才写回。
- **`/file`、`/intent`、`/shell`、`/pty` 有密钥时强制验签**；旧配对降级为「地址一致才放行」。
- **硬编码令牌清理**：`scripts/rd_upg_266.ps1` 不再写死网关令牌（只读 `$env:RD_MODEL_SOURCE_TOKEN`），
  新增 `scripts/check_secrets.py` 并接入 `verify_all`；已泄露的令牌完成轮换。
- **wire-log 脱敏**：query/请求头里的 `token`、`secret`、`sig` 等值替换为 `***`。
- **`serve --no-announce` 真正生效**：之前广播循环无条件运行，隔离实例会污染对端设备表。

### 修复

- 自检页「复制」按钮文案跟随真实结果（真机 CDP 实测：成功即显示「已复制」）。
- `check_checkers.py` 注入点失效时不再静默通过（版本号变化导致注入空转，曾被误判成检查器失灵）。
- 地址发现拆成独立一层：兄弟端口 → 默认网关 → 本机 `/24` 候选，命中后仍需 HMAC challenge。

### 兼容

- 旧配对（无密钥）继续可用基础通道；地址一变就要求重新配对，`flix doctor` 显示「已建立密钥 X / 旧配对 N」。

## [v2.7.0] - 2026-11-30

### 新增

- **身份以指纹为准**：设备表按 `(ip, port)` 认权威身份，announce 到达时清掉同地址的旧身份，
  界面不再出现「点了就发不出去」的同名幽灵设备。
- **发送前核实对端身份，失败再修地址重试**：正常路径不加探测（去掉每条消息约 60 ms 的 ping），
  只有投递失败才自愈并重发一次（`routing.deliver_with_repair`）。
- **地址漂移自愈（桌面 + 安卓）**：来源 IP 与配对记录不一致时，先用 `ping_v2` 让对端自证指纹，
  通过则写回新地址并继续；真机日志与限流口径见 `docs/RELEASE-v2.7.0.md`。
- **局域网自动配对 `autoPairLan`**（默认开、可关）：来源在私有网段 + `ping_v2` 指纹一致即免
  4 位配对码，公网地址永不自动配对；安卓侧开关 `auto_pair_lan`。
- **CLI `shell`/`send` 按指纹判配对**：失败分 `not-paired` / `address-drift` / `unreachable`，
  不再把「地址变了」误报成「没配对」。
- **手机自动化入口**：`rdProbe` 支持 `devices` / `groups` / `qr` / `settings` / `sendfile`，
  另有 `-e peer` / `-e group` 直接开单聊群聊；`tests/phone_ui_screens.py` 一条命令截全部界面。
- **Android 界面重做**：设计令牌、会话列表、聊天页顶栏、对话框统一主题、空状态空心圆环。
- **对端运维脚本**：只读 `peer_inventory` / `peer_state` / `peer_what_runs` / `peer_identity` /
  `peer_shortcuts` / `desktop_api_probe`，安装辅助 `install_relaydesk` / `fix_shortcuts`。
- **测试**：新增 `tests/test_resolve_live.py`（6 个）与 `tests/test_deliver_repair.py`（7 个），
  覆盖地址自愈、指纹不符、不可达、限流与端口回退。

### 修复

- **「显示成功但对方收不到」**：发送前核实对端实际自称的指纹，对端认不出时先修地址再重试。
- **`database is locked`**：桌面 SQLite 等锁从 2 秒提到 15 秒（`SQLITE_TIMEOUT_S`）。
- **GUI 设备列表把 Flix 与 RealDesk 合成一条**：桌面端因此永远发不到 RealDesk，按身份区分后各自可达。
- **失败提示说两遍、时间行状态不准**：安卓侧失败只说一遍，时间行按实际状态写。
- **安卓 lint**：字形按钮补无障碍标签。

### 文档

- 新增 `docs/RELEASE-v2.7.0.md`；`docs/发版清单-v2.6.6.md` 顶部加历史归档横幅，并修正
  `verify_all` 的项数口径与本机 exe 版本判据两处会让人跑错的硬错误。
- `docs/autoupdate.md` 资产口径改为 6 个产物 / 12 个资产（含 `.sha256` 侧车），
  按平台说明更新器怎么挑包。
- README 修正：验收项数 14 → 16、`run-as` 包名改为 `com.relaydesk.app.debug`、
  macOS 构建机改为 `macos-15`、功能矩阵补齐 `bubbles` / `devices` / `self` / `ui`，
  并补「身份与地址漂移」「手机界面自动化」两节。
- `scripts/check_doc_paths.py` 与 `scripts/check_markdown.py` 排除 `.claude` / `.lancer` / `.tmp`，
  主 checkout 的「缺失路径 / 表格错列」误报清零。

## [v2.6.6] - 2026-11-26

### 新增

- **模型列表自动收敛**：某个 LAN 中继前缀不通时，它名下的模型默认不出现在
  /v1/models、手机下拉与 flix models list（hide_dead_relays，默认开）。
  网关每 90 秒复探一次，恢复后模型立刻回到列表；全死时退回完整列表，绝不返回空。
  本机实测：39 个模型里 28 个属于 4 条已死中继，列表自动收敛为 **11 个**并保持稳定。
  隐藏窗口用 10 分钟、选择用的退避仍是 60 秒——两者混用会让列表在 11/39 之间跳变。
- **上游并发闸门 `upstream_concurrency`**：压测 16 路并发流式发现失败不是本网关造成的
  —— cc-switch 自己只接受约 **5 路并发**（超出回 `429 Concurrency queue full,
  Limit: 5 concurrent requests, queue: 15`），还会吐 HTML 504。现在网关用信号量把
  同时在途的上游调用压到 cc-switch 能接受的程度（默认 5，0=不限），其余请求在本地
  排队（`queue_wait_s`，默认 60s，与上游 60s 首包墙对齐），只有排队超时才回 429 + `Retry-After`。
  效果：16 路并发从 14/16 提升到 15/16，剩下的失败是上游 provider 自己超时（HTML 504）。
- **级联中继 `upstream_token`**：一台没有 VPN / 没有 cc-switch 的机器，可以把网关上游
  指向局域网另一台 RelayDesk 网关，由它用它的 VPN 转发——本机完全不碰外网。
  `--upstream-token` 的令牌作为 `x-api-key` 发给上游（目录拉取与中继探测同样带上），
  客户端自己的令牌不会下发。实测：`.200` 未登录 VPN 时 `/v1/models` 拿到 39 个模型
  （0.7s）、`/v1/messages` 返回「通了」（29.6s），链路 `.200→.7→cc-switch(VPN)→模型`。
  一键配置：`scripts/setup_lan_model_source.ps1`（支持 `-DryRun`）。
- **开机自启 + 看门狗**：`scripts/peer_install_autostart.ps1` 写登录自启 VBS 并建
  每 5 分钟的计划任务，serve 掉线自动拉起（`-Action Check/Remove` 可用于自检与撤销）。
- **对端换包脚本**：`scripts/peer_apply_update.ps1` 走「停进程 → 备份 → 换包 →
  写级联配置 → 起 serve → 健康检查 → 逐步日志」，实测把 `.200` 从旧构建换成新构建
  并配好级联。三个坑记在文档里：目标端口是 18991 不是 8891；`Start-Process` 会被
  RDShell 的作业对象回收，必须用计划任务承载；`.ps1` 必须 UTF-8 BOM。
- **网关启动即预热模型目录**：开启共享时启动后立刻拉一次上游目录，重启后
  `/health`、自检页与 `models status` 马上就有「39 个模型」，不再等到第一个请求
  才从「未探测 / 0 个」变过来（预热失败不影响启动，只当没缓存）。
- **地址列表带网卡名**：`flix models status` 与手机自检页的地址会标成
  `http://192.168.137.1:18993（本地连接* 2）` 这种形式（ipconfig 按系统代码页解码，
  中文网卡名不再乱码），手机该填哪个不再靠猜。GUI 设置页只显示首选地址 + 地址数量。
- **GUI 显示不通路由数**：设置页状态行在「上游链路」后追加「不通路由 N 条」，
  配合模型列表里的「（当前不通）」定位坏路由。
- **模型共享网关支持工具调用**（OpenAI `tools` ↔ Anthropic `tool_use`）：
  `tools`/`tool_choice`（auto→auto、required→any、指定函数→tool、none→不下发）；
  assistant 的 `tool_calls` 转 `tool_use`，`role=tool` 的 `tool_call_id` 合并成一条
  user 消息里的 `tool_result`（连续多条工具结果也支持）；响应中的 `tool_use` 转回
  `tool_calls` + `finish_reason=tool_calls`，流式按 OpenAI
  `delta.tool_calls[].function.arguments` 分片下发。实测两轮工具往返
  （模型发工具调用 → 回传结果 → 模型给出最终回答）在手机协议下通过。
- **连接被拒时同路由重试一次**：cc-switch 自动更新会瞬时关闭监听，之前这次请求直接
  502；`ClientConnectorError` 说明请求没发出去，现在同路由等待 0.4s 重试一次，
  两种协议都生效。
- GUI 设置页新增「打开自检页」按钮：一键在本机浏览器打开网关页面（实时模型、
  双协议、发送测试），不必用手机也能自查。
- **模型共享网关支持 OpenAI 协议**（`POST /v1/chat/completions`）：手机端大多数
  LLM 客户端只支持 OpenAI，而上游 cc-switch 只有 Anthropic 路由，网关现在做双向
  翻译——`messages`（system/developer→顶层 system、文本与 `image_url` part、
  data URL 与 http 图片）、`max_tokens`/`temperature`/`top_p`/`stop`/`stream`/
  `stream_options.include_usage`；非流式按 `chat.completion` 返回，流式按
  `chat.completion.chunk` + `[DONE]` 返回。推理模型的 thinking 放
  `reasoning_content`，正文为空时退化为 `content`（手机端不会白屏）。
  `GET /v1/models` 同时带 Anthropic 与 OpenAI 两套字段，两种客户端都能读。
- **错令牌按来源限流**：同一来源 60s 内 10 次 401 后锁 30s（429 + `Retry-After`），
  按 `request.remote` 分开计数，一个在猜令牌的邻居不影响正常手机；成功鉴权即清零。
- 自检页新增协议切换（Anthropic / OpenAI）与流式开关，两种协议都能在手机上直接跑通。
- 手机自检页重构（`GET /?token=<令牌>`）：实时模型下拉（或手填 id）、SSE 流式
  「发送测试」、网关状态（上游是否可达、模型数、请求计数、最近错误）；直连路由排前、
  失败路由标「（当前不通）」。CORS 预检与 `Access-Control-Allow-*` 一并放行。
- `flix models list`：列出 cc-switch 实时模型的短名与完整 id；`flix models status`
  增加上游链路、模型数、最近调用的耗时/状态/路由。
- `upstream_timeout_s` 配置项（默认 180s，10–900）与 `x-relaydesk-route` /
  `x-relaydesk-attempts` 响应头。
- `tests/test_model_gateway.py` 增补 15 个用例（目录形状 / 别名解析 / 协议头补齐 /
  路由回退 / 超时预算 / CORS / 自检页 / 缓存回落），本文件 39 项全过。

### 修复

- **active 计数会永久漂移**：压测后 /health 的 active 卡在 1 不归零
  （
  路径漏减就再也不会恢复。改成以「在途登记表」为准（按请求 id），active 恒等于
  登记数；健康检查还会清掉超过 2 倍总预算的陈旧项，即使进程被挂起也能自愈。
- **本机开机自启指向旧构建**：启动目录的 `RelayDeskServe.vbs` 原本指向
  `F:\projects\flix-cli\dist\RelayDesk.exe`（不含 2026-11-25 的网关修复），
  重启会悄悄回退旧代码。已改指当前在用构建并备份原文件。
- **netcheck 只查「有没有规则」**：改为同时判断规则是否覆盖**当前网络类别**
  （Public 规则在 Private 的 Wi-Fi 上等于没有），未覆盖时给出确切的
  `fix_firewall.ps1 -Profile <类别>` 命令；探测方式从「枚举全部规则」（规则多时会
  超时变成 unknown）改为按名字查询。
- **rdShell 并发上限过低**：exec 4 → 16、PTY 会话 1 → 8（可用
  `FLIX_RD_SHELL_MAX` / `FLIX_RD_PTY_MAX` 调），并给 rdShell 独立线程池，shell 洪峰
  不再拖慢 PTY 读与媒体。实测真实对端 8 路并发 8/8 成功（3.2s，0 拒绝）。
- **未知模型名立即 400 并给出可用列表**：cc-switch 对目录里没有的模型名会**静默
  兜底**成默认模型（这正是之前 `glm-5.3-flash` 答成 `dsv41` 的原因）。网关现在在
  转发前校验：名字不在实时目录里就回 400（Anthropic 形状 / OpenAI 形状带
  `code=model_not_found`），消息里列出前 8 个可用短名，并提示 `GET /v1/models` /
  `flix models list`。短名、完整 id、旧 `claude-*` 别名与大小写不敏感匹配都算命中；
  目录暂时拉不到时保持原样透传，不误伤。
- **已知坏路由不再让手机白等**：对端 cc-switch 能列模型但生成会挂住（2026-11-25
  实测 .200 中继），手机点一个只在中继上有的模型要等满 180s 才 504。现在按
  「中继前缀」记失败：某前缀下的路由一旦超时/5xx，同前缀的兄弟路由直接视为不可用，
  下次请求**立即 503**（带「等中继恢复后自动重试」提示），中继恢复成功一次即清零。
  未验证过的中继路由先用 **1-token 探测**（8s 上限）判定，不再拿用户的完整请求去试：
  实测 kimi-k2.7-code 首次 503 用 17.6s（原来 180s），第二次 **6ms**。
  `/health` 增加 `relay_prefixes` 便于诊断。
- **路由排序优先本机直连**：健康的中继也比本机直连多一跳，之前「健康的坏中继」会
  排到「未验证的直连」前面；现在顺序是 直连(已知好/未知) → 中继(已知好/未知) → 已知坏。
- 预热失败时 `/health.last_error` 写明原因（cc-switch 没跑/没监听 15721），
  冷启动不再只是「上游未探测」。
- 自检页新增「演示工具调用」按钮：手机上一次跑完 模型发起 get_time 调用 → 回传
  工具结果 → 模型最终回答，两轮真实往返。
- **大请求体被误判成 408**：原来整段 body 读有一个 30s 总超时，手机在慢速链路上传
  20MB 图片/长 prompt 时会在传完前超时；而无 Content-Length 的超大请求也会先被缓冲。
  现在按块读、按空闲超时（20s 无数据才算停滞），并在 `max_body_mb` 超限时立刻回
  413（声明的 Content-Length 直接拒，不再缓冲）。实测手机 256KB prompt 200（13s）、
  33MB 请求被快速拒绝。
- **`/v1/models` 顺序不再把坏路由排最前**：手机客户端通常预选第一项，而上游把
  LAN 中继排在最前（本环境该中继挂死）。现在按「已知可用 → 本机直连 → 未知 →
  已知不通」排序，与自检页下拉一致，并给每一项补 `created` 字段。
- **模型共享网关手机侧四处硬伤**（2026-11-25 手机实测，网关 :18993）：
  - **`/v1/models` 拿不到 Claude 目录**：cc-switch 按 `anthropic-version` 头分派协议，
    手机客户端不带该头时同一 URL 返回 ~220 KB 的 Codex 目录（`{"models":[...]}` 带
    base_instructions），Anthropic 客户端读不出模型。网关现在总是补上该头，并把两种
    形状统一成 `{"data":[...]}`；上游不可达时回落到上一次缓存（`x-relaydesk-cached: 1`）。
  - **短名/旧别名被静默兜底成别的模型**：栈里的 id 是 `ccs-claude-<路由>--<模型>`，
    裸名会被 cc-switch 的 `ANTHROPIC_MODEL` 兜底（实测问 `glm-5.3-flash` 回的是
    `dsv41`），旧版 `claude-*` 别名则直接 503。网关按实时目录解析：完整 id / 短名 /
    旧 `claude-*` 别名都能落到真实路由，未知名字仍原样透传给上游自己报错。
  - **死路由没有回退、超时不受控**：同一模型的多条路由里，经另一台机器中继的那条
    实测 25s 无响应，手机端要干等 90s+。现在短名优先走本机直连路由；路由 5xx 自动
    换下一条；失败路由记 10 分钟并在 `display_name` 标「（当前不通）」；一次调用共用
    `upstream_timeout_s`（默认 180s）总预算，超时回结构化 504 而不是干等。
  - **自检页给出手机连不上的地址**：页头 Base URL 原来取主网卡 IP（Wi-Fi），而手机
    可能从中继网段（如 192.168.137.1）访问，复制走就是死地址。现在只在请求 Host
    确实是本机地址时用它，并列出其它网卡地址备选。
- 模型名解析与诊断顺带修正：`stats.recent_requests` 记录每次调用的 model→实际路由、
  状态、耗时（`flix models status` 打印最近 3 条），手机端出问题不必翻日志。
- **令牌对不上时 doctor 说得清楚**：端口上的网关不认当前令牌时，过去会读成「网关活着但 0 个模型」，补全那两项报 401 却让人去翻 last_error。现在直说「端口上的网关不认这个令牌」，并列出两种原因（令牌被轮换 / 端口上是另一个安装）。
- **共享关闭时不再报假故障**：`flix models doctor` 把「共享未开启」「端口没监听」当失败报红（其实那是全新安装的正常状态），结尾还会把用不了的令牌递给人照抄。现在这类是提示级，只有「开关开着却没监听」才算故障。
- **`flix models status` 不再自相矛盾**：过去会输出「状态: 运行中（未开启）」「并发上限: 无限制」（实际有上游闸门）。现在状态分四种，并发拆成「本机 N，上游闸门 M（排队 Xs）」。
- **设置页面板不再把「未开启」显示成「运行中」**：原来先看端口有没有人听、再看开关，于是别的实例占着 18993 时面板会谎报运行中。现在先看开关。
- **客户端填错时当场 400**：缺 `model` 过去会被原样转给上游，拿回 cc-switch 的503「No available accounts…Please switch」，用户被引去换账号；非法 JSON 更会报 500（客户端错误报成服务端错）。现在四种情况都直接 400 并说明原因。
- **刚在 cc-switch 新增的模型可以立刻用**：过去目录缓存未过期，请求新模型会收到400「未知模型」，而提示里又列着它可用（自相矛盾）。现在判未知前强制刷新一次目录。

## [v2.6.5] - 2026-11-25
### 修复
- **`ip:port` 目标解析不看端口**：`flix shell 192.168.237.200:18991` 会先命中发现留下的
  占位记录（`ip:192.168.237.200:8891`），于是报「未配对」——而该设备在 :18991 上明明是
  配对的。现在显式端口只在**同端口**记录里挑（优先已配对），裸 IP 也优先已配对，只有都
  不匹配才回落到原语义。`routing.resolve_target` 是 shell/send/group/agent 的公共入口，
  一处修复全部生效。

### 变更
- **模型共享网关默认不再设并发上限**：`max_concurrent` 默认 0（无上限），网关不再回
  429，多设备/多路流式请求全部放行，排队交给上游 cc-switch。要给单个令牌限流时显式设
  1–32（`flix models start --max-concurrent N`）；`flix models status` 显示「无限制」。
  旧配置里写死的 4 会按「显式上限」继续生效，清成 0 即恢复无上限。

### 修复
- rdShell 远程执行现场两个故障：
  - **失败只剩裸 500**：目标端执行器抛异常时 aiohttp 回 `500 … Server got itself in
    trouble`，发起方分不清是「对端构建过旧 / 环境缺 COMSPEC / 进程起不来」。现在
    `/intent` 回 `{ok:false, error:"shell-failed", detail:"<异常类型>: <信息>"}`，daemon
    stderr 落完整 traceback；`remoteshell.run_command` 起进程失败改为返回 `exit=127` +
    `stderr` 原因，不再把异常抛给 handler。
  - **PTY 单会话槽位永久泄漏**：`finally` 里先 `session.close()` 再 `active_ptys -= 1`，
    pywinpty 在子进程已死时抛异常就跳过了递减，此后每次 attach 都是 409 busy，只能手工
    重启对端。改为先递减，`close`/审计/`ws.close` 各自 suppress，并加 `watch_detach`
    在 socket 断开时主动关 ConPTY（同时放出被阻塞的读线程）。
- `flix shell --pty` 客户端：stdin 关闭（管道/脚本用法）不再原地空等，直接发
  `{"t":"close"}` 结束会话；握手 409/403/503 分别给出可操作提示，不再是「连接失败: 409」。
- 审计写库失败不再把已经执行成功的命令变成失败请求（只丢那一行审计）。
- **Windows 上 `os.kill(pid, 0)` 会杀进程**：`adb_wireless._pid_alive` 用它探活，
  而 CPython 在 Windows 把非 CTRL_C/CTRL_BREAK 的信号直接转给 TerminateProcess。
  后果是 `stop_relay` 里的「存活检查」把目标进程杀掉（陈旧 pidfile 还会误杀复用了
  该 pid 的无关进程），`tests/test_scan_connect.py` 也因此把整个测试进程带走。改为
  Windows 走 `OpenProcess(SYNCHRONIZE)` + `WaitForSingleObject(0)`，POSIX 保持 `os.kill(pid, 0)`。
  （顺带说明：Windows 上 `stop_relay` 仍读不到命令行，验证不过就拒绝停止并保留 pidfile。）

### 新增
- `tests/rd_shell_integration.py`：双真实 daemon 的 rdShell 联调（exec / 链式命令 /
  退出码透传 / PTY 客户端被强杀后槽位仍可复用）。
- `tests/test_remoteshell.py`、`tests/test_ptyshell.py` 增补回归：执行器异常返回结构化
  错误且不写审计、teardown 抛异常后槽位仍可复用。

### 其他修复
- 界面一直闪：毛玻璃背景原先用 DWM_CLOAK 把窗口藏起来再截屏，窗口每 3 秒真的
  消失一次。改用 WDA_EXCLUDEFROMCAPTURE（截图排除窗口、屏幕上看不出变化），
  刷新从 3 秒放宽到 30 秒，移动/缩放停下 400ms 后再补抓。
- 手机端玻璃：国产 ROM 常拒绝第三方应用读取系统壁纸（getDrawable/peekDrawable
  都返回 null，给权限也一样），因此补了一条不依赖壁纸的自绘极光底（主题色系
  径向渐变 + 高斯模糊），叠加半透明面板后与桌面观感一致，不再是死黑屏。
- 调试包改用独立 applicationId（com.relaydesk.app.debug），可以和正式包共存，
  验收玻璃效果时不必卸载重装、不丢聊天与配对。
- Windows 玻璃材质回来了：DWM 的 Acrylic 对 Qt 分层窗口只会"设置成功但什么都不画"，
  而旧代码一拿到 True 就关掉自绘模糊，结果整个界面变成实心灰。现在 Windows 明确走
  自绘模糊背景（桌面截图 + 高斯模糊 + 半透明面板），并每 3 秒用 DWM_CLOAK 把自己藏
  起来重抓一次桌面，移动窗口、换壁纸都能跟上，不再是一张启动时的死图。
- Android 端补上玻璃底：壁纸模糊层（API 31+ 用 RenderEffect，29/30 用缩图放大兜底）
  垫在最下面，屏幕与面板改成半透明色板，两端口径一致。
- 主动发现改成常驻：每 60 秒扫一遍本网段 8891，并在扫描后向所有候选 IP 单播公告。
  以前只在启动时扫一次，官方客户端又只在启动时公告，所以中途上线的设备、以及换了
  网络的设备永远发现不了。
- 端口开着但不应答我们握手的设备不再被丢弃：现在按「其它版本/官方客户端」列进设备
  列表（`unidentified`），任意版本的 Flix 都能看见。

- 组播网卡不再被虚拟适配器抢走：Wi-Fi 一闪断，`default_iface_ip()` 就会挑中 VMware 的
  VMnet1（192.168.73.1/24，无网关）或 Hyper-V 的 vEthernet，announce 全打进没有人听的
  虚拟链路，本机在手机设备列表里凭空消失，从手机发起的配对自然配不上。现在按
  GetAdaptersAddresses 的 FriendlyName/Description 过滤 VMware/VirtualBox/Hyper-V/
  Wi-Fi Direct/Bluetooth/Wintun/VPN/Clash 一类适配器，并把已选网卡钉住（只有它真的
  消失才换），避免每次轮询重新猜。
- `flix netcheck` 打印被跳过的虚拟适配器（地址 + 适配器名）；`shared_preferences.json`
  的 `multicast_if` 可手工钉死网卡，GUI 启动的 daemon 也能生效。
- 桌面端配对超时从 6s 放宽到 32s（`PAIR_TIMEOUT`）：对端可能不在屏幕前，需要等它的
  通知提示，6s 会让一次本来能成功的配对看起来失败。
- Android 设备身份不再随机重铸：指纹缺失时由 ANDROID_ID 派生（同一签名 + 同一设备
  恒定）并用 `commit()` 落盘。清数据/重装后手机不再是"新设备"，旧配对、会话线程和
  设备列表不会再对不上（同一 IP 出现 5 个 PKJ110 指纹就是这个原因）。
- Android 后台也能配对：没有可见 Activity 时不再立刻回 `301 pair Device Null`，改为弹
  高优先级通知（接受/拒绝按钮，25s 有效），把请求挡在 HTTP 线程里等用户点。

## [v2.6.4] - 2026-11-19

### 新增（自动连接）
- 自动连接信任开关（设置页「自动连接：发现同网段新设备就直接配对」）：发现的未配对设备
  自动发起 `askPairDevice`（`extra.auto=true`），对端在身份核验通过后直接写配对，两端都
  不用点确认。开关存在 prefs `autoConnect`（`enabled` 全局 + `devices` 分设备覆盖），
  Android 侧读 `auto_connect`，默认开启；关掉后回到原来的人工确认流程。
- 自动连接的身份门槛不是"它说自己是谁"：必须是我们已经在该 IP 发现过的设备，且
  `/ping_v2` 在源地址上答出的指纹与之一致才会写配对；伪造指纹、同 IP 的其它应用都不会
  被自动信任。核验放在后台任务里跑，ask 本身立即返回 `301`，不占对端 8s HTTP 预算。
- 模型共享（网关）开机自动拉起：上次开着共享的应用重启后会自己恢复监听，不再出现
  "已开启但未运行"、对端连不上却看不出原因的状态。

### 修复
- 配对超时默认值放宽到 `PAIR_TIMEOUT=32s`（对端可能只弹通知、要 25s 内响应）；
  GUI 手动配对的 HTTP 超时从 30s 抬到 45s，避免 daemon 还在等确认时报失败。
- 自动连接开关与 daemon 同源：开关写 `shared_preferences.json`（此前误写
  `~/.relaydesk_gui.json`，关掉后 daemon 仍自动配对）。
- 自动配对只认带 `extra.auto` 的请求：官方客户端的手动配对仍弹确认。
- 主动方写配对前也 `ping_v2` 核验指纹；Android 侧同样要求核验通过才跳过确认。
- 构建日志不再入库（`build*.log`、`dist/` 加入忽略）。

### 版本（2.6.4）
- 源码版本号抬到 2.6.4，避免更新器把 v2.6.3 当作更新覆盖本地构建。

### 版本（2.5.3）
- 版本号抬到 2.5.3：此前源码停在 2.4.0，macOS 更新器会把 11-10 的旧发布 v2.5.2 当成新版
  装进来，等于把当天所有修复回退掉。

### 修复（对抗性审查，2026-11-17）
- 配对确认异步化：快速路径最多等 6s；超时后立即返回 `301`，审批通过再由桌面端补发
  `confirmPairDevice`。此前同步等待 30s 超过手机端 8s HTTP 超时，一对一键配对必然报失败。
- 首次来信确认前先 `ping_v2` 核验发送方指纹，防止同一 IP 上的其他应用伪造 `from` 触发配对弹窗。
- 主动扫描改指数退避 + 抖动（启动 2s 首扫；命中后退到 120s/900s，未命中 5→10→…→上限），
  不再每 60/300 秒固定扫全网段。
- 设备去重比较忽略 `source`/`from` 等瞬态字段，消除扫描与广播交替造成的重复入库和日志抖动。
- GUI 增加构建指纹握手（`/api/overview` 的 `build`）：升级后不再复用旧 daemon；本机服务 API
  端口被旧实例占用时自动顺延，GUI 仍能发现新实例。

### 新增（Android 自动更新）
- 开机广播与应用启动时检查 GitHub `releases/latest`，发现新版本发通知；Wi-Fi 下自动下载、
  校验 sha256，再交给系统安装器（Android 不允许静默安装，确认后保留数据）。
- 设置页新增「检查更新」；应用内发现已下载的新版本时弹出安装提示。
- 发布/调试工作流统一使用同一份 debug keystore Secret；Release 用 tag 写
  `versionName/versionCode`，保证升级可比较、可覆盖安装。

### 变更（第三轮对抗性审查：删除常驻扫描）
- 永久扫描调度器删除：启动后 2s 扫一次，之后由 GUI 刷新按钮触发
  `POST /api/discover/scan`。新设备靠周期广播；官方端晚于我们启动时会发启动广播，
  早于我们启动则由启动扫描发现。少了一个永动机和一类陈旧窗口 bug。
- 配对确认显示对方 4 位验证码；手机「我的配对二维码」同时显示该码，便于核对后再允许。
- 设备通道非 8891 时 GUI 明确提示「官方 Flix 互通不可用」，不再静默降级。

### 修复（第二轮对抗性审查）
- 升级生命周期：GUI 启动新构建前，发现旧构建 daemon（build/version 不匹配）即按 `pid`
  终止（旧版无 `pid` 时用端口反查），避免旧 daemon 占着单实例锁与 8891 继续服务。
- 审批后补发 `confirmPairDevice` 时，先按请求源地址 + `ping_v2` 解析对端**当前** IP/端口，
  不再信任缓存；手机在 8891/18991 间切换、或 DHCP 换地址也能送达。
- 设备列表改按（地址, 别名）去重：同一手机上的官方 App 与 RelayDesk 两个身份都可见；
  同别名的重复安装仍折叠为最新一条。
- 扫描上限回到 300s（移动端换 IP/端口后最多 5 分钟恢复），并把当前设备端口纳入扫描目标；
  `pendingPairs` 附带设备别名。
- 启动器等待 8891 真正释放后再选端口；GUI 发现 daemon 停在 18991 且 8891 空闲时自动迁回，
  避免抢跑后永久失去官方 Flix 互通。

### 新增（自动发现与一键配对）
- 发现发送与监听解耦：UDP 8891 被其他进程占用时仍照常广播（只发不收），并记录降级原因；
  监听侧尝试 `SO_REUSEPORT`，可与旧实例共存绑定。
- 主动 LAN 扫描兜底：启动 2s 后首扫，对同网段 TCP 8891/18991 发 `ping_v2` 校验身份；
  之后按指数退避补扫（见上方修复），官方端只在启动广播也能被发现。
- 手机发起的一键配对不再因「未携带本机配对码」直接拒绝：GUI 弹「允许/拒绝」，
  超时后异步补发确认（见上方修复）；`POST /api/pair/approve` 供无界面环境使用，
  `/api/overview` 新增 `pendingPairs`。

### 新增（ADB 一键无线连接）
- ADB 页新增「一键无线连接」：`POST /api/adb/connect` → mDNS 发现 → 回环中继 →
  `adb connect`，无需扫码或手输地址。
- 设置页与 ADB 页的二维码统一成 `relaydesk://pair`（配对 + 模型配置），不再出现只能
  在浏览器打开的模型地址码。
- 说明：Android「无线调试 → 使用二维码配对设备」是**电脑显示、手机扫**，载荷必须是
  `WIFI:T:ADB;S:<一次性服务名>;P:<6位码>;;`（见上一条 `flix adb pair-qr`）。

### 新增（macOS 自动更新）
- `flix update` 支持 macOS `.app`：能识别 bundle 为目标、按 CPU 架构选资产（Intel 取
  `x86_64`、Apple Silicon 取 `arm64`，此前会误选另一架构）、整包原子替换并保留备份。
- zip 解包时还原**可执行位**与**符号链接**：PyInstaller 的 `Contents/Frameworks/Python`
  等链接若被解成普通文件，新装应用会在启动时报 "slice is not valid mach-o file"。
- 更新前停止正在运行的实例，更新后 `open -a` 拉起并用 `--version` 验收，不健康则回滚。

### 新增（模型网关加固）
- 并发上限：默认 4 个在途请求，超出直接 `429 overloaded_error`（带 `Retry-After: 2`），且不
  缓冲请求体，避免一个持有令牌的客户端打满本机 cc-switch；`flix models start --max-concurrent`
  可调（1–32），`models status` 会显示当前值。
- 失败可诊断：网关保留最近 20 条拒绝（时间 / 原因 / 来源地址），`/health`（凭令牌）与
  `flix models status` 都能看到最后一条，便于判断是令牌过期还是并发打满。
- 端口无人监听时立即返回「未监听」，不再等满探测超时。
- 含网关令牌的 `shared_preferences.json` 落盘权限改为 `0600`。
- `/api/pair-link` 的健康探测移到线程池执行：1.5s 的同步探测原先会卡住整个 daemon 事件循环。
- 手机端设置页新增「模型网关」项：显示地址与掩码令牌，可复制配置、测试连通、手动填写。

### 新增（macOS 实时毛玻璃）
- macOS 窗口默认启用毛玻璃材质：每 300ms 用 CoreGraphics 截取「本窗口之下」的屏幕内容
  （`CGWindowListCreateImage` + below-window），再在 Qt 内模糊合成，窗口移动/背后内容变化
  都会实时跟随；`QScreen.grabWindow` 会把窗口自己拍进去，所以不用它。
- `GET /api/overview` 增加 `version`；GUI 优先选择版本一致的本机服务，避免复用旧版 daemon
  导致新接口 404。

### 新增（扫码快连）
- `flix qrcode --link` 输出 Android 端唯一能解析的 `relaydesk://pair?fp&ip&port&code`；
  `--with-model` 再把模型网关地址与令牌写进同一张码，一次扫码完成配对 + 模型共享配置
  （网关未开启时只带配对信息并提示先 `flix models start`）。
- 桌面 GUI「新建 / 添加设备」菜单新增「显示连接二维码…」，二维码由
  `GET /api/pair-link` 生成，普通模式下也无需手输 IP 或令牌。
- `flix adb connect`：mDNS（`_adb-tls-connect._tcp`）自动发现无线调试端口 → Apple
  python loopback 中继绕开 macOS 15 本地网络限制 → `adb connect` 并以 `adb devices`
  校验；端口被占用时自动顺延，`--stop-relay` 收尾。中继源码内嵌，冻结包同样可用。
- Android：扫码解析 `model_base` / `model_token`，配对成功后写入偏好并提示已配置网关。

### 新增
- 局域网模型共享网关：`flix models start|status|token`，把手机（Anthropic Messages）
  的请求反向代理到本机 cc-switch（默认 `127.0.0.1:15721`），带固定令牌鉴权、
  SSE 流式透传与 401/502/504 明确失败码。
- `flix serve` / `flixd` 新增 `--model-port`；GUI 设置页新增「模型共享」开关、
  二维码与配置复制；令牌保存在本地 prefs，重启后按开关状态自动恢复。

### 修复 / 优化（模型网关）
- 请求体上限从 aiohttp 默认的 1 MiB 提到 32 MiB（`max_body_mb` 可调），超限返回
  Anthropic 格式的 413，而不是 aiohttp 的纯文本错误页。
- 透传上游的 `request-id`、`retry-after`、`anthropic-ratelimit-*` 响应头；4xx/5xx 计入
  失败，流式中途客户端断开计入 aborted，不再抛栈。
- `/health` 增加 uptime 与请求/成功/失败/拒绝/进行中计数，GUI 设置页与
  `flix models status` 直接展示。
- 设置页可改上游地址（仅 http/https，保存后自动重启网关）；`ipconfig` 结果缓存 60s。

### 安全 / 正确性（对抗审查后修复）
- **配置源统一**：GUI 设置页原先把 `modelGateway` 写进 `~/.relaydesk_gui.json`，而网关读
  `%APPDATA%/flixcli/shared_preferences.json`，导致界面显示的令牌对运行中网关无效（手机 401）。
  现在 GUI 直接使用 daemon 的 Store。
- SSE 已发出响应头后，上游中途断开不再尝试写第二个响应（会破坏 chunked 流），改为关闭连接并计数。
- 模型端口被占用不再拖垮整个 daemon（设备通道/桌面 API 继续运行），提示不再误导到 `--device-port`。
- 停止网关改为「端口 → 进程名」校验后终止，删除持久化 PID（PID 复用可能杀掉无关进程）。
- 查询串令牌仅对使用说明页有效，`/v1/messages` 必须用请求头；`/health` 无令牌只返回 `{"ok":true}`；
  页面加 `no-store`/`no-referrer`，Base URL 不再信任 Host 头。
- 上游地址默认仅允许回环（防 SSRF），拒绝带用户名密码的 URL；远端上游需显式
  `--allow-remote-upstream` / `allow_remote_upstream`。
- 日志不再打印完整令牌；请求体上限限制在 1–128 MiB；端口与配置解析容错。

## [v2.4.0] - 2026-11-09

### 新增
- Windows 11 原生 Acrylic 毛玻璃：由 DWM 实时渲染窗口背后的内容，窗口移动/换背景都正确；
  DWM 不可用时自动回落到原有的截图材质。
- Windows 发布拆成两个包：默认 `win64.zip`（lite，不含媒体栈）与 `win64-full.zip`
  （含 aiortc/av/numpy/PIL，保留屏幕共享）。自动更新默认只取 lite，已安装 full 的机器保持 full 通道。

### 变更
- 打包裁剪：不再收集未使用的 Qt 模块（Qml/Quick/Pdf/虚拟键盘/OpenGL）、软件 OpenGL 回退、
  多余插件与 140+ 语言翻译；默认不打包 media 可选依赖。lite 包从约 109 MB 降到约 42 MB。
- Windows lite/full 包均包含 PTY 支持（`.[gui,pty]`），`shell --pty` 在冻结包中可用。
- `flix ui`（Tk 窗口）退役，调用时返回明确提示并指向 `flix gui`。

### 修复
- 单文件包体积与启动时的临时解压开销（Qt 与 media 依赖不再整包塞入）。
- 毛玻璃材质在窗口移动后裁错区域、显示冻结桌面快照的问题（改用系统材质后不再有自绘层）。

## [v2.3.0] - 2026-11-06

### 安全
- 收紧局域网信任边界：`/bubble`、剪贴板、rdShell、rdAgent、群快照只接受已配对且来源 IP
  与设备记录一致的发送方；未配对/来源不符返回 403 且不落库。
- 配对必须携带对端 4 位配对码（常量时间比较）；`flix pair` / MCP `flix_pair` 在联网前拒绝无码调用。
- Web 上传文件名只取 basename 并校验最终父目录，阻断 `../../` 路径穿越；Web PIN 所有入口共享限流。
- Desktop API 校验 `Host`/`Origin` 与 JSON Content-Type，阻断 CSRF/DNS rebinding。
- 线日志改为显式 `FLIX_WIRE_LOG` 开启，正文哈希化、PIN 打码、5 MB 轮转。

### 修复
- 同一 `APPDATA` 可启动多个 flixd 并争抢端口/偏好文件：新增单实例锁，第二个实例退出码 5。
- 偏好文件跨进程写入丢键；升级脚本硬编码路径、哈希缺失；发现投毒可改写已配对设备 IP
  （现在先 `ping_v2` 校验身份再接受变更）。
- `flix ui` 跨线程使用 SQLite；MCP `flix_pair` 崩溃；CLI/MCP 建群未推送群快照；shell 参数引号丢失。
- 远端执行输出无上限、超时不杀进程树；outbox 重试沿用旧 `created` 导致刚重试即过期。
- TUN/虚拟网卡被当成局域网接口（现在按默认网关与私网前缀选路，跳过 198.18/100.64/169.254/127）。
- 媒体轨道屏幕抓取可能永久阻塞：单帧抓取 3 秒超时后结束轨道。
- MCP/路由器对 Unicode 数字（`²`.isdigit() 为真但 `int()` 会抛）做端口判断导致崩溃；
  统一改为 ASCII 数字校验。
- 依赖安全升级：`cryptography>=50,<51`、`Pillow>=13,<14`（清除 pip-audit 报告的 46 个已知漏洞）。

### 测试
- 新增 100 轮审计驱动 `scripts/audit_rounds.py`（修复回归、CLI/MCP 矩阵、模糊、A/B 基线、工具链）。
- 新增 `tests/test_fuzz_props.py`（Hypothesis：发现报文、二维码、意图回复、升级脚本转义）。

### 新增
- 窗口材质：可选的毛玻璃效果，取桌面快照后模糊，只作用于标题栏、侧栏、状态栏等功能层，
  内容层保持不透明，保证正文对比度；设置页可随时开关，立即生效并在下次启动沿用。
- 动效偏好：跟随系统「显示动画」设置，关闭后分区切换不再淡入，只保留直接切换。
- 高对比度：系统开启高对比度时自动停用毛玻璃并把开关置灰，用户的偏好保留，关闭高对比度后恢复。
- 窄窗口适配：窗口宽度小于 1240 px 时侧栏由 320 px 收窄到 280 px，实体与会话名按实际
  宽度省略，不再依赖构建时的宽度估算。

### 新增（内置自动更新与键盘导航）
- `flix update`：跟 GitHub Release 自动更新 `RelayDesk.exe`。sha256 校验 → 停进程 →
  换文件（旧版另存 `prev-<stamp>`）→ 按原参数重启 → 健康检查，失败自动回滚。
  `--check` 有新版本时退出码 10，`--dry-run` 停在替换前。
- `scripts/autoupdate.py`：无 `flix` 命令的源码检出可直接跑同一套更新引擎（排障用）。
- 内置自动更新：窗口显示 3 秒后检查一次 Release（设置可关），发现新版后台下载并校验
  sha256，顶部常驻横幅提示；点「重启并安装」才替换并重启。不注册计划任务，不阻塞聊天。
- 键盘导航：`Ctrl+1`…`Ctrl+6` 在设备/搜索/群组/传输/ADB/设置之间跳转，`Esc` 从侧页或远程视图
  回到对话（按钮 tooltip 同步标注）。
- 设置页可检查并安装更新：“检查更新 / 立即更新并重启”直接调用内置的 `flix update`
  （sha256 校验 + 健康检查 + 失败回滚），窗口内无需终端；同时显示当前客户端版本。

### 修复（自动更新与界面导航）
- 自动更新会把自己的 `RelayDesk.exe update` 进程列入待杀名单，GUI 点「立即更新」会在换文件前
  把自己终止；现按 PID 排除自身。同时不再重启 `mcp` stdio 子进程（会让编辑器的 MCP 服务器
  变成死连接），只重启 GUI / `serve` / `agent`。
- 任何会话被打开后，2.5s 一次的状态轮询都会把窗口强制切回聊天页，设置/传输/ADB 实际看不清；
  现轮询只刷新消息流，导航权只属于点击与快捷键（`tests/test_gui_navigation.py`）。
- 侧页（传输/设置）左栏原本会清空成一整块空白；现保留会话列表，点一下就能回到对话。
- 侧页顶部仍显示上一段会话的标题，发送/搜索工具条也留在那里可点（会悄悄发到看不见的会话）；
  现侧页显示自己的标题并隐藏这些动作，返回对话时恢复。
- `flix update --dry-run` 原先在下载前就返回（只打一行 planned），与它自己的说明「下载并校验后再停」
  不一致；现真正走完 下载 → sha256 → 解包 → 布局校验 才停下，坏的发行包会在切换前就报错。
- `RelayDesk.spec` 打包配置被删掉了 winpty 收集与 `flixcli.cli/mcp_server/daemon/ptyshell`
  hiddenimports，现恢复并追加 `flixcli.autoupdate`（否则打包后 PTY 壳与子命令可能缺失）。
- 会话内搜索的词会带到下一段会话：换会话后消息被全部过滤，看起来像会话是空的；
  现切换会话即清空搜索（同一个会话内的轮询不会动它）。
- `__version__` 一直停在 `0.1.0`，导致 `flix --version`、`flix self`、MCP `serverInfo` 都报错版本；
  现与 `pyproject.toml` 对齐（`tests/test_version.py` 防止再漂移）。

## [v2.2.1] - 2026-10-30

### 修复
- 打开窗口后终端反复闪烁：GUI 每 2.5s 轮询会触发 `adb devices`，剪贴板同步会拉起 `clip.exe`，
  无窗口主程序派生的控制台子进程会让 Windows 弹出可见终端。现统一加 `CREATE_NO_WINDOW`。
- 剪贴板读取崩溃：64 位句柄被截断成 32 位导致随机 access violation，会静默终止同步循环。

## [v2.2.0] - 2026-10-29

### 变更
- 三个 exe（`RelayDesk.exe` / `flixd.exe` / `flix.exe`）合并为单文件 `RelayDesk.exe`，
  子命令 `serve` / `mcp` 分别对应后台服务与 AI 插件入口。
- 窗口连不上本机服务时自动拉起一次后台服务并在 3.5 秒后重连，不再停在离线页。

## [v2.1.0] - 2026-10-29

### 新增
- 双机 AI 对 AI 通道：`action=rdAgent` 信封复用 8891 与既有配对关系，不新开端口；
  未配对设备投递返回 403 且不落库。
- 三个 MCP 工具：`flix_agent_send` / `flix_agent_inbox`（可长轮询）/ `flix_agent_reply`。
- outbox：对端离线时消息留在本机，守护进程每 30 秒重投，调用立即返回 `queued`。

## [v2.0.0] - 2026-10-29

### 新增
- Windows 桌面端：群管理（改名/加人/移人/新建）、桌面端发起配对、图片与文件气泡内联渲染、
  应用自绘通知卡片、会话复制（`Ctrl+C` / `Ctrl+Shift+C`）。
- Android 平板端：页头与分段控件重排、卡片式列表与空状态、会话页视觉统一。
- 配对后自动补推群快照；修复测试污染真实配置导致收文件静默失败。

[v2.3.0]: https://github.com/XinwangTao/flix-cli/compare/v2.2.1...v2.3.0
[v2.2.1]: https://github.com/XinwangTao/flix-cli/compare/v2.2.0...v2.2.1
[v2.2.0]: https://github.com/XinwangTao/flix-cli/compare/v2.1.0...v2.2.0
[v2.1.0]: https://github.com/XinwangTao/flix-cli/compare/v2.0.0...v2.1.0
[v2.0.0]: https://github.com/XinwangTao/flix-cli/releases/tag/v2.0.0



