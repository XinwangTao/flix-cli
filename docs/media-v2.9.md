# 远程会话 v2.9：指标、超时与清理

> 目标：屏幕共享 / 远程控制在**异常与边界**下可诊断、可清理，并把状态暴露给桌面 API
> 与 GUI。v2.8.1 的会话状态机只会「把 state 改成 closed」——会话仍留在注册表里，
> aiortc 的 `PeerConnection`、接收任务和看门狗都没有明确的归还点，出问题时只能靠
> 读代码猜。本版把这件事写成**契约**，并用测试锁住。

范围：`src/flixcli/media_session.py`、`media_transport.py`、`daemon_runtime.py`、
`desktop_api.py`、`gui.py`。不涉及 `server.py` / `cli.py` / `config.py` 的行为变更
（`server.py` 的 hangup 分支本来就调 `SessionManager.revoke(id, "peer hangup")`，
本版让这个调用真正完成资源归还）。

---

## 1. 字段契约

会话对象（`MediaSession.public()`）在既有字段之外新增下列字段。**规范名是
snake_case**；同时给出 camelCase 镜像（`framesSent` 等），方便沿用
`callId` / `createdAt` 风格的 JS 桌面端直接消费，两者始终同值。

| 字段 | 类型 | 初值 | 含义 |
|---|---|---|---|
| `frames_sent` | `int` | `0` | 本端采集并送出的帧数（`ScreenTrack.recv` 每帧 +1） |
| `frames_received` | `int` | `0` | 收到的远端视频帧数（`_receive_video` 每帧 +1） |
| `bytes_sent` | `int` | `0` | 送出帧的负载字节数之和 |
| `bytes_received` | `int` | `0` | 收到帧的负载字节数之和 |
| `last_error` | `str 或 None` | `None` | 机器可诊断的错误码（见下表）；正常关闭为 `None` |
| `started_at` | `int` | 会话创建时刻 | UTC epoch **毫秒**，由 `SessionManager.clock()` 决定 |
| `ended_at` | `int 或 None` | `None` | 进入终态的 epoch **毫秒**；进行中为 `None` |
| `last_frame_at` | `int 或 None` | `None` | 最近一帧的 epoch 毫秒（无帧则 `None`），排障用 |
| `live` | `bool` | `true` | 是否仍在活动注册表（等价于 state 非终态） |

保持不变的既有字段：`callId`、`initiator`、`receiver`、`requested`、`approved`、
`state`、`createdAt`、`expiresAt`、`reason`。

### 1.1 字节的口径（重要）

`bytes_*` 数的是**解码帧的 I420 负载**（`frame.planes[*].buffer_size` 之和，
退化时按 `width*height*3/2`），**不是** RTP 线上字节：aiortc 不暴露按会话聚合的
`bytesSent`，用近似值比不报更诚实，但**不要拿它当流量计**。想知道真实网络流量，
用系统计数器或 `pc.getStats()` 单独采样。

### 1.2 `last_error` 取值

| 值 | 产生点 | 人话（GUI） |
|---|---|---|
| `frame-timeout` | 看门狗 / `enforce()`：`connecting`/`active` 期间超过 `frame_timeout` 秒没有任何收发帧 | 超过设定时间没有收到画面（无帧超时），已自动断开 |
| `capability-revoked` | 授权表里不再有该能力（`handle_control` 或看门狗 `enforce()` 发现） | 本机已撤销这项能力授权，会话被立即掐断 |
| `peer-hangup` | `revoke(id, "peer hangup")`（server 的 hangup 信号） | 对端挂断了会话 |
| `request-failed` | `revoke(id, "…failed…")`（请求投递失败） | 请求没能送到对端（网络或端口不通） |
| `daemon-shutdown` | `await SessionManager.close()` | 本机服务退出，会话已关闭 |
| `denied` | `deny()` / `accept_denial()` | 请求被拒绝 |
| `expired` | `_purge()` 到期 | 会话超过有效期 |
| `media-failed` / `media-closed` / `media-disconnected` | aiortc `connectionstatechange` | 媒体链路失败 / 已关闭 / 断开 |

未知码在 GUI 里原样露出（`未知错误（<code>）`），不吞掉——排障优先。

---

## 2. 超时语义（无帧超时）

- 阈值：`SessionManager(frame_timeout=…)`，单位秒，**默认 15.0**（`DEFAULT_FRAME_TIMEOUT`）；
  `0` / `None` 关闭看门狗（纯信令单测、无媒体环境用）。
- 轮询：`frame_poll`，默认 `1.0` 秒（`FRAME_POLL_INTERVAL`），下限 0.01 秒。
- **起算点**：会话进入 `connecting`（offer/answer 建立）时记 `media_started_at`；
  之后任一方向的帧都会刷新 `last_frame_at`。判定基线是
  `last_frame_at or media_started_at or created_at`。
- **只在** `connecting` / `active` 两个状态判定。`pending`（还没批准）和 `approved`
  （已批准但还没开始建链）不计时——用户可能正在批准面板上犹豫。
- 触发动作：与 `revoke` 完全相同的一次终态迁移（清 token、出活动注册表、取消任务、
  关闭传输层句柄），`last_error="frame-timeout"`，`reason` 写明阈值秒数。
- 看门狗任务挂在 `SessionManager._tasks[callId]` 下，会话结束/管理器关闭时被取消，
  不会留 pending task。
- `SessionManager.enforce(call_id=None)` 是**同步**的判定入口：测试和
  `tests/integration/media_loopback.py` 用假时钟驱动它，得到确定性结果；看门狗只是
  「每隔 `frame_poll` 秒调一次 `enforce()`」。

---

## 3. 清理矩阵

四个入口，同一套收尾（`SessionManager._end`）：

| 路径 | 触发 | 状态 | `last_error` | 会话出活动注册表 | 任务取消 | 传输层句柄 |
|---|---|---|---|---|---|---|
| ① 对端 hangup | `revoke(id, "peer hangup")` / `await hangup(id)` | `closed` | `peer-hangup` | ✅ `live` | ✅ 接收任务 + 看门狗 | ✅ `PeerMedia.close()`（幂等） |
| ② 无帧超时 | 看门狗 / `enforce()` 超过 `frame_timeout` | `closed` | `frame-timeout` | ✅ `live` | ✅ | ✅ |
| ③ 能力中途撤销 | `handle_control` 或 `enforce()` 发现授权表缺能力 | `closed` | `capability-revoked` | ✅ `live` | ✅ | ✅（403 语义不变：`capability-not-granted`） |
| ④ daemon 退出 | `await SessionManager.close()`（`daemon_runtime` 的 `finally`） | `closed` | `daemon-shutdown` | ✅ 且 `live`/`media`/`_tasks`/`sessions` 全清空 | ✅ 全部 | ✅ 全部 + `MediaRuntime.close()` |

每一行都断言：

- `call_id not in manager.live`（活动注册表移除）；
- `manager.sessions[call_id].state` 为终态、`token == ""`、`ended_at` 为 int；
- `manager.media == {}`（句柄归还）、伪 transport 的 `close` 只调一次、
  它的内部任务 `cancelled()` 为真；
- `manager._tasks` 里没有该会话的残留任务；
- 注入的 event loop 异常处理器**没有**收到 `Task was destroyed but it is pending`
  / `Task exception was never retrieved`；`RuntimeWarning: coroutine … was never awaited`
  也不允许出现；
- 清理后 `asyncio.all_tasks()` 只剩当前任务。

### 3.1 两个注册表

| 属性 | 内容 | 用途 |
|---|---|---|
| `manager.live` | 只放**非终态**会话；终态即移除 | 「清理是否完成」的判定点；看门狗只看这里 |
| `manager.sessions` | 全部会话 + 终态历史（最多 `MAX_HISTORY = 50` 条终态） | 桌面 API / GUI 展示「为什么断了」 |

`revoke()` 幂等：重复调用不重发事件、不覆盖 `ended_at` / `last_error`。
`close()` 之后 `request()` 抛 `SessionError("manager-closed")`。

---

## 4. 桌面 API

| 路由 | 语义 |
|---|---|
| `GET /api/media/sessions` | `{"ok": true, "sessions": [<会话契约字段…>], "audit": [<最近 50 条事件>]}`；活动会话在前，随后是终态历史 |
| `GET /api/media/sessions/<callId>` | `{"ok": true, "session": <契约字段…>}`；**刚结束的会话仍可查**，方便事后定位；未知 callId → `404 {"ok": false, "error": "no-session"}` |
| 无 `media_manager` 时 | 两条都回 `503 {"ok": false, "error": "media-disabled"}` |

鉴权/路由沿用既有 `desktop_api` 风格：只监听 `127.0.0.1`，`_localhost_guard`
中间件要求 loopback `Host`、拒绝外来 `Origin`，GET 无需 `Content-Type`。

`audit` 条目新增 `lastError` / `framesSent` / `framesReceived`，事件流
（`/api/events`）里的 `mediaSessionChanged` payload 直接带会话契约字段。

## 5. GUI（PySide6 控制台）

- 会话列表每行第二行显示 `media_metrics_text()`（`已发送 N 帧 / x MB · 已接收 …`）
  与 `media_error_text()`（人话）。
- 选中会话后 `remote_status` 同样显示指标 + `last_error` 的人话；未知码原样露出。
- 设置页的「活动媒体会话」只数 `live` 的会话（终态历史不再算进去）。
- `QT_QPA_PLATFORM=offscreen` 下由 `tests/test_gui_remote.py` 覆盖：纯函数文案、
  列表行、状态行、失败会话的 `frame-timeout` / `capability-revoked` 文案。

---

## 6. aiortc 缺失时的降级

`media_transport` 对 `av` / `mss` / `numpy` / `aiortc` 做**软导入**：

- `available()` 为 `False`，模块仍可 import，会话状态机、指标、桌面 API、GUI
  全部照常工作；
- `MediaRuntime.create()` / `PeerMedia()` 抛
  `SessionError("media-unavailable", "<原始 ImportError>")`（桌面 API 映射 400，
  CLI 打印同一句话），**不会**往 `manager.media` 里塞半成品；
- 因此缺依赖时仍然能：看到会话、看到批准/拒绝、看到 `last_error`、按上面四条路径
  清理。只是没有画面；
- 装了 extra 之后同一套断言在真 `PeerConnection` 上重跑
  （`--with-media`，见下）。

> 本机（2026-12-10）`aiortc` 未安装：`tests/test_media_http.py::MediaHttpTests` 与
> `tests/test_media_transport.py::MediaTransportTests` 走 `skipUnless(available())`，
> 其余清理/指标/API/GUI 用例正常执行。

---

## 7. 验收命令

```powershell
# 1) 本任务四个文件的定向回归（约 10–15s）
cd relaydesk\flix-cli
$env:PYTHONPATH="src"; $env:QT_QPA_PLATFORM="offscreen"
python -m pytest tests/test_media_session.py tests/test_media_transport.py `
                 tests/test_media_http.py tests/test_gui_remote.py -q

# 2) 全量回归（基线 7 项环境红不计：test_autoupdate_macos 4 / test_console_sink 1 /
#    test_scan_connect 2）
$env:PYTHONPATH="src"; $env:QT_QPA_PLATFORM="offscreen"
python -m pytest tests -q --ignore=tests/e2e.py

# 3) 四路清理的进程内验收（伪 transport，无需 aiortc；6/6 PASS）
python tests/integration/media_loopback.py

# 4) 真 aiortc 回环（可选，需要 [media] extra + 本机屏幕）
python tests/integration/media_loopback.py --with-media
```

2026-12-10 实测（本机，aiortc 缺失）：

```
tests/test_media_session.py   22 passed
tests/test_media_transport.py  7 passed, 1 skipped   (真 aiortc 回环)
tests/test_media_http.py       4 passed, 1 skipped   (同上)
tests/test_gui_remote.py      11 passed
tests/integration/media_loopback.py   6/6 PASS
```
