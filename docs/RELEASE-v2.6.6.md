# RelayDesk v2.6.6 — 局域网模型共享加固

> 这一版只做一件事：把「手机用本机 cc-switch 的模型」从能跑变成**可靠、可诊断、可自愈**。
> 全部改动都来自 2026-11-25 的真机联调（Android 手机 + 两台 Windows 工作站）。

## 一句话

手机填一个局域网地址 + 令牌，就能用本机 cc-switch 里的模型；模型名、路由、并发、超时、
诊断全部自动收敛，出问题一条命令说清楚。

## 协议

- **Anthropic Messages**（`POST /v1/messages`）—— 原生支持。
- **OpenAI 兼容**（`POST /v1/chat/completions`）—— 大多数手机 LLM 客户端只支持这个。
  非流式 + SSE 流式（`chat.completion.chunk` + `[DONE]`）、`stream_options.include_usage`、
  **工具调用**（`tools` / `tool_choice` ↔ `tool_use` / `tool_result`，含流式 arguments 分片）。
- **级联中继**：没有 VPN / 没有 cc-switch 的机器可以把网关上游指向有 VPN 的那台，
  由它用它的 VPN 转发；`--upstream-token` 保证第二跳鉴权通过，客户端令牌不下发。

## 修掉的真问题（都有真机证据）

| # | 问题 | 后果 |
|---|---|---|
| 1 | `/v1/models` 没补 `anthropic-version` | cc-switch 返回 220 KB Codex 目录，手机读不出模型 |
| 2 | 短名/旧别名被**静默兜底** | 问 `glm-5.3-flash` 实际回 `dsv41` |
| 3 | 坏路由不熔断 | 手机白等 180 s |
| 4 | 大 body 用总超时 | 33 MB 上传 30 s 报 408 而不是 413 |
| 5 | 自检页给错地址 + 中文网卡名乱码 | 手机复制到死地址 |
| 6 | 流式只回思考内容 | OpenAI 客户端显示空白 |
| 7 | 未知模型名透传 | 被兜底成别的模型 |
| 8 | 错令牌可无限猜 | 已按来源限流（10 次/60 s 锁 30 s） |
| 9 | cc-switch 自动更新窗口 | 偶发 502，已同路由重试一次 |
| 10 | 冷启动 `/health` 显示 0 模型 | 已预热 + 每 90 s 复探 |
| 11 | JSON 不带 charset | PowerShell 客户端中文乱码 |
| 12 | 路由熔断被上游 5xx 喂死 | 全线 503 达 10 分钟 |
| 13 | 模型目录缓存被过滤结果覆盖 | 缓存越用越小，模型永久消失 |
| 14 | `active` 计数漂移 | 卡在 1 不归零 |
| 15 | OpenAI 成功路径没写 `status` | 诊断里 `status=0`，分不清成败 |
| 16 | rdShell 并发只有 4 / PTY 只有 1 | 局域网 SSH 无法并发 |

## 关键实测数据

- **模型列表自动收敛**：39 个里 28 个属于已死中继 → 自动收敛为 **11 个可用**并保持稳定。
- **网关开销**：配对测量（交替直连/经网关各 4 次）直连 3198 ms vs 经网关 3240 ms →
  **仅 +41 ms**。慢在上游免费额度（1.5–27 s 波动），不是网关。
- **rdShell 并发**：24 路并发 exec 24/24 成功（4.3 s、0 拒绝）；8 路并发 PTY 8/8。
- **长稳**：30 分钟 30 样本，模型数 11–11、active 峰值 0、新增失败 0。
- **手机真机端到端**：`models(11)` + `补全成功 | glm-5.3-flash · 21.6s | 「通了」`。

## 新增命令

```
flix models status     # 一行健康摘要 + 地址（带网卡名）+ 最近请求的路由/耗时
flix models list       # 实时模型短名与完整 id（默认隐藏死路由）
flix models doctor     # 一条命令体检整链 + 手机端可照抄的配置
flix models doctor --watch 600 [--interval 30]   # 持续观测并给漂移结论
```

## 新增脚本

- `scripts/setup_lan_model_source.ps1` — 一键把本机变成级联中继（支持 `-DryRun`）。
- `scripts/check_lan_model_source.ps1` — 从任意局域网机器只读验证模型源。
- `scripts/peer_apply_update.ps1` + `peer_launch.ps1` — 对端换包（走计划任务，避免被回收）。
- `scripts/peer_install_autostart.ps1` — 开机自启 + 看门狗（每 5 分钟，识别「进程在但网关不响应」）。

## 已知限制（写进文档，不藏着）

1. **无 TLS**：令牌在 Wi-Fi 上明文。定位是可信内网工具。
2. **上游并发只有 5**（`claude.jlcops.com` 的 `Limit: 5 concurrent requests, queue: 15`）。
   网关默认 `upstream_concurrency=5` 排队，超出回 429 + `Retry-After`。
3. **上游 60 s 首包墙**：504 是上游 LB（`Server: volcalb`）产生的，**不自动重试**
   （可能已受理，重试=重复计费）。
4. **HyperOS 禁止 adb 注入输入事件**：手机 UI 无法自动化点击，改用 `rdProbe` 深链。
5. **Win11 没有 `wmic`**：查进程用 `Get-CimInstance`。
6. **设备端口随机器而变**：窗口启动 `serve` 时是 `8891 if 8891 空闲 else 18991`。
   所以「这台机器在 8891、那台在 18991」是正常的。`flix shell` 现在会自动再试
   另一个候选端口并提示实际用的那个；`flix shell <ip>`（不写端口）走默认 8891。

## 升级

自动更新：启动后 `update --check` → 后台 `--dry-run` 下载校验 → 「重启并安装」→
停进程、换 exe、按原参数重启、健康检查，失败回滚。
手动：下载对应包解压覆盖 `RelayDesk.exe`（数据目录 `%APPDATA%\flixcli` 不受影响）。
