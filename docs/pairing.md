# 配对（v2.8.0）

> 目标：**不需要人管配对码/密钥**。同一局域网里扫到就配上，并且必须能和官方
> Flix 客户端（`com.ifreedomer.flix`）互通。

## 一句话

配对只回答「我认识这台设备」。**它不代表允许对方执行命令 / 看屏幕 / 控制桌面** ——
那些是「能力授权」的事，必须在本机显式授予。

## 官方协议要点（真机实测，不是推测）

| 项 | 官方行为 | 对我们的影响 |
|---|---|---|
| 设备端口 | Android 端监听 **8892**（不是 8891） | 端口候选必须是 `8891 / 18991 / 8892` |
| 配对码 | **不校验** `verifyCode`（带错码 `9999` 仍回 `{0: success}`） | 零交互配对可做 |
| 密钥 / 签名 | 完全没有 | 强制密钥 = 永远连不上官方 |
| `GET /` | `404 Route not found` | 存活探测口径 |
| `/ping_v2` 响应 | body 是它自己 deviceModal **再包一层 JSON 字符串** | 解析要 `json.loads(json.loads(body))` |
| `/intent` 应答 | Dart map toString：`{0: success}` / `{301: pair Device Null}` | 逐字对齐 |

## 我们的行为

### 发现
- UDP 组播 `224.0.0.168:8891` 收 announce；对运行中的对端用 TCP 探
  `PROBE_PORTS = (8891, 18991, 8892)`（顺序有意义：自己的端口优先，官方放最后）。
- 发现后不立刻信任：`/ping_v2` 回来自称的 fingerprint 必须与 announce 一致。

### 配对（零交互）
- 收到 `askPairDevice` 且 `verifyDevice == 本机`、来源是**私有网段**（含 `127.0.0.1`，
  USB 回路用）→ 直接配对，回 `{0: success}`。
- 两个开关仍生效：`autoPairLan`（总开关）与 `autoConnect`（按设备），任一关闭即回到
  配对码 / 人工批准路径（回 `{301: pair Device Null}`）。
- **公网来源永不自动配对。**

### 命令行
```powershell
flix pair 192.168.1.20:8892 --auto     # 给目标，零码配对
flix pair --auto                        # 不给目标：扫局域网，挑第一个未配对候选
flix pair <ip> --code 1234              # 老流程（对端还是 v2.7.x 时用）
flix devices                            # 看结果
```

### 配对之后
| 能力 | 谁能用 |
|---|---|
| `message`（气泡 / 文件 / 剪贴板） | 配对即授予 |
| `exec`（rdShell、PTY） | 必须 `flix trust <fp> --allow exec` 或桌面「设备授权」 |
| `screen`（屏幕共享） | 同上，`--allow screen` |
| `control`（远程控制） | 同上，`--allow control`，可随时撤销（撤销即掐断进行中的会话） |

## 互通验证（需要真机）

```powershell
adb -s <serial> forward tcp:18892 tcp:8892    # 官方 Android 端
python tests/integration/official_interop.py  # 6/6
```

覆盖：`/ping_v2`、`/bubble`、`/intent` 剪贴板、`askPairDevice`（故意带错码）、
`/file` 气泡与上传。实测文件会真的落到 `/sdcard/Download/`（官方 `.flixdownload`
原子改名），反向发到桌面落到 `saveDir`。

## 已知取舍

- 同网段能伪造 fingerprint 的主机可以被配上 → 但它只有 `message` 级能力。
- 无 TLS：消息与令牌可被嗅探。要更强的身份，走二维码带外（`flix qrcode --link`）
  交换可选共享密钥，之后该 peer 的请求会验签。
