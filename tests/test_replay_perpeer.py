"""按 peer 隔离的重放防护：一个 peer 灌请求不能把别的 peer 的 nonce 挤掉。

v2.7.1 用的是全局 LRU（capacity=20000），任意一个**已配对** peer 都能靠灌签名
请求把别人的 nonce 记录挤出去，于是在 300 秒窗口内，被挤掉的那条请求可以被
重放（无 TLS 时重放的前提是能嗅探，局域网里成立）。

这里钉住三件事：
  1. 桶隔离：A 灌满自己的桶，B 的 nonce 仍然有效；
  2. 时间高水位：同一个 peer 的请求时间明显倒退（早于见过的最大值 - 窗口）
     即便 nonce 全新也判重放；
  3. 有界：单个 peer 的桶不会无限长，也不会拖垮进程。
"""
from __future__ import annotations

import unittest

from flixcli.secure_channel import TIMESTAMP_WINDOW_S, NonceCache


class PerPeerNonceTests(unittest.TestCase):
    def test_peer_a_flood_does_not_evict_peer_b(self):
        cache = NonceCache(capacity_per_peer=64)
        self.assertTrue(cache.check_and_store("BBBB", "b-nonce-1", 1_000_000))
        # A 灌 500 条，远超它自己的桶容量
        for i in range(500):
            self.assertTrue(cache.check_and_store("AAAA", f"a-{i}", 1_000_000))
        # B 的那条仍然「已经用过」——没有被 A 挤掉
        self.assertFalse(cache.check_and_store("BBBB", "b-nonce-1", 1_000_000),
                         "A 的洪泛不得挤掉 B 的 nonce 记录")

    def test_a_capacity_is_bounded(self):
        cache = NonceCache(capacity_per_peer=64)
        for i in range(1000):
            cache.check_and_store("AAAA", f"n-{i}", 1_000_000)
        self.assertLessEqual(len(cache), 64, "单 peer 的桶必须是有界的")

    def test_repeated_nonce_is_rejected(self):
        cache = NonceCache()
        self.assertTrue(cache.check_and_store("AAAA", "same", 1_000_000))
        self.assertFalse(cache.check_and_store("AAAA", "same", 1_000_000))

    def test_timestamp_rollback_is_replayed(self):
        cache = NonceCache()
        now = 2_000_000
        self.assertTrue(cache.check_and_store("AAAA", "n1", now))
        # 时间倒退超过窗口：即便 nonce 是新的也拒绝
        stale = now - TIMESTAMP_WINDOW_S - 10
        self.assertFalse(cache.check_and_store("AAAA", "n2", stale),
                         "明显倒退的时间戳应按重放拒绝")
        # 窗口内的小幅抖动仍然允许
        self.assertTrue(cache.check_and_store("AAAA", "n3", now - 5))

    def test_empty_nonce_rejected(self):
        cache = NonceCache()
        self.assertFalse(cache.check_and_store("AAAA", "", 1_000_000))

    def test_peer_count_is_bounded(self):
        cache = NonceCache(capacity_per_peer=8, max_peers=8)
        for i in range(40):
            cache.check_and_store(f"peer-{i}", "n", 1_000_000)
        self.assertLessEqual(cache.peers(), 8, "分桶数必须有上限")


if __name__ == "__main__":
    unittest.main()
