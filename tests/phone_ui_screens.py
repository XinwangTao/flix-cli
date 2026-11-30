"""把手机端各界面截成图 —— 一条命令，不依赖屏幕点击。

背景：这台 OPPO（HyperOS）经常拒绝 adb 注入输入事件（INJECT_EVENTS），
`input tap` 时灵时不灵，所以「切到群聊页」「打开二维码」这类纯视觉状态
以前只能靠人点。App 里早就有一个自动化入口 `-e rdProbe <name>`（原本用于
模型网关自查），本轮补上了界面相关的几个：

    rdProbe=devices    设备列表
    rdProbe=groups     群聊列表
    rdProbe=qr         二维码配对对话框
    rdProbe=settings   设置页

另外 `-e peer <指纹>` 可直接打开单聊、`-e group <gid>` 打开群聊。

用法：
    python tests/phone_ui_screens.py                # 全部
    python tests/phone_ui_screens.py --only qr      # 只截一张
    python tests/phone_ui_screens.py --serial 192.168.1.5:5555

产物写到 `<repo>/.ui-shots/<probe>.png`，并在终端打印每张的字节数。
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / ".ui-shots"
PKG = "com.relaydesk.app.debug"
ACTIVITY = f"{PKG}/com.relaydesk.app.MainActivity"

# probe 名 -> 说明。peer/group 不是 probe，是另一种 extra，单独处理。
PROBES = {
    "devices": "设备列表",
    "groups": "群聊列表",
    "qr": "二维码配对对话框",
    "settings": "设置页",
}


def adb(serial: str, *args: str, timeout: int = 60) -> subprocess.CompletedProcess:
    cmd = ["adb"]
    if serial:
        cmd += ["-s", serial]
    cmd += list(args)
    return subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)


def pick_serial(explicit: str) -> str:
    if explicit:
        return explicit
    out = adb("", "devices").stdout or ""
    # USB 直连的序列号既没有 `adb-` 前缀也没有冒号（如 c122c21c），以前只认无线
    # 设备，于是插着 USB 也报「没有可用的 adb 设备」。先排除已知的冒牌设备
    # （同网段开着 adbd 的 qcm6490 开发板），再取第一个在线设备。
    fake = ("192.168.50.", "192.168.137.219:")
    online = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device" and parts[0] != "List":
            online.append(parts[0])
    for serial in online:
        if serial.startswith("adb-"):
            continue
        if any(serial.startswith(prefix) for prefix in fake):
            continue
        return serial
    for serial in online:
        if serial.startswith("adb-"):
            return serial
    return ""


def shoot(serial: str, name: str, extra: list[str]) -> int:
    adb(serial, "shell", "am", "force-stop", PKG)
    adb(serial, "shell", "am", "start", "-n", ACTIVITY, *extra)
    time.sleep(5)
    remote = f"/sdcard/{name}.png"
    adb(serial, "shell", "screencap", "-p", remote)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    local = OUT_DIR / f"{name}.png"
    res = adb(serial, "pull", remote, str(local))
    adb(serial, "shell", "rm", "-f", remote)
    if not local.exists():
        print(f"  {name:<12} 失败: {(res.stderr or '').strip()[:80]}")
        return 1
    print(f"  {name:<12} {local.stat().st_size:>8} 字节  {local}")
    return 0


def sendfile(serial: str, peer_fp: str) -> int:
    """让手机发一个探针文件给指定指纹，再在这台机器上确认文件真的到了。

    文件选择器没法脚本驱动，所以走 `rdProbe sendfile` —— 它用与界面相同的
    Wire.fileBubble + uploadFile 路径，只是文件由 App 自己生成。
    """
    began = time.time()
    adb(serial, "shell", "am", "force-stop", PKG)
    adb(serial, "shell", "am", "start", "-n", ACTIVITY,
        "-e", "rdProbe", "sendfile", "-e", "peer", peer_fp)
    time.sleep(10)
    log = adb(serial, "logcat", "-d", "-s", "RelayDeskProbe").stdout or ""
    lines = [ln for ln in log.splitlines() if "sendfile" in ln]
    for ln in lines[-3:]:
        print("  " + ln.strip())

    # 官方 Flix 与 RelayDesk 的保存位置不同，两边都看。
    roots = [Path.home() / "Downloads",
             Path(r"D:\Users\陶鑫旺\Downloads")]
    found = []
    for root in roots:
        if not root.exists():
            continue
        for f in root.glob("probe-*.txt"):
            if f.stat().st_mtime >= began - 5:
                found.append(f)
    if found:
        for f in found:
            print(f"  ✅ 已到达: {f} ({f.stat().st_size} 字节)")
        return 0
    print("  ❌ 10 秒内没在预期目录看到文件（看上面的 logcat 判断是发送失败还是保存到别处）")
    return 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--serial", default="")
    ap.add_argument("--only", default="", help="只截某一个 probe")
    ap.add_argument("--sendfile", default="",
                    help="让手机给这个指纹发一个探针文件，并确认落地")
    args = ap.parse_args()

    serial = pick_serial(args.serial)
    if not serial:
        print("没有可用的 adb 设备（先 adb connect 或插 USB）")
        return 2
    print(f"设备: {serial}")

    if args.sendfile:
        print(f"手机 -> {args.sendfile[:8]} 文件传输")
        return sendfile(serial, args.sendfile)

    print(f"输出: {OUT_DIR}")
    probes = {args.only: PROBES.get(args.only, "")} if args.only else PROBES
    failures = 0
    for name in probes:
        failures += shoot(serial, name, ["-e", "rdProbe", name])

    print()
    if failures:
        print(f"{failures} 张失败")
        return 1
    print(f"{len(probes)}/{len(probes)} 张已保存")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
