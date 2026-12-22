"""气泡历史轮询的成本：按时间取最近 N 条要走索引，trust 派生不能是 N+1。

审计项（P1）：`Store.bubbles()` 是 GUI / desktop API / agent 的轮询热点
（`desktop_api` 50 与 100、`agent.py` 200）。原实现有两处成本随**历史条数**
增长而不是随 LIMIT 增长：

1. `ORDER BY b.time DESC LIMIT n` 上没有索引 → 全表扫描 + 临时 B 树排序，
   排完整个历史才取前 n 条（10 万条实测 44.5 ms/次，每轮轮询都付一次）；
2. 每条气泡各调一次 `presence.trust_level()` → `is_paired` + 设备表两次查询，
   LIMIT=200 时就是 400 次 SQL 往返。

这些用例用 10 万条**同 schema** 合成记录（临时库，绝不碰真实用户库）证明：
查询计划用得上 bubble time 索引、每轮轮询的 SQL 语句数是常数级、行数据与插入
一致。不断言绝对耗时 —— 机器快慢不同，查询计划与语句数才是稳定信号。
"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from flixcli import presence
from flixcli.config import Store

# 10 万条：审计里给出的量级，也足以让「全表扫描 vs 走索引」的差别稳定可见。
BUBBLE_ROWS = 100_000


def _file_row(bid: str, name: str) -> tuple:
    """`file_contents` 的一整行（列顺序与 SCHEMA 一致）。"""
    return (bid, "", "", name, "application/octet-stream", name, 1024, None,
            2, 1.0, 0, 0, 0, 1, None, None, None)


class _StoreCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "perf.db")
        # 与真实安装无关的环境健壮性：本机 TEMP 指向一个不可写的 8.3 短路径时，
        # SQLite 建临时 B 树会报 "unable to open database file"。这个 PRAGMA
        # 只决定临时表放哪，不改变查询计划，却让用例不依赖宿主机的临时目录。
        self.store.con.execute("PRAGMA temp_store=MEMORY")

    def tearDown(self):
        self.store.con.close()
        self._tmp.cleanup()

    def _fill(self, rows: int = BUBBLE_ROWS) -> None:
        """同 schema 的合成历史：每 5 条一个文件气泡，其余是文本气泡。"""
        bubbles, texts, files = [], [], []
        for i in range(rows):
            bid = f"b{i:07d}"
            bubbles.append((bid, "fp-a", "fp-me", 0, 1_600_000_000_000 + i, ""))
            if i % 5 == 4:
                files.append(_file_row(bid, f"f{i}.bin"))
            else:
                texts.append((bid, f"msg {i}"))
        with self.store.con:
            self.store.con.executemany(
                "INSERT INTO bubble_entities (id, from_device, to_device, type,"
                " time, group_id) VALUES (?,?,?,?,?,?)", bubbles)
            self.store.con.executemany(
                "INSERT INTO text_contents (id, content) VALUES (?,?)", texts)
            self.store.con.executemany(
                "INSERT INTO file_contents (id, group_id, resource_id, name,"
                " mime_type, name_with_suffix, size, path, state, progress,"
                " speed, width, height, waiting_for_accept, extra, origin_path,"
                " hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", files)

    def _statements(self, call):
        """跑一次 ``call``，返回它实际执行的 SQL（展开参数后的文本）。"""
        seen: list[str] = []
        self.store.con.set_trace_callback(seen.append)
        try:
            result = call()
        finally:
            self.store.con.set_trace_callback(None)
        return result, seen

    def _plan(self, sql: str, args: tuple = ()) -> str:
        rows = self.store.con.execute("EXPLAIN QUERY PLAN " + sql, args)
        return " | ".join(str(row[3]) for row in rows)


class BubbleHistoryPlanTests(_StoreCase):
    """10 万条历史里的 ORDER BY time DESC LIMIT n 必须走索引。"""

    def test_history_poll_plan_uses_bubble_time_index(self):
        self._fill()
        # 用 bubbles() 真正发出的那条 SQL 去 EXPLAIN：不复制查询文本，就不会
        # 出现「测试里的 SQL 有索引、生产里的 SQL 漂移了」这种假绿灯。
        _, stmts = self._statements(lambda: self.store.bubbles(50))
        self.assertTrue(stmts, "bubbles() 没发出任何 SQL")
        plan = self._plan(stmts[0])
        self.assertIn("bubble_entities_time", plan,
                      f"历史轮询没走 bubble time 索引: {plan}")
        self.assertNotIn("TEMP B-TREE", plan,
                         f"历史轮询仍在排序整个历史: {plan}")

    def test_group_history_plan_uses_group_time_index(self):
        self._fill()
        _, stmts = self._statements(lambda: self.store.group_history("g", 50))
        plan = self._plan(stmts[0])
        self.assertIn("bubble_entities_group_time", plan,
                      f"群历史没走 (group_id, time) 索引: {plan}")
        self.assertNotIn("TEMP B-TREE", plan, f"群历史仍在排序: {plan}")

    def test_100k_history_rows_come_back_newest_first_and_intact(self):
        self._fill()
        rows = self.store.bubbles(50)
        self.assertEqual(len(rows), 50)
        expected = [r[0] for r in self.store.con.execute(
            "SELECT id FROM bubble_entities ORDER BY time DESC LIMIT 50")]
        self.assertEqual([r["id"] for r in rows], expected)
        times = [r["time"] for r in rows]
        self.assertEqual(times, sorted(times, reverse=True))
        # 行内容与插入一致：最新一条正好是文件气泡（99999 % 5 == 4），
        # 次新是文本气泡 —— 两个 LEFT JOIN 都没被索引改动影响。
        self.assertEqual(rows[0]["id"], "b0099999")
        self.assertEqual(rows[0]["content"],
                         {"name": "f99999.bin", "size": 1024, "state": 2,
                          "progress": 1.0})
        self.assertEqual(rows[1]["id"], "b0099998")
        self.assertEqual(rows[1]["content"], "msg 99998")


class BubblePollCostTests(_StoreCase):
    """每轮轮询的 SQL 条数必须是常数级，而不是 2 × 气泡数。"""

    def _add_from(self, sender: str, n: int, start: int) -> None:
        for i in range(n):
            self.store.add_text_bubble(f"{sender}-{i}", sender, "fp-me",
                                       f"m{i}", start + i, "")

    def test_poll_statement_count_does_not_scale_with_bubble_count(self):
        # 50 条来自 50 个不同来源：逐条派生就是 1 + 2×50 次 SQL。
        for i in range(50):
            self.store.upsert_device(f"fp-{i}", alias=f"dev{i}",
                                     ip="127.0.0.1")
            self._add_from(f"fp-{i}", 1, 1_000 + i)
        rows, stmts = self._statements(lambda: self.store.bubbles(50))
        self.assertEqual(len(rows), 50)
        self.assertLessEqual(
            len(stmts), 5,
            f"每轮轮询执行了 {len(stmts)} 条 SQL（应为主查询 + 2 条批量查询）：\n"
            + "\n".join(stmts))

    def test_poll_statement_count_is_flat_for_one_sender(self):
        self.store.upsert_device("fp-one", alias="one", ip="127.0.0.1")
        self._add_from("fp-one", 50, 2_000)
        _, stmts = self._statements(lambda: self.store.bubbles(50))
        self.assertLessEqual(len(stmts), 5, f"执行了 {len(stmts)} 条 SQL")

    def test_poll_keeps_trust_semantics(self):
        self.store.upsert_device("fp-ghost", alias="ghost", ip="127.0.0.1")
        self.store.upsert_device("fp-peer", alias="peer", ip="127.0.0.1")
        self.store.add_pair("fp-peer", "0000")
        self.store.add_text_bubble("b-paired", "fp-peer", "fp-me", "a", 1, "")
        self.store.add_text_bubble("b-ghost", "fp-ghost", "fp-me", "b", 2, "")
        self.store.add_text_bubble("b-nobody", "fp-nobody", "fp-me", "c", 3, "")
        trusts = {b["id"]: b["trust"] for b in self.store.bubbles(10)}
        self.assertEqual(trusts, {"b-paired": presence.TRUST_PAIRED,
                                  "b-ghost": presence.TRUST_UNVERIFIED,
                                  "b-nobody": presence.TRUST_UNKNOWN})


class TrustBatchParityTests(_StoreCase):
    """批量派生必须与逐条 `presence.trust_level()` 完全等价（语义不许变）。"""

    def test_batch_matches_per_bubble_helper(self):
        self.store.upsert_device("fp-known", alias="known", ip="127.0.0.1")
        self.store.upsert_device("fp-paired", alias="paired", ip="127.0.0.1")
        self.store.add_pair("fp-paired", "0000")
        senders = ["fp-known", "fp-paired", "fp-nobody", "", "fp-known"]
        batch = self.store.trust_levels(senders)
        for sender in senders:
            self.assertEqual(batch[sender],
                             presence.trust_level(self.store, sender),
                             f"来源 {sender!r} 的批量/逐条结果不一致")

    def test_batch_accepts_empty_and_odd_input(self):
        self.assertEqual(self.store.trust_levels([]), {})
        # None / "" 都归一到「空指纹」→ unknown（`bubbles()` 里 from 为空就是
        # 这个语义，`str(frm or "")`）。空指纹不碰数据库。
        self.assertEqual(self.store.trust_levels(iter(["", None])),
                         {"": presence.TRUST_UNKNOWN})

    def test_batch_never_raises_on_a_broken_connection(self):
        # 读侧派生跑在 GUI 渲染路径上：数据库瞬时锁住只能让角标退化成
        # unverified，不能把聊天列表打断。
        class _Broken(Store):
            pass

        broken = _Broken.__new__(_Broken)

        class _NoCon:
            @property
            def execute(self, *_a, **_k):
                raise sqlite3.OperationalError("database is locked")

        broken.con = _NoCon()
        self.assertEqual(broken.trust_levels(["fp-x"]),
                         {"fp-x": presence.TRUST_UNVERIFIED})


class LegacyStoreMigrationTests(unittest.TestCase):
    """老库原地补索引：只多一个索引，历史行一条不动。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self._tmp.cleanup()

    def test_reopen_adds_indexes_without_losing_history(self):
        path = Path(self._tmp.name) / "legacy.db"
        store = Store(path)
        store.con.execute("PRAGMA temp_store=MEMORY")
        with store.con:
            store.con.executemany(
                "INSERT INTO bubble_entities (id, from_device, to_device, type,"
                " time, group_id) VALUES (?,?,?,?,?,?)",
                [(f"L{i:04d}", "fp-a", "fp-me", 0, 1000 + i, "g1")
                 for i in range(2000)])
        # 模拟升级前的老库：没有气泡索引。
        with store.con:
            store.con.execute("DROP INDEX IF EXISTS bubble_entities_time")
            store.con.execute("DROP INDEX IF EXISTS bubble_entities_group_time")
        before = store.con.execute(
            "SELECT COUNT(*) FROM bubble_entities").fetchone()[0]
        store.con.close()

        reopened = Store(path)
        try:
            after = reopened.con.execute(
                "SELECT COUNT(*) FROM bubble_entities").fetchone()[0]
            names = {row[0] for row in reopened.con.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
                " AND tbl_name='bubble_entities'")}
            self.assertEqual((before, after), (2000, 2000))
            self.assertIn("bubble_entities_time", names)
            self.assertIn("bubble_entities_group_time", names)
            self.assertEqual(len(reopened.bubbles(5)), 5)
        finally:
            reopened.con.close()


if __name__ == "__main__":
    unittest.main()
