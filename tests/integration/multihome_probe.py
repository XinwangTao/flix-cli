"""多宿主选卡实测探针：只读，不发 announce、不配对、不留设备表条目。

用法::

    python tests/integration/multihome_probe.py
    python tests/integration/multihome_probe.py --timeout 3 --target 127.0.0.1

打印每块网卡的 ``(name, ip, 是否默认路由, 是否虚拟, 被选中?)``，然后向
``224.0.0.168:8891`` 发一个 **探测包**（载荷自带 ``readonly`` 标记，不是
announce），并短暂等待回复。探测本身不改变任何状态：不做配对、不写设备表。

退出码：

* ``0``  探测完成且有回复；
* ``77`` SKIP —— 无对端 / 环境不具备（组播被防火墙吞掉是常态，**不是失败**）；
* ``2``  目标不是回环 / 本机网卡 / 组播地址，安全拒绝；
* ``1``  真失败（枚举或探测抛了非预期异常）。
"""

from __future__ import annotations

import argparse
import ipaddress
import socket
import sys
import time
from pathlib import Path

# 从仓库里直接跑，不需要 pip install 过
_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import flixcli  # noqa: E402  - 必须先补 sys.path

# 网卡名是中文时，cp936 控制台会把「以太网」打成乱码；固定 UTF-8 输出。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    except (AttributeError, ValueError):  # pragma: no cover - 非 TextIO
        pass

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_UNSAFE = 2
EXIT_SKIP = 77

# 载荷刻意不是 announce：对端即使解析也会当成未知包丢弃。
PROBE_PAYLOAD = b'{"probe":"multihome-iface","readonly":true,"announce":false}'


def _interfaces() -> list[dict[str, object]]:
    """当前网卡快照（只读）。"""
    gateways = flixcli._gateway_ifindexes()
    virtual_ips = {ip for ip, _name in flixcli.virtual_interfaces()}
    names = flixcli._win_adapter_names()
    rows = []
    for ip, mask, idx in flixcli._iface_rows():
        rows.append({
            "name": names.get(idx, "") if idx is not None else "",
            "ip": ip,
            "mask": mask or "",
            "ifindex": idx,
            "default": idx in gateways if idx is not None else False,
            "virtual": ip in virtual_ips,
        })
    return rows


def _print_table(rows: list[dict[str, object]], chosen: str) -> None:
    print(f"{'adapter':38} {'ip':16} {'mask':16} {'default':7} "
          f"{'virtual':7} chosen")
    print("-" * 96)
    for row in rows:
        name = str(row["name"]) or "(unnamed)"
        print(f"{name[:38]:38} {str(row['ip']):16} {str(row['mask']):16} "
              f"{'yes' if row['default'] else 'no':7} "
              f"{'yes' if row['virtual'] else 'no':7} "
              f"{'<==' if row['ip'] == chosen else ''}")
    print(f"\nselected: {chosen or '(none)'}")


def _target_is_safe(target: str, local_ips: set[str]) -> bool:
    """只放行回环、本机网卡地址和组播地址。"""
    if target in ("127.0.0.1", "::1") or target in local_ips:
        return True
    try:
        return ipaddress.ip_address(target).is_multicast
    except ValueError:
        return False


def _probe(group: str, port: int, iface_ip: str,
           timeout: float) -> tuple[bool, str]:
    """发一次探测包并等回复；返回 ``(是否有回复, 说明)``。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    joined = False
    try:
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((iface_ip, 0))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                            socket.inet_aton(iface_ip))
        except OSError as exc:
            return False, f"socket setup failed (environment): {exc}"
        try:
            # 加入组播组只是为了能看见回包；这是一次只读 membership。
            sock.setsockopt(
                socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                socket.inet_aton(group) + socket.inet_aton(iface_ip))
            joined = True
        except OSError as exc:
            print(f"  (join skipped: {exc})")
        try:
            sock.sendto(PROBE_PAYLOAD, (group, port))
        except OSError as exc:
            return False, f"send failed: {exc}"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                data, peer = sock.recvfrom(2048)
            except socket.timeout:
                break
            except OSError as exc:
                return False, f"recv failed: {exc}"
            print(f"  reply from {peer[0]}:{peer[1]} ({len(data)} bytes)")
            return True, f"reply from {peer[0]}:{peer[1]}"
        return False, "no reply within timeout"
    finally:
        if joined:
            try:
                sock.setsockopt(
                    socket.IPPROTO_IP, socket.IP_DROP_MEMBERSHIP,
                    socket.inet_aton(group) + socket.inet_aton(iface_ip))
            except OSError:
                pass
        sock.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="多宿主选卡实测探针（只读，不发 announce、不配对）")
    parser.add_argument("--group", default=flixcli.MULTICAST_GROUP)
    parser.add_argument("--port", type=int, default=flixcli.DEVICE_PORT)
    parser.add_argument("--timeout", type=float, default=2.0)
    parser.add_argument("--target", default="",
                        help="只允许回环 / 本机网卡 / 组播地址")
    args = parser.parse_args(argv)

    try:
        rows = _interfaces()
        chosen = flixcli.default_iface_ip()
    except Exception as exc:  # noqa: BLE001 - 真失败必须显式退出 1
        print(f"FAILED to enumerate interfaces: {exc}", file=sys.stderr)
        return EXIT_FAIL

    _print_table(rows, chosen)

    target = args.target or args.group
    local_ips = {str(row["ip"]) for row in rows if row["ip"]}
    if not _target_is_safe(target, local_ips):
        print(f"REFUSED: {target} 不是回环 / 本机网卡 / 组播地址，"
              f"只读探针不外发。", file=sys.stderr)
        return EXIT_UNSAFE

    if not chosen:
        print("SKIP: 没有可用（非虚拟）网卡，无法发起探测。")
        return EXIT_SKIP

    print(f"probe -> {target}:{args.port} via {chosen} "
          f"(read-only, no announce)")
    try:
        replied, detail = _probe(target, args.port, chosen, args.timeout)
    except Exception as exc:  # noqa: BLE001
        print(f"FAILED: {exc}", file=sys.stderr)
        return EXIT_FAIL
    print(f"  {detail}")
    if replied:
        return EXIT_OK
    print("SKIP: 没有对端回复（组播被防火墙/虚拟网卡吞掉是常态，不是失败）。")
    return EXIT_SKIP


if __name__ == "__main__":
    sys.exit(main())
