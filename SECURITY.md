# 安全策略

## 报告漏洞

请**不要**在公开 Issue 里提交安全问题。用 GitHub 的
[私密漏洞报告](https://github.com/XinwangTao/flix-cli/security/advisories/new)，
或在 Issue 里只写「有安全问题，请联系我」并留下联系方式。

请附上：影响版本、复现步骤、涉及的端口/接口、是否已在两台真机上复现。

## 支持范围

只对最新 Release 和 `main` 分支的最新提交提供修复。历史版本不回补。

## 设计上的边界（已知且非漏洞）

- `flixd` 与官方 Flix 客户端同处一个局域网时，任何能发起 announce 的设备都可被列为「已发现」；
  **配对**才是信任边界，未配对设备不能投递消息、文件或 `rdAgent` 信封。
- **身份 ≠ 权利：配对之后还有一道「能力授权」**（见下节「能力授权」）。配对只说明
  「我认识这台设备」，不代表允许它执行命令 / 看屏幕 / 控制桌面。
- **身份 = 配对时交换的 256-bit 共享密钥 + HMAC 请求签名**（v2.7.0 起，见下节）。
  `/bubble`、`/file`、`/intent`（剪贴板 / rdShell / rdAgent / 群同步 / 接收确认）、
  `/shell/pty` 所有入口共用一套判定：
  1. 该 peer **有**共享密钥 → 只认签名。`X-Rd-Fp` 必须等于请求体里的 sender，
     `|now - X-Rd-Ts| <= 300s`，nonce 未用过（进程内 LRU，按 fingerprint 分桶），
     `X-Rd-Sig` 正确 —— 全部通过才放行。**验签成功才把来源地址写回**
     `persistence_devices.ip`（地址漂移的正确解法：鉴权通过才更新路由缓存）。
  2. 该 peer **没有**共享密钥（老配对）→ 只认「配对 + 来源地址一致」。地址不一致
     时一律 403 `address-drift-needs-repair`：**不写回地址、不放行、也不再回调
     `/ping_v2` 自证**。修复动作是重新配对交换密钥，而不是让服务端去猜。
- **为什么删掉了「ping_v2 自证」**：fingerprint 在 announce 与 `/ping_v2` 上本来就
  是公开的，旧实现「自报 fingerprint 相同就改写地址并放行」等价于没有鉴权。红队
  2026-11-30 用隔离实例实测：知道公开 fingerprint 就能让 `/bubble` 200、`/file`
  落盘、`/intent rdShell` 真执行命令、`/shell/pty` 101 —— 即远程命令执行。现在同一
  请求一律 403 且 `persistence_devices.ip` 一个字节都不动（回归用例：
  `tests/test_secure_channel.py::RedTeamPoCTests`、
  `tests/test_transfer_security.py::AddressDriftRefusedTests`）。
- **残余风险（传输无 TLS）**：配对时的共享密钥不再经过响应体回显（见「共享密钥」一节），
  但走 HTTP 交换的密钥本身仍暴露给「具备中间人能力」的同网段攻击者
  （ARP/DHCP 欺骗、恶意热点）。所以密钥按**来源**分级：二维码带外 = 强来源；
  明文 HTTP = 弱来源，`flix models doctor` 会分别计数并提示重新扫码配对。
  当前的缓解是「配对要人参与 + 局域网自动配对默认只在私有网段生效」，
  不是密码学保证。要真正消除需要给设备通道加 TLS。
- **局域网自动配对（`autoPairLan`，默认开）是一项明确的取舍，不是更强的验证**：
  同一私有网段（RFC1918 / 链路本地）里发来的配对请求，只要对方地址上确实有机器在
  `/ping_v2` 应答，就直接配对，不再要人输四位码。
  - 打开它意味着**同网段内任何主机都能与本机配对**；配对之后才受上面的 HMAC 约束。
- **配对码在人工流程里是必需输入**：`askPairDevice` 的 `verifyCode` 必须等于本机 4 位配对码，
  否则返回失败；CLI/MCP 在发起网络请求前就拒绝无码调用。配对成功不会因为「对方声称已配对」
  而自动追加其他设备。
- **发现层与鉴权层解耦**：`routing.resolve_target_async` 的候选回退链是
  `ip:port` → 同机兄弟端口（8891/18991）→ 默认网关（热点模式下手机常常就是网关）→
  本机 `/24`（最多 16 个候选、并发 300 ms 预算）。**「找到地址」不等于「信任」**：
  该 peer 有共享密钥时，任何候选命中后仍必须用 `POST /rd/v1/challenge`（空 body +
  签名头）证明它真的持有密钥；挑战被拒（403）按不可达处理，老版本没有这条路由
  （404）只按旧配对降级。
- **Web 连接码面（`/web`，`--web-port` 显式开启，惯例端口 8892）**：连接码 **6 位**
  （`PIN_LENGTH`，10^6 种）。
  新流程只在 `POST /validate-code` 提交连接码，成功后只下发 `HttpOnly` + `SameSite=Lax`
  会话 cookie（12 小时，`SESSION_TTL_S`），连接码不进 URL、页面或后续请求；迁移窗口内的
  旧 4 位链接只作一次性入口（`GET /<4 位码>` → `302 /?legacy=1`）。
  页面、`/ws`、`/upload`、`/devices`、`/group*` 共用同一份服务端失败计数：单来源连续
  **5 次**失败锁 **5 分钟**（`IP_FAIL_LIMIT` / `IP_LOCKOUT_S`），另加**全局 20 次/分钟**
  预算（`GLOBAL_FAIL_LIMIT` / `GLOBAL_WINDOW_S`）防换 IP 分布式爆破；锁定期间正确码在
  `/validate-code`、`/ws` 也返回 429（兼容路径 `GET /<pin>` 一律 302 回登录页）。
  `/upload` 整包上限 **512 MiB**（`MAX_UPLOAD_BYTES`），超限 413。
  细节与红队复现见 `docs/web-pin-threat-model.md`。
- 同一个 `APPDATA` 只允许运行一个 flixd（`DAEMON.LOCK`）；第二个实例直接退出，避免端口与
  SQLite/偏好文件竞争。
- Desktop API（`127.0.0.1:8898`）校验 `Host`/`Origin` 与 JSON Content-Type，阻止网页通过
  DNS rebinding 或简单表单提交驱动本机 API。
- 线日志默认不落盘；仅当显式设置 `FLIX_WIRE_LOG` 时记录，正文只存哈希。**URL 与请求头里
  的凭据一律打码**：`pin`、`token`、`access_token`、`upstream_token`、`api_key`、`secret`、
  `sig`、`x-rd-sig`、`nonce`、`password` 的值替换成 `***`，请求头 `x-api-key`、
  `authorization`、`proxy-authorization`、`x-rd-sig`、`cookie`/`set-cookie` 同样打码，
  并 5 MB 轮转。
- 媒体面（`/webrtc/v1/*`）：`request` / `decision` 都过 `_identify_peer` 验签
  （来源 IP 只是附加信号，**不是**身份依据；未验签来源在日志与响应里只写
  「未知设备（来源 <ip>）」），再叠加能力授权（`view`/`audio` 要 `screen`，
  `control` 要 `control`）。**媒体面不做 legacy 降级**：没有共享密钥的旧配对
  无法证明身份（「IP 一致」在 DHCP 复用 / ARP 欺骗面前不算身份），要重新配对
  交换密钥后才能用。信令本身用会话级 HMAC（X25519 派生 token）+ nonce/seq；
  远程控制的每个事件还会实时复核一次授权，撤销立刻生效。不接公网中继。
- 自动化应答（`flix agent`）只回**已配对**设备，并带前缀过滤、最小间隔与最大跳数护栏，
  不会形成无限对喷。

## 共享密钥与请求签名（v2.7.0）

- **谁生成谁保存，响应体永不回显密钥**：由**发起配对的一方**生成
  `secrets.token_hex(32)`（64 个十六进制字符），放进配对 intent 的 `extra.secret`；
  接受方只落库，成功响应体固定是逐字的 `{0: success}`（旧客户端照样解析出 code=0）。
  接受方**不再**生成密钥、也不回显 —— 无 TLS 时把 64 hex 明文回在响应体里，
  同网段嗅探到这一次交换就等于永久拿到该 peer 的密钥。v2.7.1 及更早的对端若仍回显
  密钥，客户端只在配对成功后按弱来源收下（兼容路径）。
- **密钥来源分级**（`pair_secrets.origin`）：
  - `qr` **强来源**：`flix qrcode --link` 把密钥印在二维码里（`rd_secret=`），
    只走屏幕/纸面这条带外信道；配对 intent 回传时命中本机 `qr_pair_secrets`
    记录（一次性）才认作强来源。
  - `http` **弱来源**：密钥随配对 HTTP 报文交换，具备中间人能力的同网段攻击者
    可以嗅探。它不会阻止配对，但 `flix models doctor` 会单独计数并提示
    「重要设备用二维码重新配对一次」。
  - 旧库的历史密钥没有来源字段，一律按 `http` 解释（那是事实：旧版本只可能走 HTTP）。
- **每个请求**带四个头（两端逐字一致，改格式必须两端同改）：
  `X-Rd-Fp`（发送方自己的 fingerprint）、`X-Rd-Ts`（unix 秒）、
  `X-Rd-Nonce`（≥16 字节随机十六进制）、`X-Rd-Sig`。
  规范串：`f"{ts}\n{nonce}\n{METHOD}\n{path}\n{sha256(body).hexdigest()}\n{fp}"`，
  `sig = hex(hmac_sha256(secret, canonical))`；`secret` 是 64 个 ASCII 十六进制字符，
  **直接当密钥字节用，不做 hex 解码**。
  - `path` 不含 query；`/file` 是流式上传，两端一律用空 body 的摘要
    （`e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`）。
- **拒绝码**（直接进 403 响应体，便于现场区分）：`missing-signature`、
  `bad-signature`、`expired-timestamp`、`replayed-nonce`、`fingerprint-mismatch`、
  `unknown-peer-secret`、`address-drift-needs-repair`。签名存在但无效时**绝不降级**到
  旧路径（否则发个坏签名就能绕过）。
- **`flix models doctor`** 会打印密钥摘要（强/二维码 · 弱/HTTP · 旧配对）与
  已获得特权能力的设备数。旧配对的敏感通道（rdShell / PTY）在地址漂移时会被 403，
  重配对一次即可交换密钥。

## 能力授权（配对 ≠ 授权，v2.7.1）

**根因**：旧实现把「配对」直接当成「授权」。红队用隔离实例证明：拿到某台已配对设备
的共享密钥（而 `autoPairLan` 默认开，同私有网段可零交互配对）就能签名调用
`POST /intent action=rdShell` 执行任意命令、`/shell/pty` 拿到交互 shell、
`/webrtc/v1/session` 申请远程控制 —— 即「局域网任意主机 = 可执行命令 / 可看屏幕」。

**现在的三段分离**：身份（共享密钥 + 签名）→ 能力（本机显式授予）→ 执行。

| 能力 | 覆盖 | 默认 |
| --- | --- | --- |
| `message` | 气泡 / 文件 / 剪贴板 / 群同步 | **配对即授予**（日常功能不回归） |
| `exec` | `rdShell` 一次性 exec、`/shell/pty` | 拒绝，需本机显式授予 |
| `screen` | 屏幕共享的看（`view` / `audio`） | 拒绝，需本机显式授予 |
| `control` | 远程控制（鼠标/键盘事件注入） | 拒绝，需本机显式授予 |

- 持久化在现有 SQLite 的 `capability_grants(fingerprint, capability, granted_at)`；
  `CREATE TABLE IF NOT EXISTS` 原地升级，**升级不隐式授予任何特权能力**。
- **授予入口**：`flix trust <fp|ip[:port]> --allow exec,screen,control`；
  `--revoke`（默认撤销全部特权能力，立刻生效）；`--list` 查看矩阵。
  GUI 侧入口本轮未做界面（TODO），CLI 是权威入口。
- **服务端强制**：rdShell / PTY 在 `_identify_peer` 通过后再查 `has_grant(fp,'exec')`；
  `/webrtc/v1/session` 的 `request` 按能力映射查 `screen`/`control`，
  `decision` 与 media 会话层、远程控制事件都会复核。缺能力统一 403
  `capability-not-granted: <能力> (grant it from the desktop window: 设备 → 授权…)`，
  detail 可直接照着做。
- **撤销立刻生效**：远程控制不是「一次性批准」——每个控制事件都重新对照授权表，
  撤销后正在进行的会话也无法继续注入事件。
- **未验签来源不得冒充身份**：`/webrtc/v1/session` 的 `request` / `decision` 以前只比
  来源 IP，攻击者占住受害者旧地址（DHCP 复用 / ARP 欺骗）即可冒名；现在必须先过
  `_identify_peer`。验签失败的日志与响应只写「未知设备（来源 <ip>）」，**不采用**
  请求体里的 `from` 作为展示身份。

## 模型共享网关（`flix models`，默认端口 18993）

- **默认关闭。** 全新安装时 `enabled=false`，不监听任何端口；要共享必须显式开启
  （设置页「模型共享」或 `flix models start`）。
- **只监听局域网地址，不监听公网**；地址由本机网卡决定，程序不做端口映射、不接外部中继。
- **必须带令牌。** 首次开启自动生成一个随机令牌，之后可用
  `flix models token --reset` 轮换（轮换即时生效）。接受的两种发送方式：
  `x-api-key: <token>` 或 `Authorization: Bearer <token>`。
  401 的回复刻意**不区分**「令牌错」与「令牌格式不对」，避免成为令牌校验预言机。
- **只开放三个端点**：`POST /v1/messages`、`POST /v1/chat/completions`、`GET /v1/models`，
  外加只读的 `/health` 与自检页 `/`。其它路径一律不处理。
- **令牌在界面上打码**（首 6 位…末 4 位）。面板可能出现在屏幕共享画面里，明文会直接泄给
  看的人；要完整值请用「复制手机配置」或「显示连接二维码」。
- **错令牌按来源限流**：同一来源 60 秒内 10 次 401 后锁 30 秒（429 + `Retry-After`）。
- **上游并发闸门**：同时打到上游的数量默认压到 5，其余在本地排队——这不是安全控制，
  是为了不把 cc-switch 打崩。
- **级联中继**（`upstream` 指向另一台 RelayDesk）：转发时用的是**对端令牌**
  （`upstream_token`），客户端自己的令牌不会下发给上游；`allow_remote_upstream` 未开启时
  拒绝把上游指向局域网内其它机器。
- **自检页的令牌在 URL 查询串里**（`/?token=...`），方便手机浏览器直接打开；这是有意的
  设计权衡（页面本身就是持令牌者的工具），但别把这个 URL 贴到公开地方。

## 凭据

仓库与发布产物不含任何密钥或令牌。网关令牌是**运行时生成**、只存在本机的
`shared_preferences.json` 里，不会进版本库。
若你发现提交历史里有明文凭据，请按上面的私密渠道报告，不要自行改写历史。
