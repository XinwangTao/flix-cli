# RelayDesk v2.9.0 — 和官方 Flix 桌面端真正通，远程会话能看懂也能收干净

> 这一版没有新花样，只补两件一直悬着的事：
> **① 官方 Flix 桌面端（Windows 2.4.0+127）双向互通的硬伤**；
> **② 屏幕共享 / 远程控制出异常时，状态可读、资源可还。**
> 所有结论都有本机实测证据，写在 `docs/interop-v2.9.md`、`docs/media-v2.9.md`、`docs/audit-v2.9.md`。

## 一句话

文件能发过去了、群里能解析了、官方桌面端发来的第一条消息不再凭空消失；
远程会话断在哪儿、卡在哪儿，桌面端直接看得见。

## 1. 官方互通：三个「必然失败」被关掉

| 症状 | 根因 | 现在 |
|---|---|---|
| 发文件给官方桌面端必然 404 | 官方这版 `meta.resourceId ≠ bubble.id`，而我们只按 `resourceId` 查 | 按 `bubble.id` 或 `resourceId` 任一命中即可；实测文件真实落盘、sha256 逐字节一致 |
| 官方「加入群组」解析失败 | 群号不存在时我们回 404，官方回 200 `{"groups":[]}` | 改为官方逐字信封；命中时也只给群名+人数（未验签不吐成员指纹） |
| 官方发来的第一条消息消失 | 官方桌面端没有「接受配对」入口，我们 403 丢弃，官方 UI 却显示「已发送」 | 同址已登记的来源：文本落库 + 标 `unverified` + 回 200 + 仍发配对提示；桌面端有明确徽标 |

另外补齐了官方契约里的 `/heartbeat`、`cancelReceive`、`/dir_manifest`（**部分**：只有「缺参数」逐字对齐，
`share_id` 的返回形状未验证，README 与文档都不宣称支持），Desktop API 也只做加法
（`/api/devices` 补 `id/deviceType/online/paired`、兼容 `deviceId`、`OPTIONS` 回 204 + 回环 CORS）。

`flix ping` 现在用**本机真实设备端口**自报（旧实现恒写 8891，官方会把消息发回它自己）。

## 2. 远程会话：断在哪里，看得见

会话对象新增 7 个字段（`frames_sent/frames_received/bytes_sent/bytes_received/last_error/
started_at/ended_at`，另有 camelCase 镜像），桌面 API 新增
`GET /api/media/sessions` 与 `/api/media/sessions/<callId>`，界面把 `last_error` 翻成人话。

四条异常路径各有明确的归还点，并且**每一条都有测试断言**（出活动注册表、任务取消、句柄只关一次、
无 pending-task 泄漏）：

1. 对端 hangup
2. 无帧超时（默认 15 s，可配，0 关闭）→ 自动结束并写 `last_error=frame-timeout`
3. 能力中途撤销 → 会话立刻掐断，403 语义不变
4. daemon 退出 / 会话管理器关闭 → 全部清空

> `bytes_*` 是**解码帧负载**字节，不是 RTP 线上字节，别当流量计用（文档里写明了）。

## 2.1 顺带修掉一个会卡死界面的坑

设置页要列「本机可访问地址」，会调 `ipconfig`。旧写法
`subprocess.run(..., capture_output=True, timeout=5)` 在 Windows 上超时之后仍会
**不带超时**地把管道读干净——管道被别的进程占着时，调用线程永久阻塞。
本机实测：GUI 启动链卡在 `ipconfig` 上 25 分钟，pytest 的 `test_gui_adaptive` 直接挂死。

现在所有这类采集（`ipconfig`/`netstat`/`lsof`/`tasklist`/`taskkill`）统一走
`flixcli.procutil`：stdout 落临时文件（没有管道可读）+ 硬超时 + kill 后短回收；
`ipconfig` 采集失败还会进入 60 秒冷却，避免设置页每切一次就再卡一次。

## 3. 安全：一个必须让人看见的坑

`--no-announce` 在 v2.8.1 只跳过了「主动发 announce」——**监听 UDP 8891、自动配对、
每 60 s 扫 /24 全都还在**。本机实测后果：一个只想做隔离实验的实例收到真实局域网 announce、
自动配对了对端、并把本机剪贴板外发了一次。

现在：

- `--no-announce` = 不发 / 不收 / 不自动配对 / 不扫网段；
- `--listen-announce` = 只收不发（需要「只看不发」的场景）；
- **默认行为一个字没改**（`autoPairLan` / `autoConnect` 仍为 True），入站服务照常可达，
  手动 `flix pair` / `flix ping` 照样能用。

隔离实验的正确姿势（照抄）：

```powershell
$env:APPDATA="$env:TEMP\rd-iso"; mkdir $env:APPDATA
python -m flixcli.cli serve --device-port 28991 --api-port 28998 `
  --no-announce --no-clip-sync --multicast-if 203.0.113.77
```

另外，未配对信息的「读侧降级」边界也钉死了：**只看「没带签名头」的请求**，
带了签名但验不过（坏签名/过期/重放）一律 403，绝不因为这条降级绕过签名层。

## 4. 已知边界（诚实清单）

| 项 | 原因 | 状态 |
|---|---|---|
| 官方建群 | 需官方 MAX 订阅（本机 `vipRemainingDays=-23`） | 不支持；我们只做本地建群 + 解析/加入已有群 |
| 自动配对官方客户端 | 需真机确认：3 次 `askPairDevice`（含正确码）后官方 `pair_devices` 无新增 | 不支持自动配对；需有人在官方 UI 上点「允许」 |
| 未配对下的文件 / 剪贴板 / 远程 | 官方桌面端没有配对码入口 | 不支持；文本已按上面处理，其余仍需配对 |
| `dir_manifest` 响应形状 | 只有「缺参数」逐字证据 | 部分实现，不宣称支持 |
| 真实两台 Windows 的持续视频帧 / 音频 | 本机缺 `aiortc`，回环只能 skip | 未验证；装了 `[media]` 后 `python tests/integration/media_loopback.py --with-media` |
| 组播发现（issue #4） | 多宿主选卡会选到对端不在的网段（`default_iface_ip()`） | 仍存在；有广播/扫描兜底，根治项留下一轮 |

## 5. 怎么验

```powershell
cd relaydesk\flix-cli
$env:PYTHONPATH="src"; $env:QT_QPA_PLATFORM="offscreen"

# 全量（本机 2026-12-11 最后一次：800 passed / 3 failed / 12 skipped，
# 3 条失败均为本机终端防护 ztsm 导致的进程创建超时，见 docs/audit-v2.9.md §8）
python -m pytest tests -q --ignore=tests/e2e.py

# 官方互通（需官方 Flix 桌面端在跑；不在跑会打印 [ENV] 并 exit 3，不是回归）
python tests/integration/official_desktop_interop.py     # 22 项 22 PASS
python tests/integration/official_desktop_probe.py       # 只读探测矩阵

# 远程会话四条清理路径（进程内，不需要真媒体栈）
python tests/integration/media_loopback.py               # 6/6 PASS

# 仓库自检
python scripts/check_markdown.py; python scripts/check_secrets.py; python scripts/check_checkers.py
```

## 5.1 Windows 打包版自测（本机 2026-12-14 实测）

```powershell
python -m PyInstaller RelayDesk.spec --noconfirm     # 产物 dist\RelayDesk.exe（lite，54.1 MB）
```

自测结果（隔离 APPDATA + 端口 28991/28998 + `--no-announce --no-clip-sync`）：

```
flix self                      -> rc=0，打印 fingerprint / alias / appDir
flix serve                     -> 8.2s 起来，/api/self 200
/api/devices                   -> []            （隔离模式未发现任何设备，符合预期）
/api/media/sessions            -> {"ok":true,"sessions":[],"audit":[]}   （v2.9 新路由）
/api/overview                  -> version "2.9.0"，build "1796985065:54090925"
/api/settings                  -> 200
```

> ⚠️ 本机踩到的坑（值得写下来）：把 exe 放在**仓库目录**（`Documents\...\dist\`）里运行时，
> 一启动就返回 `-1`（PyInstaller bootloader 层失败，无事件日志、无异常框）；同一份文件
> 复制到 `%LOCALAPPDATA%\RelayDesk29\` 或 `C:\rd29test\` 后**完全正常**（rc=0）。
> 这是终端防护对「文档目录下的新可执行文件」的拦截，**不是构建缺陷**。
> 所以本机自测一律先把 exe 复制到 `%LOCALAPPDATA%\<名字>\` 再跑。

## 6. 升级注意

1. **不需要重配**：旧配对、旧密钥、旧数据目录都照旧；本版没有 schema 迁移
   （`trust` 是读侧派生，不落库）。
2. 如果你有脚本/计划任务用 `--no-announce` 做「只是不广播」的事，**现在它连收和扫都关了**；
   需要旧行为请改用 `--no-announce --listen-announce`。
3. 隔离实例务必加 `--no-clip-sync`，否则已配对的设备仍会收到你的剪贴板（程序会打印告警）。
