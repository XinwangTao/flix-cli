# RelayDesk v2.8.0 — 不要配对密钥，局域网自动配对，与官方 Flix 互通

> 用户决策：**别让人管密钥**。同一局域网里扫到就配上，并且必须能和官方 Flix 客户端通信。
> 这一版把 v2.7.1/v2.7.2 加上的「强制共享密钥」降级为**可选增强**，身份回到与官方一致的
> 「配对即身份」，安全边界交给**能力授权**。

## 一句话

配对不再需要任何码或密钥；局域网私有网段收到 `askPairDevice` 直接配上。
但**配对不等于授权**：`exec`（远程命令/PTY）、`screen`（屏幕共享）、`control`（远程控制）
仍必须在本机显式授予（`flix trust` / 桌面「设备授权」）。

## 为什么之前连不上官方

真机实测（`com.ifreedomer.flix` 2.0.7，小米 23116PN5BC）：

| 发现 | 说明 |
|---|---|
| 官方 Android 端设备端口是 **8892**，不是 8891 | 我们的端口候选只有 8891/18991，**永远连不到官方客户端**——这是互通失败的真正原因 |
| 官方**不校验配对码** | `askPairDevice` 带错码 `9999` 仍回 `{0: success}` |
| 官方没有共享密钥、没有签名头 | 强制密钥 = 永远连不上官方 |

## 本版行为

### 配对（零交互）
- 收到 `askPairDevice` 且 `verifyDevice == 本机`、来源是**私有网段**（含 `127.0.0.1`，USB 回路）
  → 直接配对成功，回 `{0: success}`（与官方逐字一致）
- 两个开关仍然生效：`autoPairLan` 与 `autoConnect`，任一关闭即回到配对码/人工批准路径
- 公网来源永不自动配对

### 身份与安全边界
- **基础通道**（气泡/文件/剪贴板/群同步）：配对 + 私有网段即可地址自愈并放行
- **特权通道**（rdShell / PTY / WebRTC）：地址漂移一律 `403 address-drift-needs-repair`，
  **不自愈**；有密钥时仍验签，**坏签名仍 403**（不因"没有签名"而降级）
- **能力分级不变**：配对只授予 `message`；`exec`/`screen`/`control` 默认拒绝
- 群成员指纹仍收紧：换了来源地址来问，只回群名与人数

> 已知取舍（写在这里，不藏着）：同网段能伪造 fingerprint 的机器可以被配对上，
> 但它只能收发消息/文件——执行命令、看屏幕、远程控制仍要你在本机点一下。

### 端口与发现
- 新增 `PROBE_PORTS = (8891, 18991, 8892)`，扫描/解析/候选链统一使用
- 发现即自动配对，带去重与指数退避（1s→2s→4s…上限 300s）

## 怎么验

```powershell
# 全量
pytest tests -q                     # 713 passed / 5 已知环境红

# 官方互通（需真机 + 官方 Flix 在前台）
adb -s c122c21c forward tcp:18892 tcp:8892
python tests/integration/official_interop.py
```

实测输出（4/4）：

```
[PASS] ping_v2                HTTP 200 "{\"alias\":\"Xiaomi 23116PN5BC\",…,\"port\":8892,\"version\":113}"
[PASS] bubble                 HTTP 200 received bubble
[PASS] intent clipboard       HTTP 200 {0: success}
[PASS] askPairDevice(错码)      HTTP 200 {0: success} —— 官方不校验配对码
```

官方 Flix 侧 logcat 证据：`_receiveBubble json===>{"type":0,"content":"INTEROP-VERIFY-…"}`。

## 升级注意

1. **旧配对无需重配**：v2.7.x 交换过密钥的 peer 仍会验签；没密钥的走新路径。
2. **要开除某台设备的执行权限**：`flix trust <fp> --revoke`。
3. 端口 8892 现在也在探测列表里；若你本机把 web 页放在 8892，扫描会多一次探测（无副作用）。
