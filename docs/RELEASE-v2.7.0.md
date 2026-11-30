# RelayDesk v2.7.0 — 身份按指纹，地址会自愈

> **一句话**：把手机与电脑的身份判定从「地址」改为「指纹」，并补齐局域网自动配对与手机自动化入口。

## 为什么改

旧逻辑把设备表按 `(ip, port)` 认身份。地址会漂移：DHCP 换租约、手机从 Wi-Fi 切到 USB 桥、
NAT 之后源地址变化。三种常见症状都来自同一处：

- 发送端「显示成功」，对方却收不到（接收方按旧地址判来源不符）；
- 明明配过对，`flix shell 127.0.0.1:18991` 却报 `not-paired`；
- 同一台机器换端口（官方 Flix 占 8891，RelayDesk 退回 18991）后，缓存里的旧行让每条命令都发到死端口。

本版把「地址」降级为**位置缓存**，把「指纹」作为**身份**。

## 合进来的能力

| # | 能力 | 落点 |
|---|---|---|
| 1 | 身份以指纹为准；设备表按 `(ip, port)` 认权威身份，announce 是地址的权威身份，同地址下的旧身份自动清理 | `src/flixcli/daemon_runtime.py`、`config.py` |
| 2 | 发送前先核实对端身份，失败再修地址重试；正常路径不加探测（去掉每条消息约 60 ms 的 ping 代价） | `src/flixcli/routing.py`（`resolve_live` / `deliver_with_repair`） |
| 3 | 局域网自动配对：私有网段 + `ping_v2` 在该地址答出同一指纹即免 4 位配对码，默认开、可关 | `server.py`、`config.py`（`autoPairLan`）、安卓 `auto_pair_lan` |
| 4 | 地址漂移自愈：来源 IP 与配对记录不一致时先自证指纹，通过则写回地址并继续（桌面限 3 次/小时，安卓 3 次/10 分钟） | 桌面 `/file`（`server.py`）、安卓 `/file`（`ChannelServer.kt`） |
| 5 | CLI `shell` / `send` 改为按指纹判配对，失败分 `not-paired` / `address-drift` / `unreachable` 三类 | `routing.py: resolve_target_async` |
| 6 | 手机自动化入口：`rdProbe` 支持 `devices` / `groups` / `qr` / `settings` / `sendfile`，另有 `-e peer` / `-e group` 开单聊群聊 | `MainActivity.kt`、`tests/phone_ui_screens.py` |
| 7 | Android 界面重做：设计令牌、会话列表、聊天页顶栏、对话框统一主题、空状态 | `MainActivity.kt`、`Theme.kt`、`Glass.kt` |
| 8 | 修复 GUI 设备列表把 Flix 与 RealDesk 合成一条（桌面端永远发不到 RealDesk） | `src/flixcli/desktop_api.py`、`config.py` |
| 9 | SQLite 等锁从 2 秒提到 15 秒（`SQLITE_TIMEOUT_S`），修掉并发下的 `database is locked` | `src/flixcli/config.py` |
| 10 | 对端运维脚本（只读）：`peer_inventory` / `peer_state` / `peer_what_runs` / `peer_identity` / `peer_shortcuts` / `desktop_api_probe`；安装辅助 `install_relaydesk` / `fix_shortcuts` | `scripts/` |

## 真机实证

**一、地址漂移自愈（桌面 + 安卓同一策略）**

真机日志原文（手机侧收到桌面 `/file` 上传时打的；来源地址从 Wi-Fi 网段变成回环/USB 侧，
手机先用 `ping_v2` 让来源自证指纹，通过后把该 fingerprint 的地址写回设备表再放行上传）：

```
address self-healed old=192.168.137.1 new=127.0.0.1 fp=4c4ca286-… port=8891
```

这一行由安卓 `ChannelServer.kt: healAddress` 打印（`Log.i("RD", ...)`）；桌面端同一策略在
`server.py: _heal_source_address`，输出形如 `[trust] address self-healed fp=… old=… new=… port=…`。
两条路径都是「先 `ping_v2` 自证，再写回 `persistence_devices.ip`，然后继续处理本次请求」。

**二、按指纹判配对（CLI）**

现场用例（写在 `routing.py: resolve_target_async` 的 docstring 里）：
`flix shell 127.0.0.1:18991 -- getprop ...` 报 `not-paired`，而该地址上的设备**是**已配对的，
只是库里存的是旧地址。现在的行为是：向目标地址发 `ping_v2`，指纹在配对表里 → 认定地址漂移，
写回新地址后继续执行；指纹不在配对表里才回 `not-paired`，地址不通回 `unreachable`。

覆盖这两条路径的用例：`tests/test_resolve_live.py`（6 个）、`tests/test_deliver_repair.py`（7 个）。
提交 `ca75e47` 的记录是「+9 用例（自愈/指纹不符/不可达/限流/端口回退）；全量 506 passed / 6 failed，
与 pristine HEAD 的 6 个环境红完全一致，0 新增回归」（数字取自该提交记录，本版发版前未复跑全量）。

**桌面基线**（本机实测，合并前的 v2.6.6 快照）：`pytest tests -q --ignore=tests/e2e.py`
= **497 passed / 6 failed**；6 条全是环境红——4 条 macOS-only 用例在 Windows 上跑、1 条 POSIX
`0600` 权限断言、1 条生产实例占 `127.0.0.1:8891` 导致 `ping_v2` 探测超窗。

## 已知限制（不藏着）

沿用 v2.6.6 的 8 条，本版没有一条已被完全修掉，故全部保留；另加 2 条本版新暴露的取舍：

1. **无 TLS**：令牌在 Wi-Fi 上明文。定位是可信内网工具。
2. **上游并发只有 5**（上游 LB 的配额）。网关默认按 5 排队，超出回 429 + `Retry-After`。
3. **上游 60 s 首包墙**：504 由上游 LB 产生，**不自动重试**（可能已受理，重试 = 重复计费）。
4. **HyperOS 禁止 adb 注入输入事件**：手机 UI 不能模拟点击。本版补了 `rdProbe` 的
   `devices`/`groups`/`qr`/`settings` 钩子与 `tests/phone_ui_screens.py` 截图，
   是「打开界面/截图」不再依赖点击，**不是**能模拟点击。
5. **Win11 没有 `wmic`**：查进程用 `Get-CimInstance`。
6. **设备端口随机器而变**：窗口启动 `serve` 时是 `8891 if 8891 空闲 else 18991`，所以
   「这台在 8891、那台在 18991」是正常的。本版发送/执行会按指纹解析并尝试兄弟端口，
   但日志里出现不同端口不是故障。
7. **`flix send` 不覆盖同名文件**：对端已有同名文件时落成 `name (1).ext`。发新版脚本可能
   仍是旧文件在跑——用唯一文件名或先删旧的。
8. **给对端用的 `.ps1` 要纯 ASCII**：PowerShell 5.1 把无 BOM 的 `.ps1` 当 ANSI 读，中文变乱码。
9. **APK 签名两条线并存**：CI 用仓库密钥 `ANDROID_DEBUG_KEYSTORE_B64` 还原固定密钥库，
   本机 gradle 用 `%USERPROFILE%\.android\debug.keystore`。两者包名相同、签名不同，所以
   Release 里的 APK 直接 `adb install -r` 到本机已装包会报 `INSTALL_FAILED_UPDATE_INCOMPATIBLE`。
   **本机构建可用**：`android\gradlew.bat assembleDebug` 出来的包与手机上现有调试包同签名，
   可原地覆盖；要换官方包就先 `adb uninstall com.relaydesk.app.debug` 再装（配对与设置需重做）。
10. **`autoPairLan` 是明确的信任取舍**：指纹是对方在 `/ping_v2` 里自报的，能证明的只是
    「那个地址上确实有机器自称该身份」，不是密码学身份。所以开关开着时，同一私有网段里
    任何主机都能与本机配对；公网地址永远不自动配对。要严格验证就关掉它，走 4 位配对码。

## 升级

- **桌面（自动）**：启动后 `update --check` → 后台下载并校验 sha256 → 点「重启并安装」才替换，
  按原参数重启，起不来自动回滚。
- **桌面（手动）**：下载对应包解压覆盖 `RelayDesk.exe`；数据目录 `%APPDATA%\flixcli` 不受影响。
  PyInstaller 产物不能按字节复现，判断「是不是同一个构建」看 `--version` 与验收，不要比 hash。
- **安卓**：APK 覆盖安装要求同签名 + versionCode 更大。2.7.0 的 versionCode 由构建脚本按
  `major*10000 + minor*100 + patch` 推导为 **20700**（`android/app/build.gradle.kts`）。签名说明见上面限制第 9 条。
- **对端**：两端不强制同版本；但手机界面自动化（`rdProbe` 新钩子）需要装本版 APK。

## 验收

发版前在本机跑这几条（本机 venv 已指向本仓源码，`import flixcli` → `F:\projects\flix-cli\src`）：

```powershell
# 1) 单测（已知 6 条环境红，见上面的桌面基线）
pytest tests -q --ignore=tests/e2e.py

# 2) 文档自检（改完文档必须全 0）
python scripts\check_doc_paths.py
python scripts\check_markdown.py
python scripts\check_doc_commands.py
python scripts\check_doc_env_vars.py

# 3) 网关功能验收 16 项（需活网关 + 令牌）
python tests/acceptance_lan_models.py

# 4) 手机界面截图（需 adb 在线，HyperOS 也可跑）
python tests/phone_ui_screens.py

# 5) 重新构建 APK（本机缓存已预热）
#    JAVA_HOME=E:\JAVA
android\gradlew.bat assembleDebug
```

注意：`tests/acceptance_lan_models.py` 会故意制造失败请求，**不要拿生产令牌打生产网关**
（会让 `/health` 的 failed/rejected 上涨）。
