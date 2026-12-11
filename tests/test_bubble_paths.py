"""File bubbles must carry the landed path, otherwise the UI cannot show images."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from flixcli.config import Store


class SentFileRecordTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "relaydesk.db")

    def tearDown(self):
        self.store.con.close()
        self._tmp.cleanup()

    def test_sent_file_shows_up_with_its_path(self):
        from flixcli.desktop_api import _record_sent_file
        src = Path(self._tmp.name) / "photo.png"
        src.write_bytes(b"x")
        _record_sent_file(self.store, {"fingerprint": "fp-me"},
                          {"id": "bid-1", "name": "photo.png", "size": 1,
                           "to": "fp-peer"}, str(src))
        bubble = {b["id"]: b for b in self.store.bubbles(10)}["bid-1"]
        self.assertEqual(bubble["from"], "fp-me")
        self.assertEqual(bubble["to"], "fp-peer")
        self.assertEqual(bubble["content"]["path"], str(src))


class BubblePathTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "relaydesk.db")

    def tearDown(self):
        self.store.con.close()
        self._tmp.cleanup()

    def _add(self, bid: str, name: str, path: str | None, state: int = 2):
        self.store.con.execute(
            "INSERT INTO bubble_entities (id, from_device, to_device, type, time)"
            " VALUES (?,?,?,?,?)", (bid, "fp-a", "fp-me", 3, 1))
        self.store.con.execute(
            "INSERT INTO file_contents (id, name, mime_type, name_with_suffix, size,"
            " state, progress, path, width, height) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (bid, name, "image/png", name, 100, state, 1.0, path, 0, 0))
        self.store.con.commit()

    def test_landed_file_exposes_path(self):
        self._add("a", "shot.png", "C:/x/shot.png")
        content = {b["id"]: b for b in self.store.bubbles(10)}["a"]["content"]
        self.assertEqual(content["path"], "C:/x/shot.png")
        self.assertEqual(content["name"], "shot.png")
        self.assertEqual(content["state"], 2)

    def test_unlanded_file_has_no_path(self):
        self._add("b", "big.zip", None, state=1)
        content = {b["id"]: b for b in self.store.bubbles(10)}["b"]["content"]
        self.assertNotIn("path", content)


class BubbleTrustTests(unittest.TestCase):
    """v2.9.0 P0-2：`bubbles()` 必须透出来源可信级，且它是**读侧派生**的。

    未配对但已登记地址的来源发来的文本会被收下（官方桌面端没有配对入口），
    所以历史/API 必须能区分它 —— 否则用户以为那是可信设备发的。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "relaydesk.db")

    def tearDown(self):
        self.store.con.close()
        self._tmp.cleanup()

    def _add_text(self, bid: str, sender: str, text: str = "hi"):
        self.store.add_text_bubble(bid, sender, "fp-me", text, 1, "")

    def test_unverified_sender_is_flagged_in_history(self):
        self.store.upsert_device("fp-ghost", alias="ghost", ip="127.0.0.1")
        self._add_text("b-1", "fp-ghost")
        row = {b["id"]: b for b in self.store.bubbles(10)}["b-1"]
        self.assertEqual(row["trust"], "unverified")

    def test_paired_sender_is_paired_and_upgrades_retroactively(self):
        self.store.upsert_device("fp-peer", alias="peer", ip="127.0.0.1")
        self._add_text("b-2", "fp-peer")
        self.assertEqual({b["id"]: b for b in self.store.bubbles(10)}["b-2"]["trust"],
                         "unverified")
        # 配对之后，同一条历史消息的 trust 立刻升级 —— 这就是「派生而非入库」
        # 的意义：不会留下永久错误的旧标记。
        self.store.add_pair("fp-peer", "0000")
        self.assertEqual({b["id"]: b for b in self.store.bubbles(10)}["b-2"]["trust"],
                         "paired")

    def test_unknown_sender_is_unknown(self):
        self._add_text("b-3", "fp-nobody")
        self.assertEqual({b["id"]: b for b in self.store.bubbles(10)}["b-3"]["trust"],
                         "unknown")

    def test_sqlite_error_never_breaks_the_bubble_list(self):
        """读侧派生不能把聊天列表打断：DB 报错时退化成 `unverified` 而不是抛。

        `trust_level()` 跑在 GUI 的渲染路径上（`Store.bubbles()` 里），而两个实例
        共用一个 state 目录、WAL checkpoint、杀毒软件句柄都会造成瞬时
        `sqlite3.OperationalError: database is locked`。坏掉的表现只能是「这条消息
        多一个未验证角标」，不能是「整个聊天列表空掉」。
        """
        from flixcli import presence

        class _Broken:
            def is_paired(self, _fp):
                raise sqlite3.OperationalError("database is locked")

        self.assertEqual(presence.trust_level(_Broken(), "fp-x"), "unverified")

        class _BrokenQuery:
            def is_paired(self, _fp):
                return False

            @property
            def con(self):
                raise sqlite3.OperationalError("database is locked")

        self.assertEqual(presence.trust_level(_BrokenQuery(), "fp-x"),
                         "unverified")
        # 空指纹不会去碰数据库
        self.assertEqual(presence.trust_level(_Broken(), ""), "unknown")


if __name__ == "__main__":
    unittest.main()
