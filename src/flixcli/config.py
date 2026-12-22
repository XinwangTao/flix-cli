"""Local state: identity, preferences and sqlite store.

Layout mirrors the official client (db.sqlite tables observed via drift schema),
kept under %APPDATA%/flixcli to avoid touching the official installation.
"""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import sys
import time
import uuid
from pathlib import Path

from . import DEVICE_PORT, is_port_text, local_ipv4s
from . import presence

def _default_app_dir() -> Path:
    """Per-user state dir: APPDATA on Windows, Application Support on macOS."""
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        return Path(appdata) / "flixcli"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "flixcli"
    return Path.home() / "flixcli"


# SQLite 等锁的上限（秒）。见 Store.__init__ 的说明。
SQLITE_TIMEOUT_S = 15.0

APP_DIR = _default_app_dir()
# APPDATA occasionally points at the state dir itself (tests, shell exports);
# appending "flixcli" again would mint a second identity under flixcli/flixcli.
if APP_DIR.parent.name.lower() == "flixcli":
    APP_DIR = APP_DIR.parent
DB_PATH = APP_DIR / "db.sqlite"
PREFS_PATH = APP_DIR / "shared_preferences.json"
AUTO_CONNECT_PREF = "autoConnect"
# 局域网自动配对：同一私有网段里的 RealDesk / Felix 不必人工输配对码。
# 与 autoConnect 的区别：autoConnect 只对「我们主动去连」的方向生效（我们发
# askPairDevice 时带 auto=true）；这个开关还额外允许「对方来敲我们」时自动接受，
# 官方 Felix 客户端不会带 auto 标记，没有它就会走到人工批准那一步。
AUTO_PAIR_LAN_PREF = "autoPairLan"

# --- 能力授权（capability grants）------------------------------------------
# 第一性原理：身份 → 能力 → 执行 是**三段**，不是两段。
#   配对 = 「我认识这台设备」（身份层）；授权 = 「我允许它做什么」（能力层）。
# 旧实现把两者合成一步，于是「拿到共享密钥」直接等于「可以远程执行命令」。
# 四个能力等级（最小集）：
#   message  气泡 / 文件 / 剪贴板 / 群同步 —— 配对即默认授予（保持日常易用）
#   exec     远程执行命令（rdShell 一次性 exec + PTY）—— 默认拒绝
#   screen   屏幕共享的看（view / audio）            —— 默认拒绝
#   control  远程控制（鼠标/键盘事件注入）           —— 默认拒绝
# 规则：配对只自动写入 message；exec/screen/control 只能由**本机**显式授予
# （`flix trust` 或 GUI「设备 → 授权」）。旧库升级只多一张表，不隐式授予任何
# 特权：宁可让用户点一次授权，也不要静默放权。
CAPABILITIES = ("message", "exec", "screen", "control")
DEFAULT_CAPABILITIES = ("message",)
PRIVILEGED_CAPABILITIES = ("exec", "screen", "control")
CAPABILITY_LABELS = {
    "message": "设备 → 允许消息",
    "exec": "设备 → 授权远程命令",
    "screen": "设备 → 授权查看屏幕",
    "control": "设备 → 授权远程控制",
}

# 共享密钥的**来源**分级：可信度取决于密钥从哪条信道来。
#   qr    二维码里的带外参数（用户眼睛/纸面看得见，不过局域网）—— 强来源
#   http  配对 HTTP 报文里交换（无 TLS，同网段可嗅探）             —— 弱来源
SECRET_ORIGIN_QR = "qr"
SECRET_ORIGIN_HTTP = "http"
SECRET_ORIGINS = (SECRET_ORIGIN_QR, SECRET_ORIGIN_HTTP)


def capability_detail(capability: str, fingerprint: str = "") -> str:
    """缺能力时给用户看的可诊断说明（服务端 403、GUI、CLI 共用同一句话）。"""
    cap = str(capability or "")
    label = CAPABILITY_LABELS.get(cap, cap)
    hint = f"grant it from the desktop window: {label}"
    if fingerprint:
        hint += f"; or CLI: flix trust {fingerprint} --allow {cap}"
    return f"capability-not-granted: {cap} ({hint})"


def ensure_dirs() -> None:
    APP_DIR.mkdir(parents=True, exist_ok=True)


SCHEMA = """
CREATE TABLE IF NOT EXISTS persistence_devices (
  fingerprint TEXT NOT NULL PRIMARY KEY,
  alias TEXT, device_model TEXT, device_type INTEGER,
  port INTEGER, version INTEGER, ip TEXT, host TEXT, "from" TEXT,
  insert_or_update_time INTEGER NOT NULL DEFAULT 0, os TEXT
);
CREATE TABLE IF NOT EXISTS pair_devices (
  fingerprint TEXT NOT NULL PRIMARY KEY,
  code TEXT NOT NULL,
  insert_or_update_time INTEGER NOT NULL DEFAULT 0
);
-- 配对时交换的 256-bit 共享密钥（64 hex）。老配对没有这一行：那种 peer 只能走
-- 「配对 + 来源地址一致」的旧路径，敏感通道（rdShell / PTY）在地址漂移时必须有
-- 签名才放行。CREATE TABLE IF NOT EXISTS 保证老库原地升级。
-- origin 记录密钥的**来源信道**：'qr' = 二维码带外（强），'http' = 配对报文
-- 明文交换（弱，可被同网段嗅探）。旧库由 ALTER TABLE 补列，历史行按 'http' 处理。
CREATE TABLE IF NOT EXISTS pair_secrets (
  fingerprint TEXT NOT NULL PRIMARY KEY,
  secret TEXT NOT NULL,
  created INTEGER NOT NULL DEFAULT 0,
  origin TEXT NOT NULL DEFAULT 'http'
);
-- 能力授权表：配对 ≠ 授权。message 在配对时自动写入；exec/screen/control 只能
-- 由本机显式授予（flix trust / GUI「设备 → 授权」），没有行 = 拒绝。
CREATE TABLE IF NOT EXISTS capability_grants (
  fingerprint TEXT NOT NULL,
  capability TEXT NOT NULL,
  granted_at INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (fingerprint, capability)
);
-- 二维码带外下发的一次性共享密钥。用户在二维码里看到的 secret 只走「屏幕/纸面」
-- 这条带外信道；配对 intent 里回传同一个值时，凭这张表确认它确实是我们生成过的
-- 那一个，才在 pair_secrets.origin 标成强来源 'qr'。用掉即删（一次性）。
CREATE TABLE IF NOT EXISTS qr_pair_secrets (
  secret TEXT NOT NULL PRIMARY KEY,
  created INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS blocked_devices (
  device_id TEXT NOT NULL PRIMARY KEY,
  device_name TEXT,
  updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_messages (
  id TEXT NOT NULL PRIMARY KEY,
  direction TEXT NOT NULL,
  peer TEXT NOT NULL,
  body TEXT NOT NULL,
  reply_to TEXT NOT NULL DEFAULT '',
  created INTEGER NOT NULL,
  delivered INTEGER NOT NULL DEFAULT 0,
  attempts INTEGER NOT NULL DEFAULT 0,
  read_at INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS shell_audit (
  id TEXT NOT NULL PRIMARY KEY,
  from_device TEXT NOT NULL,
  command TEXT NOT NULL,
  exit_code INTEGER,
  duration_ms INTEGER,
  truncated INTEGER NOT NULL DEFAULT 0,
  timed_out INTEGER NOT NULL DEFAULT 0,
  created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
  id TEXT NOT NULL PRIMARY KEY,
  kind TEXT NOT NULL DEFAULT 'text',
  peer TEXT NOT NULL,
  payload TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'queued',
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT NOT NULL DEFAULT '',
  created INTEGER NOT NULL,
  delivered_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS outbox_state ON outbox(state, created);
CREATE TABLE IF NOT EXISTS bubble_entities (
  id TEXT NOT NULL PRIMARY KEY,
  from_device TEXT NOT NULL,
  to_device TEXT NOT NULL,
  type INTEGER NOT NULL,
  time INTEGER NOT NULL DEFAULT 9223372036854775807,
  group_id TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS text_contents (
  id TEXT NOT NULL PRIMARY KEY,
  content TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS file_contents (
  id TEXT NOT NULL PRIMARY KEY,
  group_id TEXT NOT NULL DEFAULT '',
  resource_id TEXT NOT NULL DEFAULT '',
  name TEXT NOT NULL,
  mime_type TEXT NOT NULL,
  name_with_suffix TEXT NOT NULL,
  size INTEGER NOT NULL,
  path TEXT,
  state INTEGER NOT NULL,
  progress REAL NOT NULL,
  speed INTEGER NOT NULL DEFAULT 0,
  width INTEGER NOT NULL,
  height INTEGER NOT NULL,
  waiting_for_accept INTEGER NOT NULL DEFAULT 1,
  extra TEXT,
  origin_path TEXT,
  hash TEXT
);
CREATE TABLE IF NOT EXISTS save_locations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  filetype TEXT NOT NULL,
  location TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS groups (
  id TEXT NOT NULL PRIMARY KEY,
  name TEXT NOT NULL,
  created_at INTEGER NOT NULL DEFAULT 0,
  rev INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS group_members (
  group_id TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  PRIMARY KEY (group_id, fingerprint)
);
"""


# 气泡轮询用的索引（v2.10 P1 审计项）。
# `bubbles()` / `group_history()` 都是「按 time 倒序取最近 N 条」，而且被 GUI、
# desktop API、agent 轮询。没有索引时 SQLite 只能全表扫描 + 临时 B 树排序，
# **排完整个历史**才 LIMIT：10 万条历史实测 44.5 ms/次，纯烧 CPU；补上单列
# time 索引后 ORDER BY time DESC 直接反向走索引，取够 LIMIT 就停（同数据集
# 0.5 ms）。群历史额外要 (group_id, time)：只有 time 索引时稀疏分组得沿时间
# 倒序扫很多行才凑够 LIMIT，复合索引把它变成定长区间扫描。
# 两个索引都只是新增，CREATE INDEX IF NOT EXISTS 让老库原地补建，不动历史行。
BUBBLE_INDEXES = """
CREATE INDEX IF NOT EXISTS bubble_entities_time ON bubble_entities(time);
CREATE INDEX IF NOT EXISTS bubble_entities_group_time ON bubble_entities(group_id, time);
"""


class Store:
    def __init__(self, path: Path | None = None):
        ensure_dirs()
        self.path = Path(path) if path else DB_PATH
        # Prefs sit next to the database. A test that opens a temp database must
        # not rewrite the real install's prefs — that is how a temp saveDir and
        # a 32-byte receive cap once leaked into production.
        self.prefs_path = (PREFS_PATH if path is None
                           else self.path.with_name("shared_preferences.json"))
        # 2 秒太短：守护进程在写（收一条消息、写一次 outbox）时，CLI 的一次写
        # 就可能超时并抛 "database is locked" —— 用户看到的是「发送失败」。
        # 15 秒足够熬过一次守护进程的事务，又不会把卡死的调用拖太久。
        self.con = sqlite3.connect(self.path, timeout=SQLITE_TIMEOUT_S)
        with contextlib.suppress(Exception):
            self.con.execute(f"PRAGMA busy_timeout={int(SQLITE_TIMEOUT_S * 1000)}")
        with contextlib.suppress(Exception):
            self.con.execute("PRAGMA journal_mode=WAL")
        self.con.executescript(SCHEMA)
        with contextlib.suppress(Exception):
            self.con.execute("ALTER TABLE groups ADD COLUMN code TEXT")
        with contextlib.suppress(Exception):
            self.con.execute(
                "ALTER TABLE groups ADD COLUMN rev INTEGER NOT NULL DEFAULT 0")
        # 老库的 pair_secrets 没有 origin 列：补上并按 'http'（弱来源）解释。
        # 这是事实，不是猜测 —— 旧版本只可能通过明文 HTTP 交换过密钥。
        with contextlib.suppress(Exception):
            self.con.execute("ALTER TABLE pair_secrets ADD COLUMN origin TEXT"
                             " NOT NULL DEFAULT 'http'")
        # 索引补建是纯性能项，但老库第一次打开要在**已有历史行**上建索引，会用到
        # 排序临时空间；临时目录不可写时 SQLite 报 "unable to open database file"。
        # 那种情况下只该降级成「轮询慢」，不能让 Store 起不来（= 整个应用起不来），
        # 下次启动会再试一次。
        try:
            self.con.executescript(BUBBLE_INDEXES)
        except Exception:  # noqa: BLE001 - see comment above
            print("[flixcli] 无法创建气泡索引，历史轮询将退化为全表扫描",
                  file=sys.stderr)
        self.con.commit()
        # 出站请求签名要知道「本机是谁、对端密钥是什么」，而 channel 的每个调用点
        # 都只拿到 ip:port（那些文件不在本次改造的写范围里）。把最近创建的 Store
        # 交给签名层：守护进程 / CLI / GUI 各只有一个，测试里是临时库。
        with contextlib.suppress(Exception):
            from . import secure_channel
            secure_channel.configure_signing(self)

    # -- devices -------------------------------------------------------------
    def upsert_device(self, fingerprint: str, *, alias: str = "", device_model: str = "",
                      port: int | None = None, version: int | None = None,
                      ip: str = "", os_name: str = "") -> None:
        self.con.execute(
            "INSERT INTO persistence_devices (fingerprint, alias, device_model, port,"
            " version, ip, os, insert_or_update_time, host, \"from\")"
            " VALUES (?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(fingerprint) DO UPDATE SET alias=excluded.alias,"
            " device_model=excluded.device_model, port=excluded.port,"
            " version=excluded.version, ip=excluded.ip, os=excluded.os,"
            " insert_or_update_time=excluded.insert_or_update_time",
            (fingerprint, alias, device_model, port, version, ip, os_name,
             int(time.time() * 1000), "", ""))
        self.con.commit()

    def devices(self) -> list[dict]:
        cur = self.con.execute(
            "SELECT fingerprint, alias, device_model, port, version, ip, os,"
            " insert_or_update_time FROM persistence_devices ORDER BY alias")
        cols = ["fingerprint", "alias", "deviceModel", "port", "version", "ip", "os", "seenAt"]
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    def visible_devices(self, *, own: str | None = None,
                        local_ips: list[str] | None = None) -> list[dict]:
        """Device list for humans and agents: one row per address+alias.

        One address can legitimately host two products — the official Flix app
        on 8891 and RelayDesk on 18991 — and they usually have different
        aliases ("OPPO PKJ110" vs "PKJ110"). Collapsing purely by IP hid one
        reachable peer, so the key includes the alias: duplicate installs of
        the same product (same alias) still collapse to the freshest row, while
        the two apps on one phone both stay selectable. Own addresses and the
        own fingerprint are still dropped.
        """
        if own is None:
            own = (self.prefs().get("identity") or {}).get("fingerprint") or ""
        if local_ips is None:
            local_ips = local_ipv4s()
        # Loopback is this machine by definition: a native client installed
        # side by side probes as 127.0.0.1 and must not show up as a device.
        # 例外（v2.8.0）：**已配对**的回环 peer 几乎只可能是经 `adb reverse`
        # 接进来的真机（本机自己的实例指纹相同，上面那段已按 own 排除）。
        # 一律隐藏会让「USB 回路联调」时设备列表空着一片，用户以为没配上。
        mine = {ip for ip in local_ips if ip} | {"127.0.0.1", "::1"}
        by_key: dict[tuple[str, str], dict] = {}
        without_ip: list[dict] = []
        for row in self.devices():
            if own and row["fingerprint"] == own:
                continue
            # 占位行：fingerprint 是 "ip:192.168.1.5:8891" 这种地址而不是真指纹。
            # 它们由「按地址发送时对方尚未被发现在线」产生，本身不可投递（未配对、
            # 也没有真身份），却会因为 (ip, alias) 去重把**真设备**挤掉 —— 界面上
            # 就出现两台同名设备、点哪台都发不出去。直接不展示。
            if str(row.get("fingerprint") or "").startswith("ip:"):
                continue
            ip = (row.get("ip") or "").strip()
            # 回环地址只有「已配对」时才展示（见上面 mine 的注释）；
            # 本机自己的回环实例指纹相同，已经按 own 排除了。
            loopback = ip in ("127.0.0.1", "::1")
            if ip and ip in mine and not (
                    loopback and self.is_paired(str(row.get("fingerprint") or ""))):
                continue
            if not ip:
                without_ip.append(row)
                continue
            alias = (row.get("alias") or "").strip().lower()
            # 同一台机器常常同时跑两个产品：官方 Flix 占 8891、RelayDesk 退 18991。
            # 只按 (ip, alias) 去重会把它们合成一条 —— 用户看到的
            # 「DESKTOP-K087HI9」其实是 Flix，点它发消息就永远到不了 RelayDesk。
            # 端口必须进 key；同一 key 下再优先「已配对」的行，避免留下旧身份。
            key = (ip, int(row.get("port") or 0), alias)
            current = by_key.get(key)
            if current is None:
                by_key[key] = row
            else:
                want_paired = self.is_paired(row["fingerprint"])
                have_paired = self.is_paired(current["fingerprint"])
                if want_paired != have_paired:
                    if want_paired:
                        by_key[key] = row
                elif _fresher(row, current):
                    by_key[key] = row
        rows = [*by_key.values(), *without_ip]
        # 同一地址若有一台设备在线，其它同地址的**离线**行都是被取代的旧身份
        # （换过 state 目录、伪造 announce、历史测试数据）。留着它们，界面上就是
        # 一串同名设备，用户点到离线那条只会看到发送失败。
        from .presence import is_online
        # 回环地址不参与「同地址被取代」的剪枝：127.0.0.1 上每一条其实是
        # adb reverse/forward 的独立隧道端点（手机 App、官方 Flix 各一个端口），
        # 它们本来就共享同一个"地址"。按地址剪枝会把它们互相挤掉，用户以为
        # 没配上（v2.8.0 联调时实测：手机与官方 Flix 都被隐藏）。
        online_ips = {(r.get("ip") or "").strip() for r in rows
                      if is_online(r)
                      and (r.get("ip") or "").strip() not in ("127.0.0.1", "::1")}
        if online_ips:
            rows = [r for r in rows
                    if is_online(r)
                    or (r.get("ip") or "").strip() not in online_ips]
        # 同一台机器上 Flix 与 RelayDesk 的默认别名往往一样（都用机器名），界面上
        # 就是两行同名设备，点错就发给了另一个产品。给同名不同端口的行加端口后缀。
        seen_alias: dict[tuple[str, str], int] = {}
        for row in rows:
            akey = ((row.get("ip") or "").strip(),
                    (row.get("alias") or "").strip().lower())
            seen_alias[akey] = seen_alias.get(akey, 0) + 1
        for row in rows:
            akey = ((row.get("ip") or "").strip(),
                    (row.get("alias") or "").strip().lower())
            if seen_alias.get(akey, 0) > 1:
                base = (row.get("alias") or "").strip()
                if base and f"· {row.get('port')}" not in base:
                    row["alias"] = f"{base} · {row.get('port')}"
        return sorted(rows, key=lambda r: (r.get("alias") or "").lower())

    def is_paired(self, fingerprint: str) -> bool:
        return self.con.execute(
            "SELECT 1 FROM pair_devices WHERE fingerprint=?", (fingerprint,)
        ).fetchone() is not None

    def add_pair(self, fingerprint: str, code: str) -> None:
        self.con.execute(
            "INSERT INTO pair_devices (fingerprint, code, insert_or_update_time)"
            " VALUES (?,?,?) ON CONFLICT(fingerprint) DO UPDATE SET code=excluded.code,"
            " insert_or_update_time=excluded.insert_or_update_time",
            (fingerprint, code, int(time.time() * 1000)))
        # 配对只自动授予 message（气泡/文件/剪贴板/群同步）；exec/screen/control
        # 必须本机显式授予，所以这里绝不写那三行。
        self.con.execute(
            "INSERT INTO capability_grants (fingerprint, capability, granted_at)"
            " VALUES (?,?,?) ON CONFLICT(fingerprint, capability) DO NOTHING",
            (str(fingerprint), "message", int(time.time())))
        self.con.commit()

    def own_web_pin(self) -> str:
        """4-digit web send-page PIN (rotates if absent), prefs web_pin."""
        p = self.prefs()
        v = p.get("web_pin")
        if not v:
            import secrets
            v = f"{secrets.randbelow(10000):04d}"
            self.set_pref("web_pin", v)
        return v

    def group_by_code(self, code: str) -> dict | None:
        row = self.con.execute(
            "SELECT id, name FROM groups WHERE code=?", (str(code),)).fetchone()
        if not row:
            return None
        members = [r[0] for r in self.con.execute(
            "SELECT fingerprint FROM group_members WHERE group_id=?", (row[0],))]
        return {"id": row[0], "name": row[1], "members": members}

    def set_group_code(self, group_id: str, code: str) -> None:
        self.con.execute("UPDATE groups SET code=? WHERE id=?", (str(code), group_id))
        self.con.commit()

    def paired_targets(self) -> list[tuple[str, str, int]]:
        """[(fingerprint, ip, port)] for paired devices that have an address."""
        rows = self.con.execute(
            "SELECT p.fingerprint, COALESCE(d.ip, ''), COALESCE(d.port, ?)"
            " FROM pair_devices p LEFT JOIN persistence_devices d"
            " ON d.fingerprint = p.fingerprint", (DEVICE_PORT,)).fetchall()
        return [(fp, ip, int(port or DEVICE_PORT)) for fp, ip, port in rows
                if ip and is_port_text(ip.replace('.', ''))]

    def pair_code(self, fingerprint: str) -> str | None:
        row = self.con.execute(
            "SELECT code FROM pair_devices WHERE fingerprint=?", (fingerprint,)).fetchone()
        return row[0] if row else None

    def own_pair_key(self) -> str:
        """Our 4-digit pairing key (official pref key: device_pair_key)."""
        p = self.prefs()
        key = p.get("device_pair_key")
        if not key:
            import secrets
            key = f"{secrets.randbelow(10000):04d}"
            self.set_pref("device_pair_key", key)
        return key

    # -- 配对共享密钥（HMAC 请求签名） ----------------------------------------
    def set_pair_secret(self, fingerprint: str, secret: str,
                        origin: str = SECRET_ORIGIN_HTTP) -> None:
        """存下与 ``fingerprint`` 的 256-bit 共享密钥（64 hex）及其来源信道。

        ``origin`` 只记事实：``qr`` 是二维码带外（用户眼睛看得见），``http``
        是配对报文里的明文交换（弱来源，可被同网段嗅探）。两个值都不能让弱
        来源变强 —— 它只决定 doctor 怎么提示、以及用户要不要重新配一次对。
        """
        if not fingerprint or not secret:
            return
        origin = origin if origin in SECRET_ORIGINS else SECRET_ORIGIN_HTTP
        self.con.execute(
            "INSERT INTO pair_secrets (fingerprint, secret, created, origin)"
            " VALUES (?,?,?,?) ON CONFLICT(fingerprint) DO UPDATE SET"
            " secret=excluded.secret, created=excluded.created,"
            " origin=excluded.origin",
            (str(fingerprint), str(secret), int(time.time()), origin))
        self.con.commit()

    def pair_secret(self, fingerprint: str) -> str | None:
        """``fingerprint`` 的共享密钥；老配对（无密钥）返回 None。"""
        row = self.con.execute(
            "SELECT secret FROM pair_secrets WHERE fingerprint=?",
            (str(fingerprint),)).fetchone()
        return row[0] if row and row[0] else None

    def pair_secret_origin(self, fingerprint: str) -> str:
        """密钥来源：``qr`` / ``http``；没有密钥返回空串。"""
        row = self.con.execute(
            "SELECT COALESCE(origin, ?) FROM pair_secrets WHERE fingerprint=?",
            (SECRET_ORIGIN_HTTP, str(fingerprint))).fetchone()
        return row[0] if row and row[0] else ""

    def pair_secret_stats(self) -> dict[str, int]:
        """密钥与来源统计：doctor 那一行用。

        ``strong`` = 二维码带外交换；``weak`` = 明文 HTTP 交换（可嗅探）；
        ``legacy`` = 老配对（连密钥都没有）。
        """
        paired = self.con.execute("SELECT COUNT(*) FROM pair_devices").fetchone()[0]
        with_secret = self.con.execute(
            "SELECT COUNT(*) FROM pair_secrets s JOIN pair_devices p"
            " ON p.fingerprint = s.fingerprint").fetchone()[0]
        rows = self.con.execute(
            "SELECT COALESCE(s.origin, ?), COUNT(*) FROM pair_secrets s"
            " JOIN pair_devices p ON p.fingerprint = s.fingerprint"
            " GROUP BY COALESCE(s.origin, ?)",
            (SECRET_ORIGIN_HTTP, SECRET_ORIGIN_HTTP)).fetchall()
        strong = sum(int(n or 0) for origin, n in rows
                     if origin == SECRET_ORIGIN_QR)
        weak = sum(int(n or 0) for origin, n in rows
                   if origin != SECRET_ORIGIN_QR)
        return {"paired": int(paired or 0), "withSecret": int(with_secret or 0),
                "legacy": int((paired or 0) - (with_secret or 0)),
                "strong": strong, "weak": weak}

    # -- 二维码带外密钥（强来源的凭据基础） ------------------------------------
    QR_SECRET_TTL_S = 24 * 3600

    def remember_qr_secret(self, secret: str) -> None:
        """记下二维码里带外下发的共享密钥，等配对 intent 回传确认。"""
        if not secret:
            return
        now = int(time.time())
        self.con.execute("DELETE FROM qr_pair_secrets WHERE created < ?",
                         (now - self.QR_SECRET_TTL_S,))
        self.con.execute(
            "INSERT OR REPLACE INTO qr_pair_secrets (secret, created) VALUES (?,?)",
            (str(secret), now))
        # 只保留最近 50 条：正常打印二维码不会积压，被刷也不会无限长。
        self.con.execute(
            "DELETE FROM qr_pair_secrets WHERE secret NOT IN"
            " (SELECT secret FROM qr_pair_secrets ORDER BY created DESC LIMIT 50)")
        self.con.commit()

    def consume_qr_secret(self, secret: str) -> bool:
        """回传的密钥是否来自我们生成的二维码（一次性，用掉即删）。"""
        if not secret:
            return False
        cur = self.con.execute("DELETE FROM qr_pair_secrets WHERE secret=?",
                               (str(secret),))
        self.con.commit()
        return cur.rowcount > 0

    # -- 能力授权（配对 ≠ 授权） ----------------------------------------------
    def has_grant(self, fingerprint: str, capability: str) -> bool:
        """``fingerprint`` 是否被本机授予 ``capability``（**默认拒绝**）。

        ``message`` 是唯一例外：配对本身即默认授予 —— 气泡/文件/剪贴板/群同步
        不能因为这次加固被锁死。特权能力只认显式写入的行；旧库没有这些行，
        所以升级后 exec/screen/control 一律拒绝。
        """
        cap = str(capability or "")
        if cap not in CAPABILITIES:
            return False
        if not isinstance(fingerprint, str) or not fingerprint:
            return False
        if not self.is_paired(fingerprint):
            return False
        if cap in DEFAULT_CAPABILITIES:
            return True
        row = self.con.execute(
            "SELECT 1 FROM capability_grants WHERE fingerprint=? AND capability=?",
            (fingerprint, cap)).fetchone()
        return row is not None

    def grant(self, fingerprint: str, capability: str) -> bool:
        """显式授予能力；只能给已配对设备，非法能力名直接拒绝。"""
        cap = str(capability or "")
        if cap not in CAPABILITIES:
            return False
        if not self.is_paired(str(fingerprint or "")):
            return False
        self.con.execute(
            "INSERT INTO capability_grants (fingerprint, capability, granted_at)"
            " VALUES (?,?,?) ON CONFLICT(fingerprint, capability) DO UPDATE SET"
            " granted_at=excluded.granted_at",
            (str(fingerprint), cap, int(time.time())))
        self.con.commit()
        return True

    def revoke_grant(self, fingerprint: str, capability: str) -> bool:
        """撤销显式授予。``message`` 是配对基线，不能撤销（返回 False）。"""
        cap = str(capability or "")
        if cap not in PRIVILEGED_CAPABILITIES:
            return False
        cur = self.con.execute(
            "DELETE FROM capability_grants WHERE fingerprint=? AND capability=?",
            (str(fingerprint or ""), cap))
        self.con.commit()
        return cur.rowcount > 0

    def grants(self, fingerprint: str) -> list[str]:
        """该 peer 当前生效的能力（含 message 基线）。"""
        return [cap for cap in CAPABILITIES if self.has_grant(fingerprint, cap)]

    def grant_table(self) -> list[dict]:
        """``flix trust --list`` 用：每个已配对设备的授权快照。"""
        rows = self.con.execute(
            "SELECT p.fingerprint, COALESCE(d.alias,''), COALESCE(d.ip,''),"
            " COALESCE(d.port, 0), s.origin"
            " FROM pair_devices p"
            " LEFT JOIN persistence_devices d ON d.fingerprint = p.fingerprint"
            " LEFT JOIN pair_secrets s ON s.fingerprint = p.fingerprint"
            " ORDER BY d.alias, p.fingerprint").fetchall()
        out = []
        for fingerprint, alias, ip, port, origin in rows:
            out.append({"fingerprint": fingerprint, "alias": alias, "ip": ip,
                        "port": int(port or 0),
                        "secretOrigin": origin or "",
                        "grants": self.grants(fingerprint)})
        return out

    # -- bubbles -------------------------------------------------------------
    def add_text_bubble(self, bubble_id: str, from_dev: str, to_dev: str,
                        content: str, ts: int, group_id: str = "") -> None:
        self.con.execute(
            "INSERT OR REPLACE INTO bubble_entities (id, from_device, to_device, type,"
            " time, group_id) VALUES (?,?,?,0,?,?)",
            (bubble_id, from_dev, to_dev, ts, group_id))
        self.con.execute(
            "INSERT OR REPLACE INTO text_contents (id, content) VALUES (?,?)",
            (bubble_id, content))
        self.con.commit()

    def trust_levels(self, fingerprints) -> dict[str, str]:
        """一批来源的可信级：`bubbles()` 的**批量**读侧派生。

        `presence.trust_level()` 每条气泡各查两次库（`is_paired` +
        `persistence_devices`），LIMIT=200 的轮询就是 400 次 SQL 往返 —— 而这两
        张表的大小与消息历史无关。这里先把两张小表读成集合、再在内存里判定，
        每轮轮询固定 2 条查询，结果与逐条调用**完全等价**
        （tests/test_bubble_query_perf.py 有等价性用例）。

        绝不抛异常：读侧派生跑在 GUI 渲染路径上，数据库瞬时锁住只能让角标退化
        （`presence.trust_level()` 自己也是 never-raise 的），不能把聊天列表打断。
        """
        wanted = {str(fp or "") for fp in fingerprints or ()}
        out = {fp: presence.TRUST_UNKNOWN for fp in wanted}
        live = [fp for fp in wanted if fp]
        if not live:
            return out
        try:
            paired = {row[0] for row in self.con.execute(
                "SELECT fingerprint FROM pair_devices")}
            known = {row[0] for row in self.con.execute(
                "SELECT fingerprint FROM persistence_devices")}
        except Exception:  # noqa: BLE001 - a read-side helper must never throw
            return {fp: presence.trust_level(self, fp) for fp in wanted}
        for fp in live:
            if fp in paired:
                out[fp] = presence.TRUST_PAIRED
            elif fp in known:
                out[fp] = presence.TRUST_UNVERIFIED
        return out

    def bubbles(self, limit: int = 50) -> list[dict]:
        cur = self.con.execute(
            "SELECT b.id, b.from_device, b.to_device, b.type, b.time, b.group_id,"
            " t.content, f.name, f.size, f.state, f.progress, f.path, f.origin_path"
            " FROM bubble_entities b LEFT JOIN text_contents t ON t.id=b.id"
            " LEFT JOIN file_contents f ON f.id=b.id"
            " ORDER BY b.time DESC LIMIT ?", (limit,))
        rows = cur.fetchall()
        # 可信级按「不同来源」批量算一次：逐条派生是 N+1（见 trust_levels）。
        trusts = self.trust_levels([row[1] for row in rows])
        out = []
        for (bid, frm, to, typ, ts, gid, text, fname, fsize, fstate, fprog,
             fpath, forigin) in rows:
            item = {"id": bid, "from": frm, "to": to, "type": typ, "time": ts, "groupId": gid}
            # 来源可信级（v2.9.0 P0-2）：**读侧派生**，不是入库事实。
            #
            # `unverified` 表示「这条消息来自一台我们知道地址、但没有配对的设备」
            # ——官方桌面端没有配对入口，403 只会让消息在用户眼前消失，所以收下
            # 并打标。派生而非落库的好处：设备后来配对了，历史消息的 trust 会
            # 随之升级为 `paired`，不会留下永久错误的旧标记（也就不用 schema 迁移）。
            item["trust"] = trusts.get(str(frm or ""), presence.TRUST_UNKNOWN)
            if text is not None:
                item["content"] = text
            elif fname is not None:
                content = {"name": fname, "size": fsize, "state": fstate,
                           "progress": fprog}
                # The UI needs the landed file to render an image bubble or to
                # open the attachment; without it a received picture is just a
                # name string.
                if fpath:
                    content["path"] = fpath
                if forigin:
                    content["originPath"] = forigin
                item["content"] = content
            out.append(item)
        return out

    # -- groups --------------------------------------------------------------
    def create_group(self, gid: str, name: str) -> None:
        self.con.execute(
            "INSERT OR REPLACE INTO groups (id, name, created_at) VALUES (?,?,?)",
            (gid, name, int(time.time() * 1000)))
        self.con.commit()

    def delete_group(self, gid: str) -> None:
        self.con.execute("DELETE FROM groups WHERE id=?", (gid,))
        self.con.execute("DELETE FROM group_members WHERE group_id=?", (gid,))
        self.con.commit()

    def add_group_member(self, gid: str, fingerprint: str) -> None:
        self.con.execute(
            "INSERT OR IGNORE INTO group_members (group_id, fingerprint) VALUES (?,?)",
            (gid, fingerprint))
        self.con.commit()

    def remove_group_member(self, gid: str, fingerprint: str) -> None:
        self.con.execute(
            "DELETE FROM group_members WHERE group_id=? AND fingerprint=?",
            (gid, fingerprint))
        self.con.commit()

    def group_rev(self, gid: str) -> int:
        """-1 = unknown group, so any incoming snapshot wins."""
        row = self.con.execute("SELECT rev FROM groups WHERE id=?", (gid,)).fetchone()
        return int(row[0]) if row and row[0] is not None else -1

    def merge_group_sync(self, gid: str, name: str, members: list[str],
                         rev: int) -> bool:
        """Full-snapshot merge, last-writer-wins by rev (v2C).

        Only a strictly newer revision overwrites the name and the member list;
        equal rev keeps local state so two nodes cannot ping-pong forever.
        """
        known = self.group_rev(gid)
        if known >= 0 and rev <= known:
            return False
        with self.con:
            self.con.execute(
                "INSERT INTO groups (id, name, created_at, rev) VALUES (?,?,?,?)"
                " ON CONFLICT(id) DO UPDATE SET name=excluded.name, rev=excluded.rev",
                (gid, name, int(time.time() * 1000), int(rev)))
            self.con.execute("DELETE FROM group_members WHERE group_id=?", (gid,))
            self.con.executemany(
                "INSERT OR IGNORE INTO group_members (group_id, fingerprint)"
                " VALUES (?,?)", [(gid, m) for m in members])
        return True

    def groups(self) -> list[dict]:
        cur = self.con.execute("SELECT id, name, created_at FROM groups ORDER BY created_at")
        out = []
        for gid, name, ts in cur.fetchall():
            members = [r[0] for r in self.con.execute(
                "SELECT fingerprint FROM group_members WHERE group_id=? ORDER BY fingerprint",
                (gid,))]
            out.append({"id": gid, "name": name, "createdAt": ts, "members": members})
        return out

    def group_members(self, gid: str) -> list[str]:
        return [r[0] for r in self.con.execute(
            "SELECT fingerprint FROM group_members WHERE group_id=?", (gid,))]

    def group_history(self, gid: str, limit: int = 50) -> list[dict]:
        cur = self.con.execute(
            "SELECT b.id, b.from_device, b.to_device, b.type, b.time, t.content,"
            " f.name, f.size"
            " FROM bubble_entities b LEFT JOIN text_contents t ON t.id=b.id"
            " LEFT JOIN file_contents f ON f.id=b.id"
            " WHERE b.group_id=? ORDER BY b.time DESC LIMIT ?", (gid, limit))
        out = []
        for (bid, frm, to, typ, ts, text, fname, fsize) in cur.fetchall():
            item = {"id": bid, "from": frm, "to": to, "type": typ, "time": ts}
            if text is not None:
                item["content"] = text
            elif fname is not None:
                item["content"] = {"name": fname, "size": fsize}
            out.append(item)
        return out

    # -- agent messages (v2K) -------------------------------------------------
    def add_agent_message(self, mid: str, direction: str, peer: str, body: str,
                          reply_to: str = "", *, created: int = 0,
                          delivered: bool = False) -> None:
        self.con.execute(
            "INSERT OR IGNORE INTO agent_messages"
            " (id, direction, peer, body, reply_to, created, delivered)"
            " VALUES (?,?,?,?,?,?,?)",
            (mid, direction, peer, body, reply_to, created or int(time.time() * 1000),
             1 if delivered else 0))
        self.con.commit()

    def agent_inbox(self, *, unread_only: bool = True, limit: int = 50) -> list[dict]:
        # Only a fixed fragment is concatenated; --limit and all values are
        # bound parameters below.
        sql = ("SELECT id, peer, body, reply_to, created, read_at FROM agent_messages"  # nosec B608
               " WHERE direction='in'" + (" AND read_at=0" if unread_only else "")
               + " ORDER BY created ASC LIMIT ?")
        rows = self.con.execute(sql, (limit,)).fetchall()
        return [{"id": r[0], "from": r[1], "body": r[2], "replyTo": r[3],
                 "created": r[4], "read": bool(r[5])} for r in rows]

    # -- remote shell audit --------------------------------------------------
    def add_shell_audit(self, sid: str, sender: str, command: str,
                        result: dict) -> None:
        """Record who ran what and how it ended. Output is never stored."""
        self.con.execute(
            "INSERT OR REPLACE INTO shell_audit"
            " (id, from_device, command, exit_code, duration_ms, truncated,"
            " timed_out, created) VALUES (?,?,?,?,?,?,?,?)",
            (sid, sender, command[:2000], result.get("exit"),
             result.get("durationMs"), 1 if result.get("truncated") else 0,
             1 if result.get("timeout") else 0, int(time.time() * 1000)))
        self.con.commit()

    def shell_audit(self, limit: int = 50) -> list[dict]:
        rows = self.con.execute(
            "SELECT id, from_device, command, exit_code, duration_ms, truncated,"
            " timed_out, created FROM shell_audit ORDER BY created DESC LIMIT ?",
            (limit,)).fetchall()
        cols = ["id", "from", "command", "exit", "durationMs", "truncated",
                "timeout", "created"]
        return [dict(zip(cols, r)) for r in rows]

    # -- durable outbox ------------------------------------------------------
    OUTBOX_TTL_MS = 7 * 24 * 3600 * 1000

    def add_outbox(self, oid: str, peer: str, kind: str, payload: str,
                   *, state: str = "queued") -> None:
        self.con.execute(
            "INSERT OR IGNORE INTO outbox (id, kind, peer, payload, state, created)"
            " VALUES (?,?,?,?,?,?)",
            (oid, kind, peer, payload, state, int(time.time() * 1000)))
        self.con.commit()

    def mark_outbox(self, oid: str, state: str, error: str = "") -> None:
        self.con.execute(
            "UPDATE outbox SET state=?, last_error=?,"
            " delivered_at=CASE WHEN ?='delivered' THEN ? ELSE delivered_at END"
            " WHERE id=?",
            (state, error[:500], state, int(time.time() * 1000), oid))
        self.con.commit()

    def note_outbox_attempt(self, oid: str, error: str = "") -> None:
        self.con.execute(
            "UPDATE outbox SET attempts=attempts+1, last_error=? WHERE id=?",
            (error[:500], oid))
        self.con.commit()

    def outbox_pending(self, limit: int = 20) -> list[dict]:
        rows = self.con.execute(
            "SELECT id, peer, kind, payload, attempts, created FROM outbox"
            " WHERE state='queued' ORDER BY created ASC LIMIT ?", (limit,)).fetchall()
        cols = ["id", "peer", "kind", "payload", "attempts", "created"]
        return [dict(zip(cols, r)) for r in rows]

    def outbox_list(self, limit: int = 50) -> list[dict]:
        rows = self.con.execute(
            "SELECT id, kind, peer, state, attempts, last_error, created, delivered_at"
            " FROM outbox ORDER BY created DESC LIMIT ?", (limit,)).fetchall()
        cols = ["id", "kind", "peer", "state", "attempts", "lastError",
                "created", "deliveredAt"]
        return [dict(zip(cols, r)) for r in rows]

    def outbox_get(self, oid: str) -> dict | None:
        row = self.con.execute(
            "SELECT id, kind, peer, state, attempts, last_error, created, delivered_at"
            " FROM outbox WHERE id=?", (oid,)).fetchone()
        if not row:
            return None
        cols = ["id", "kind", "peer", "state", "attempts", "lastError",
                "created", "deliveredAt"]
        return dict(zip(cols, row))

    def outbox_retry(self, oid: str) -> bool:
        # Reset `created` too: flush() expires queued rows older than the 7-day
        # TTL before sending, so retrying an expired row used to mark it
        # expired again and never deliver it.
        cur = self.con.execute(
            "UPDATE outbox SET state='queued', last_error='', attempts=0,"
            " created=? WHERE id=?",
            (int(time.time() * 1000), oid))
        self.con.commit()
        return cur.rowcount > 0

    def outbox_drop(self, oid: str) -> bool:
        cur = self.con.execute(
            "UPDATE outbox SET state='dropped' WHERE id=?", (oid,))
        self.con.commit()
        return cur.rowcount > 0

    def outbox_expire(self, ttl_ms: int | None = None) -> int:
        cutoff = int(time.time() * 1000) - (ttl_ms or self.OUTBOX_TTL_MS)
        cur = self.con.execute(
            "UPDATE outbox SET state='expired' WHERE state='queued' AND created<?",
            (cutoff,))
        self.con.commit()
        return cur.rowcount

    def device_ip(self, fingerprint: str) -> tuple[str, int | None]:
        row = self.con.execute(
            "SELECT COALESCE(ip,''), port FROM persistence_devices WHERE fingerprint=?",
            (fingerprint,)).fetchone()
        if not row:
            return "", None
        return row[0] or "", row[1]

    def mark_agent_read(self, ids: list[str]) -> int:
        if not ids:
            return 0
        marks = ",".join("?" * len(ids))
        # `marks` is a generated run of "?" placeholders, never user text.
        cur = self.con.execute(
            f"UPDATE agent_messages SET read_at=? WHERE id IN ({marks}) AND read_at=0",  # nosec B608
            (int(time.time() * 1000), *ids))
        self.con.commit()
        return cur.rowcount

    def pending_agent_outbox(self, limit: int = 20) -> list[dict]:
        """Outgoing messages the peer never acknowledged, oldest first."""
        rows = self.con.execute(
            "SELECT id, peer, body, reply_to, created, attempts FROM agent_messages"
            " WHERE direction='out' AND delivered=0 ORDER BY created ASC LIMIT ?",
            (limit,)).fetchall()
        return [{"id": r[0], "to": r[1], "body": r[2], "replyTo": r[3],
                 "created": r[4], "attempts": r[5]} for r in rows]

    def mark_agent_delivered(self, mid: str) -> None:
        self.con.execute("UPDATE agent_messages SET delivered=1 WHERE id=?", (mid,))
        self.con.commit()

    def note_agent_attempt(self, mid: str) -> None:
        self.con.execute(
            "UPDATE agent_messages SET attempts=attempts+1 WHERE id=?", (mid,))
        self.con.commit()

    def agent_message(self, mid: str) -> dict | None:
        row = self.con.execute(
            "SELECT id, direction, peer, body, reply_to, created, delivered"
            " FROM agent_messages WHERE id=?", (mid,)).fetchone()
        if not row:
            return None
        return {"id": row[0], "direction": row[1], "peer": row[2], "body": row[3],
                "replyTo": row[4], "created": row[5], "delivered": bool(row[6])}

    # -- prefs ---------------------------------------------------------------
    def prefs(self) -> dict:
        if not self.prefs_path.exists():
            return {}
        try:
            return json.loads(self.prefs_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # Keep the damaged file for inspection instead of overwriting it.
            bad = self.prefs_path.with_name(
                f"{self.prefs_path.name}.bad-{int(time.time())}")
            with contextlib.suppress(OSError):
                self.prefs_path.replace(bad)
            print(f"[flixcli] prefs unreadable, moved to {bad}", file=sys.stderr)
            return {}

    @contextlib.contextmanager
    def _prefs_lock(self):
        """Cross-process exclusive lock for prefs read-modify-write.

        GUI, daemon and one-shot CLI commands all share this file. Without a
        lock two processes could each mint an identity (last writer wins) or
        drop a key written by the other.
        """
        lock_path = self.prefs_path.with_suffix(".lock")
        fh = open(lock_path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            with contextlib.suppress(OSError):
                if os.name == "nt":
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            fh.close()

    def update_prefs(self, fn) -> dict:
        with self._prefs_lock():
            data = fn(dict(self.prefs()))
            tmp = self.prefs_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1),
                           encoding="utf-8")
            # The file holds the model-gateway token; keep it owner-only so
            # another local account cannot read the credential.
            with contextlib.suppress(OSError):
                os.chmod(tmp, 0o600)
            os.replace(tmp, self.prefs_path)
            with contextlib.suppress(OSError):
                os.chmod(self.prefs_path, 0o600)
            return data

    def set_pref(self, key: str, value) -> None:
        def apply(p: dict) -> dict:
            p[key] = value
            return p
        self.update_prefs(apply)

    # -- auto-connect (discovery -> pairing without a human in the loop) -----
    # Stored as {"enabled": bool, "devices": {fingerprint: bool}}; a per-device
    # entry overrides the global switch, mirroring official Flix's
    # auto_accept_rules feature='auto_connect' column. Default is on: two
    # RelayDesk instances on the same LAN should connect without any input,
    # and identity is still proven by ping_v2 before the pair is written.
    def auto_connect_enabled(self, fingerprint: str = "") -> bool:
        raw = self.prefs().get(AUTO_CONNECT_PREF)
        if isinstance(raw, dict):
            devices = raw.get("devices")
            if (fingerprint and isinstance(devices, dict)
                    and fingerprint in devices):
                return bool(devices[fingerprint])
            if "enabled" in raw:
                return bool(raw["enabled"])
            return True
        if isinstance(raw, bool):
            return raw
        return True

    def set_auto_connect(self, enabled: bool,
                         fingerprint: str = "") -> None:
        def apply(p: dict) -> dict:
            raw = p.get(AUTO_CONNECT_PREF)
            conf = dict(raw) if isinstance(raw, dict) else {}
            if fingerprint:
                devices = conf.get("devices")
                devices = dict(devices) if isinstance(devices, dict) else {}
                devices[fingerprint] = bool(enabled)
                conf["devices"] = devices
            else:
                conf["enabled"] = bool(enabled)
            p[AUTO_CONNECT_PREF] = conf
            return p
        self.update_prefs(apply)

    def auto_pair_lan_enabled(self) -> bool:
        """是否允许「局域网里来的配对请求」自动接受。

        默认开：同一私有网段里的 RealDesk / Felix 不该让人手输四位码。
        仍然不是无条件信任——调用方必须先确认来源是私有地址，并在写入配对前
        用 ping_v2 反证对方的指纹确实在那个地址上（announce 本身未签名）。
        """
        raw = self.prefs().get(AUTO_PAIR_LAN_PREF)
        if isinstance(raw, bool):
            return raw
        return True

    def set_auto_pair_lan(self, enabled: bool) -> None:
        def apply(p: dict) -> dict:
            p[AUTO_PAIR_LAN_PREF] = bool(enabled)
            return p
        self.update_prefs(apply)

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.con.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _valid_identity(value) -> bool:
    if not isinstance(value, dict):
        return False
    try:
        uuid.UUID(str(value.get("fingerprint")))
    except (ValueError, TypeError, AttributeError):
        return False
    return True


def _legacy_prefs_files() -> list[Path]:
    """State dirs older builds may have used; only near the canonical one.

    When APPDATA is set we look at siblings/nested dirs only: a sandbox or a
    second profile must not inherit the identity of an unrelated home dir.
    """
    base = os.environ.get("APPDATA", "").strip()
    if base:
        candidates = [APP_DIR / "flixcli", Path(base) / "flixcli"]
    else:
        home = Path.home()
        candidates = [home / "flixcli", home / "AppData" / "Roaming" / "flixcli"]
    out, seen = [], set()
    for path in candidates:
        key = str(path).lower()
        if path == APP_DIR or key in seen:
            continue
        seen.add(key)
        out.append(path / "shared_preferences.json")
    return out


def _adopt_legacy_identity() -> dict | None:
    """Reuse the newest identity from a stale state dir instead of minting one."""
    found: list[tuple[float, Path, dict]] = []
    for path in _legacy_prefs_files():
        try:
            if not path.exists():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        ident = data.get("identity")
        if _valid_identity(ident):
            found.append((path.stat().st_mtime, path.parent, ident))
    if not found:
        return None
    found.sort(key=lambda item: item[0], reverse=True)
    if len(found) > 1:
        names = ", ".join(str(d) for _, d, _ in found)
        print(f"[flixcli] multiple legacy identities ({names}); "
              f"adopting {found[0][1]}", file=sys.stderr)
    mtime, source, ident = found[0]
    adopted = dict(ident)
    adopted["adopted_from"] = str(source)
    adopted.setdefault("created_at", int(mtime * 1000))
    return adopted


def _platform_identity_fields() -> dict:
    if sys.platform == "darwin":
        return {"alias": os.environ.get("USER") or "RelayDesk",
                "deviceModel": "Mac", "os": "macos"}
    if os.name == "nt":
        return {"alias": os.environ.get("COMPUTERNAME", "flixd"),
                "deviceModel": "Windows", "os": "windows"}
    return {"alias": os.environ.get("HOSTNAME") or os.environ.get("USER") or "flixd",
            "deviceModel": "Linux", "os": "linux"}


def load_or_create_identity(store: Store) -> dict:
    """fingerprint (uuid4) + alias; mirrors deviceModal fields.

    Prefs loss used to mint a fresh uuid, so peers saw the same PC twice.
    Now the newest legacy identity is adopted and written back to the
    canonical state dir; a new uuid is only created when none exists.
    """
    p = store.prefs()
    ident = p.get("identity")
    if _valid_identity(ident):
        return ident
    def ensure(prefs: dict) -> dict:
        # Re-check under the lock: another process may have just created it.
        current = prefs.get("identity")
        if _valid_identity(current):
            return prefs
        adopted = _adopt_legacy_identity()
        if adopted:
            prefs["identity"] = adopted
            return prefs
        prefs["identity"] = {
            "fingerprint": str(uuid.uuid4()),
            "deviceType": "desktop",
            "created_at": int(time.time() * 1000),
            **_platform_identity_fields(),
        }
        return prefs

    return store.update_prefs(ensure)["identity"]


def _fresher(row: dict, current: dict) -> bool:
    """True when ``row`` is the freshest announcement of the same host."""
    return ((row.get("seenAt") or 0), (row.get("version") or 0), (row.get("port") or 0)) > (
        (current.get("seenAt") or 0), (current.get("version") or 0), (current.get("port") or 0))
