# RelayDesk v2.7.2 — 配对不再等于授权

> 第二轮红队审查（`docs/adversarial-review-v2.7.1.md`）在 v2.7.1 上攻破：**持有合法共享密钥即可远程执行命令**，
> 而 `autoPairLan` 默认开 —— 等于"同网段零交互即可 RCE"。本版把「身份」与「能力」拆开。

## 一句话

**配对是"我认识这台设备"，不是"我允许它执行命令 / 看我的屏幕"。**
`exec`（远程命令/PTY）、`screen`（屏幕共享）、`control`（远程控制）必须在本机**显式授予**，默认一律拒绝。

## 修掉的洞（都有 PoC）

| # | 问题 | 改前实测 | 改后实测 |
|---|---|---|---|
| 1 | 持有合法密钥 → `rdShell` 执行命令 | `HTTP 200 {"exit":0,"stdout":"LEAD-VERIFY"}` | `403 capability-not-granted: exec` |
| 2 | 同上 → 申请屏幕共享 + 远程控制 | `200`，`requested:["control","view"]` | 未授予 `control` 时 403 |
| 3 | `/webrtc/v1/session` 的 request 只比来源 IP | 占住受害者旧 IP 即可免签冒名，连发 20 次全 200（DoS） | 必须验签；未验签来源只显示「未知设备（来源 ip）」 |
| 4 | 重放防护是全局 LRU | 灌 20050 条即可挤掉别人的 nonce → 300s 内重放 | 改 per-peer 分桶 + 时间高水位，互不影响 |
| 5 | 密钥经明文 HTTP 响应体下发 | `{0: success, rdSecret: <64hex>}` | 「谁生成谁保存」，响应体恒 `{0: success}`；二维码走带外强来源 |
| 6 | `/web` 4 位 PIN | **4.9 秒**爆破完（10000 种） | 6 位 + 会话 cookie（不进 URL）+ 单 IP 5 次锁 5 分钟 + 全局 20 次/分钟 |
| 7 | `/group/v1/command` 无鉴权 | 4 位群号枚举，拿到全部成员 fingerprint | 未验签只回群名与人数，**不吐指纹** |

## 设计变化

- **能力分级**：`message`（气泡/文件/剪贴板，默认授予，保持易用）、`exec`、`screen`、`control`。
  升级**不隐式授权**任何特权 —— 宁可让用户点一次，也不静默放权。
- **身份 → 能力 → 执行** 三段分离：验签只回答"你是谁"，能力表回答"你能做什么"。
- **UI 不得展示未验证身份**：未验签来源写「未知设备（来源 ip）」，不采用请求体里的 `from`。
- **密钥来源即信任等级**：二维码（`qr_secret`，带外）= 强；HTTP 明文交换 = 弱，`flix doctor` 分开统计。

## 新增命令

```
flix trust <fp|ip[:port]> --allow exec,screen,control   # 授予
flix trust <fp|ip[:port]> --revoke                      # 撤销全部特权
flix trust --list                                       # 看谁有什么能力
flix qrcode --link                                      # 打印带密钥的配对链接（强来源）
```

## 验收

```
pytest tests -q                        # 660 passed / 6 已知环境红
python tests/verify_all.py             # 17 步自检
python .tmp/lead-verify-grants.py      # 403 → 授权 → 执行 → 撤销 → 403
```

## 已知限制

1. **无 TLS**：签名保证请求完整与来源，不能防嗅探；弱来源密钥建议重新用二维码配对。
2. **旧配对不会自动升级**：需重新配对一次才交换密钥；旧配对仍可用 `message` 通道。
3. **GUI 授权入口**：本版只有 CLI（`flix trust`），GUI 待补。
4. **Android 侧**：新配对会在 Android 改造前落成 legacy（无密钥）；已配对密钥不受影响。
