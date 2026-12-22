"""地址自愈限频（审计 R1）与 ``_heal_peer_ip`` 契约（审计 R2）的回归。

背景：``server._identify_peer`` 在身份成立后会把来源地址写回 ``persistence_devices``。
README 曾声称这条自愈「每小时最多 3 次」，而代码里没有任何限制 —— 同网段主机只要
知道公开的 fingerprint 就能持续抖动某台设备的记录地址（把后续基础通道流量引到
自己这里，或让那台设备长期不可达）。本文件钉住三件事：

  a. ``ratelimit.HealLimiter`` 的语义：小时配额 / 最小间隔 / 失败指数退避封顶 /
     成功清零退避；
  b. 集成层：被限频时设备表**不**改写、日志出现 ``heal_suppressed``，但业务照旧
     继续（绝不因为没写库就 403）；
  c. **安全铁律**：限频器只减少写库，绝不改变验签结论 —— 坏签名 / 重放仍然 403，
     哪怕此刻恰好有一次自愈被限频器拦着。

测试全部用假时钟推进时间（``HealLimiter(clock=...)``），绝不 ``time.sleep``；
集成层走真实 ``make_app`` + aiohttp TestServer，用临时库，不碰真实安装。
"""
from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
import uuid
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from flixcli import model, ratelimit, secure_channel, server
from flixcli.config import Store

ME = "11111111-1111-4111-8111-111111111111"
PEER = "22222222-2222-4222-8222-222222222222"
SECRET = "0123456789abcdef" * 4
WRONG_SECRET = "fedcba9876543210" * 4
# 配对时记录的地址（模拟漂移前的旧值）；TestClient 的来源恒为 127.0.0.1。
STALE_IP = "192.168.137.1"


class _FakeClock:
    """可推进的假时钟：测试靠它模拟一小时 / 退避，不靠 sleep。"""

    def __init__(self, start: float = 1000.0):
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class _Store:
    """仅用于注册表隔离用例：能被弱引用就够（真实 Store 也是普通对象）。"""


# --- a. 限频器语义 ---------------------------------------------------------
class HealLimiterTests(unittest.TestCase):
    def test_first_three_heals_ok_then_hourly_cap(self):
        """假时钟下前 3 次 ok，第 4 次 hourly_cap；被拦不消耗配额。"""
        clock = _FakeClock()
        limiter = ratelimit.HealLimiter(clock=clock)
        self.assertEqual(limiter.allow(), (True, ratelimit.OK))
        limiter.record(True)
        for _ in range(2):
            clock.advance(60)
            self.assertEqual(limiter.allow(), (True, ratelimit.OK))
            limiter.record(True)
        clock.advance(60)
        self.assertEqual(limiter.allow(), (False, ratelimit.HOURLY_CAP))
        # 拦截本身不占配额：整点滑出窗口后立刻恢复，不会被自己的拒绝喂死。
        clock.advance(ratelimit.WINDOW_S)
        self.assertEqual(limiter.allow(), (True, ratelimit.OK))
        self.assertEqual(limiter.snapshot()["suppressed"], 1)

    def test_second_heal_inside_min_interval_is_cooled_down(self):
        """``min_interval_s`` 内的第二次写回是 cooldown，过了边界就放行。"""
        clock = _FakeClock()
        limiter = ratelimit.HealLimiter(clock=clock)
        self.assertEqual(limiter.allow(), (True, ratelimit.OK))
        limiter.record(True)
        clock.advance(59)
        self.assertEqual(limiter.allow(), (False, ratelimit.COOLDOWN))
        clock.advance(1)
        self.assertEqual(limiter.allow(), (True, ratelimit.OK))

    def test_failure_backoff_doubles_and_caps_at_900s(self):
        """失败退避 60 -> 120 -> 240 -> 480 -> 900，之后封顶不再增长。"""
        clock = _FakeClock()
        # 放大小时配额，把这条用例的变量隔离到「退避」一个维度上。
        limiter = ratelimit.HealLimiter(max_per_hour=100, clock=clock)
        for expected in (60.0, 120.0, 240.0, 480.0, 900.0, 900.0):
            self.assertEqual(limiter.allow(), (True, ratelimit.OK), expected)
            limiter.record(False)
            self.assertAlmostEqual(limiter.snapshot()["next_allowed_at_s"],
                                   expected, delta=1e-6,
                                   msg=f"失败退避应为 {expected}s")
            # 差一秒仍然被拦：退避是硬间隔，不是「大概」。
            clock.advance(expected - 1)
            self.assertEqual(limiter.allow(), (False, ratelimit.COOLDOWN))
            clock.advance(1)
        self.assertEqual(limiter.snapshot()["attempts"], 6)

    def test_success_clears_backoff_but_still_counts_against_the_hour(self):
        """成功清零退避，但**不**清小时窗口：成功写库同样占配额。"""
        clock = _FakeClock()
        limiter = ratelimit.HealLimiter(clock=clock)  # 3/hour
        self.assertEqual(limiter.allow(), (True, ratelimit.OK))
        limiter.record(False)                          # 退避 60
        clock.advance(60)
        self.assertEqual(limiter.allow(), (True, ratelimit.OK))
        limiter.record(False)                          # 退避 120
        clock.advance(120)
        self.assertEqual(limiter.allow(), (True, ratelimit.OK))
        limiter.record(True)                           # 成功：退避清零
        # 退避清零后「冷却」只剩 60s，但三条获准仍占满小时配额：真实等待是最早
        # 那条 grant（t=1000）滑出窗口 —— 3600-(1000+180)=3420s。快照必须报这个数，
        # 否则运维视图会把「配额用尽」看成「马上就好」。
        self.assertAlmostEqual(limiter.snapshot()["next_allowed_at_s"], 3420.0,
                               delta=1e-6)
        clock.advance(60)
        self.assertEqual(limiter.allow(), (False, ratelimit.HOURLY_CAP),
                         "成功写库也占小时配额，不能靠「成功一次」洗掉计数")

    def test_snapshot_reports_attempts_suppressed_and_wait(self):
        """snapshot() 字段正确：attempts / suppressed / next_allowed_at_s（剩余秒）。"""
        clock = _FakeClock()
        limiter = ratelimit.HealLimiter(clock=clock)
        self.assertEqual(set(limiter.snapshot()),
                         {"attempts", "suppressed", "next_allowed_at_s"})
        self.assertEqual(limiter.snapshot()["next_allowed_at_s"], 0.0,
                         "从没拦过/写过时应当立刻可写")
        limiter.allow()
        limiter.record(True)
        clock.advance(10)
        snap = limiter.snapshot()
        self.assertEqual(snap["attempts"], 1)
        self.assertEqual(snap["suppressed"], 0)
        self.assertAlmostEqual(snap["next_allowed_at_s"], 50.0, delta=1e-6)
        limiter.allow()                                # cooldown -> suppressed
        snap = limiter.snapshot()
        self.assertEqual(snap["suppressed"], 1)
        self.assertEqual(snap["attempts"], 1, "被拦的尝试不算 attempts")

    def test_limiters_are_isolated_per_store_and_per_fingerprint(self):
        """限频状态按「库 + 指纹」隔离：生产等价于按指纹，测试用例互不污染。"""
        store_a, store_b = _Store(), _Store()
        clock = _FakeClock()
        first = ratelimit.limiter_for(store_a, "fp1", clock=clock)
        self.assertIs(first, ratelimit.limiter_for(store_a, "fp1", clock=clock))
        self.assertIsNot(first, ratelimit.limiter_for(store_b, "fp1"))
        self.assertIsNot(first, ratelimit.limiter_for(store_a, "fp2"))
        for _ in range(3):
            self.assertTrue(first.allow()[0])
            clock.advance(60)                    # 配额外的间隔不算：只耗小时配额
        self.assertFalse(first.allow()[0])
        self.assertTrue(ratelimit.limiter_for(store_b, "fp1").allow()[0],
                        "一个库的配额用光不得影响另一个库")

    def test_signed_and_paired_quotas_never_share_a_budget(self):
        """验签自愈与未签名兼容路径各有一本额度：刷兼容路径不得饿死验签路径。

        这是审计缺陷的正面回归：未签名兼容路径只要求「已配对 + 私有来源」，
        同网段知道公开 fingerprint 的主机可以反复触发；若它与验签路径共用额度，
        攻击者把额度刷光就能让合法设备在真换地址时再也修不回来。
        """
        store = _Store()
        clock = _FakeClock()
        # 默认通道就是验签通道（键保持裸指纹，旧调用方与运维视图不变）。
        signed = ratelimit.limiter_for(store, "fp", clock=clock)
        self.assertIs(signed, ratelimit.limiter_for(
            store, "fp", channel=ratelimit.CHANNEL_SIGNED))
        paired = ratelimit.limiter_for(store, "fp",
                                       channel=ratelimit.CHANNEL_PAIRED,
                                       clock=clock)
        self.assertIsNot(paired, signed, "两条通道必须是不同的限频器实例")
        for _ in range(3):
            self.assertEqual(paired.allow(), (True, ratelimit.OK))
            clock.advance(60)
        self.assertEqual(paired.allow(), (False, ratelimit.HOURLY_CAP))
        self.assertEqual(signed.allow(), (True, ratelimit.OK),
                         "兼容通道配额打光后，验签通道必须仍有自己的额度")
        self.assertEqual(signed.snapshot()["suppressed"], 0,
                         "一个通道的拦截不得记到另一个通道头上")
        self.assertGreaterEqual(paired.snapshot()["suppressed"], 1)

    def test_snapshot_wait_covers_the_hourly_cap_not_just_cooldown(self):
        """配额用尽时 next_allowed_at_s 必须等到最早一条 grant 滑出窗口。

        旧实现只算 cooldown/backoff：配额满、冷却早已过去时它谎报 0，运维视图因此
        把「配额用尽」误读成「马上就好」。
        """
        clock = _FakeClock()
        limiter = ratelimit.HealLimiter(clock=clock)   # 3/hour，min_interval 60
        for _ in range(3):
            self.assertEqual(limiter.allow(), (True, ratelimit.OK))
            limiter.record(True)
            clock.advance(60)                          # grants: 1000 / 1060 / 1120
        clock.advance(3500 - 1180)                     # now = 3500，冷却早过了
        self.assertAlmostEqual(limiter.snapshot()["next_allowed_at_s"], 1100.0,
                               delta=1e-6,
                               msg="必须等到最早一条 grant（1000）滑出 1 小时窗口")
        self.assertEqual(limiter.allow(), (False, ratelimit.HOURLY_CAP))
        clock.advance(1099)
        self.assertAlmostEqual(limiter.snapshot()["next_allowed_at_s"], 1.0,
                               delta=1e-6)
        clock.advance(1)
        self.assertEqual(limiter.snapshot()["next_allowed_at_s"], 0.0,
                         "最早一条 grant 滑出窗口后应当立刻可写")
        self.assertEqual(limiter.allow(), (True, ratelimit.OK))


# --- b/c. 集成层：真实 make_app + 临时库 -----------------------------------
class _Receiver:
    def __init__(self, root: Path, *, peer_ip: str = STALE_IP,
                 secret: str | None = None):
        self.store = Store(root / "db.sqlite")
        (root / "downloads").mkdir(exist_ok=True)
        self.store.set_pref("saveDir", str(root / "downloads"))
        self.store.upsert_device(PEER, alias="PHONE", ip=peer_ip, port=8891)
        self.store.add_pair(PEER, "1234")
        if secret:
            self.store.set_pair_secret(PEER, secret)
        app = server.make_app(self.store, {"fingerprint": ME, "alias": "me"},
                              lambda *_: None)
        self.client = TestClient(TestServer(app))

    async def start(self):
        await self.client.start_server()
        return self

    async def close(self):
        await self.client.close()
        self.store.close()

    def bubble(self, text: str = "hello") -> dict:
        return {"id": str(uuid.uuid4()), "from": PEER, "to": ME,
                "type": model.BUBBLE_TEXT, "time": 1, "groupId": "",
                "content": text}

    def recorded_ip(self) -> str:
        row = self.store.con.execute(
            "SELECT COALESCE(ip,'') FROM persistence_devices WHERE fingerprint=?",
            (PEER,)).fetchone()
        return row[0] if row else ""

    def force_drift(self) -> None:
        """把记录地址改回旧值，模拟「地址又一次漂移」。"""
        self.store.con.execute(
            "UPDATE persistence_devices SET ip=? WHERE fingerprint=?",
            (STALE_IP, PEER))
        self.store.con.commit()

    def signed(self, body: bytes, *, secret: str = SECRET,
               path: str = "/bubble") -> dict[str, str]:
        return {**secure_channel.signature_headers(
                    secret, method="POST", path=path, body=body,
                    fingerprint=PEER),
                "Content-Type": "application/json"}


class HealLimiterIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        secure_channel.NONCES.clear()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._receivers: list[_Receiver] = []

    async def asyncTearDown(self):
        for receiver in self._receivers:
            await receiver.close()
        self._receivers.clear()
        secure_channel.NONCES.clear()
        self._tmp.cleanup()

    async def _start(self, name: str = "main", **kwargs) -> _Receiver:
        root = self.root / name
        root.mkdir(exist_ok=True)
        receiver = await _Receiver(root, **kwargs).start()
        self._receivers.append(receiver)
        return receiver

    async def test_suppressed_heal_keeps_the_device_table_and_logs_heal_suppressed(self):
        """窗口内第二次漂移被拦：不算 ip、日志有 heal_suppressed、业务仍是 200。"""
        receiver = await self._start()  # 没有共享密钥 -> 走「配对 + 私有来源」分支
        with contextlib.redirect_stderr(io.StringIO()) as captured:
            first = await receiver.client.post("/bubble",
                                               json=receiver.bubble("one"))
            self.assertEqual(first.status, 200, await first.text())
            self.assertEqual(receiver.recorded_ip(), "127.0.0.1",
                             "第一次漂移应当写回来源地址")
            receiver.force_drift()
            second = await receiver.client.post("/bubble",
                                                json=receiver.bubble("two"))
            log = captured.getvalue()
        self.assertEqual(second.status, 200, await second.text())
        self.assertEqual(receiver.recorded_ip(), STALE_IP,
                         "被限频时不得改写 persistence_devices.ip")
        self.assertEqual(len(receiver.store.bubbles()), 2,
                         "限频只影响写库，不影响业务处理")
        self.assertIn("[trust] heal_suppressed channel=paired reason=cooldown", log)
        self.assertIn(f"fp={PEER[:8]}", log)

    async def test_hourly_cap_suppresses_the_fourth_heal_but_not_the_message(self):
        """配额用尽（第三次之后的写回）：日志 reason=hourly_cap，消息照常入库。"""
        receiver = await self._start()
        # 这个 peer 没有共享密钥，请求走的是**兼容通道**；把该通道的小时配额用光
        # （间隔 60s 一步步走过去）。验签通道的额度不参与、也不受影响。
        clock = _FakeClock()
        limiter = ratelimit.limiter_for(receiver.store, PEER,
                                        channel=ratelimit.CHANNEL_PAIRED,
                                        clock=clock)
        for _ in range(3):
            self.assertTrue(limiter.allow()[0])
            clock.advance(60)
        with contextlib.redirect_stderr(io.StringIO()) as captured:
            response = await receiver.client.post("/bubble",
                                                  json=receiver.bubble("capped"))
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(receiver.recorded_ip(), STALE_IP,
                         "配额用尽时不得改写设备表")
        self.assertEqual(len(receiver.store.bubbles()), 1)
        self.assertIn("[trust] heal_suppressed channel=paired reason=hourly_cap",
                      captured.getvalue())

    async def test_unsigned_lan_traffic_cannot_starve_the_signed_heal_quota(self):
        """未签名兼容路径刷满配额后，验签自愈仍必须能写回地址（审计缺陷回归）。

        攻击面不对称：兼容路径只要「已配对 + 私有来源」就能触发，同网段知道公开
        fingerprint 的主机可以反复刷；验签路径要真持共享密钥。共用一本额度时，
        攻击者把前者刷光就等于让后者在真换地址时永远修不回来。
        日志同时钉住 ``[trust]`` 前缀与 ``channel=`` / ``reason=`` 标注。
        """
        receiver = await self._start("starvation", secret=SECRET)
        clock = _FakeClock()
        paired = ratelimit.limiter_for(receiver.store, PEER,
                                       channel=ratelimit.CHANNEL_PAIRED,
                                       clock=clock)
        for _ in range(3):
            self.assertTrue(paired.allow()[0])
            clock.advance(60)
        receiver.force_drift()
        # 未签名请求：本该由兼容通道自愈，但它的配额已经被打光。
        with contextlib.redirect_stderr(io.StringIO()) as captured:
            unsigned = await receiver.client.post("/bubble",
                                                  json=receiver.bubble("lan"))
            unsigned_detail = await unsigned.text()
            unsigned_log = captured.getvalue()
        self.assertEqual(unsigned.status, 200, unsigned_detail)
        self.assertEqual(receiver.recorded_ip(), STALE_IP,
                         "兼容通道额度用尽时同样不写库")
        self.assertIn("[trust] heal_suppressed channel=paired reason=hourly_cap",
                      unsigned_log)
        # 验签请求：自己的额度完好，必须仍然写回新地址 —— 这才是被泄露的那段额度。
        body = model.dumps(receiver.bubble("signed"))
        with contextlib.redirect_stderr(io.StringIO()) as captured:
            signed = await receiver.client.post("/bubble", data=body,
                                                headers=receiver.signed(body))
            signed_detail = await signed.text()
            signed_log = captured.getvalue()
        self.assertEqual(signed.status, 200, signed_detail)
        self.assertEqual(receiver.recorded_ip(), "127.0.0.1",
                         "兼容通道配额用尽不得影响验签通道的自愈")
        self.assertIn("address self-healed by signature", signed_log)
        self.assertIn("channel=signed", signed_log)
        # 验签通道随后进入冷却：抑制日志同样带 [trust] 前缀与 channel/reason。
        receiver.force_drift()
        body2 = model.dumps(receiver.bubble("signed-again"))
        with contextlib.redirect_stderr(io.StringIO()) as captured:
            cooled = await receiver.client.post("/bubble", data=body2,
                                                headers=receiver.signed(body2))
            cooled_detail = await cooled.text()
            cooled_log = captured.getvalue()
        self.assertEqual(cooled.status, 200, cooled_detail)
        self.assertEqual(receiver.recorded_ip(), STALE_IP)
        self.assertIn("[trust] heal_suppressed channel=signed reason=cooldown",
                      cooled_log)

    async def test_bad_signature_is_still_refused_403_regardless_of_the_limiter(self):
        """安全回归：坏签名仍然 403 bad-signature，限频器不参与验签结论。"""
        receiver = await self._start("badsig", secret=SECRET)
        body = model.dumps(receiver.bubble("forged"))
        response = await receiver.client.post(
            "/bubble", data=body,
            headers=receiver.signed(body, secret=WRONG_SECRET))
        detail = await response.text()
        self.assertEqual(response.status, 403, detail)
        self.assertIn(secure_channel.BAD_SIGNATURE, detail)
        self.assertEqual(receiver.recorded_ip(), STALE_IP,
                         "验签失败的请求绝不能顺手改写地址")
        self.assertEqual(receiver.store.bubbles(), [],
                         "验签失败的气泡不得入库")

    async def test_suppressed_heal_does_not_downgrade_a_bad_signature_to_trust(self):
        """最危险的一种组合：限频器正在拦自愈时，坏签名也必须 403。

        如果实现把限频判定放到验签之前、或让「不写库」的分支绕过验签，攻击者只要
        先刷满配额就能把坏签名请求挤进放行路径 —— 这条用例就是钉住那个洞。
        """
        receiver = await self._start("suppressed-badsig", secret=SECRET)
        # 先正常签一次名：身份成立 + 自愈写回（限频器记一次成功、进入冷却）。
        good_body = model.dumps(receiver.bubble("good"))
        good = await receiver.client.post("/bubble", data=good_body,
                                          headers=receiver.signed(good_body))
        self.assertEqual(good.status, 200, await good.text())
        self.assertEqual(receiver.recorded_ip(), "127.0.0.1")
        receiver.force_drift()
        # 此刻限频器处于 cooldown：任何漂移写回都会被拦。坏签名请求仍必须失败。
        bad_body = model.dumps(receiver.bubble("forged"))
        bad = await receiver.client.post("/bubble", data=bad_body,
                                         headers=receiver.signed(bad_body,
                                                                 secret=WRONG_SECRET))
        bad_detail = await bad.text()
        self.assertEqual(bad.status, 403, bad_detail)
        self.assertIn(secure_channel.BAD_SIGNATURE, bad_detail)
        self.assertEqual(receiver.recorded_ip(), STALE_IP,
                         "坏签名请求不得改写设备表")
        self.assertEqual(len(receiver.store.bubbles()), 1,
                         "只有那条合法签名写的气泡在库里")

    async def test_replayed_request_is_still_403_after_a_heal(self):
        """重放（nonce 复用）在自愈之后仍然 403：限频器不改判定顺序。"""
        receiver = await self._start("replay", secret=SECRET)
        body = model.dumps(receiver.bubble("replayed"))
        headers = receiver.signed(body)
        first = await receiver.client.post("/bubble", data=body, headers=headers)
        self.assertEqual(first.status, 200, await first.text())
        replay = await receiver.client.post("/bubble", data=body, headers=headers)
        detail = await replay.text()
        self.assertEqual(replay.status, 403, detail)
        self.assertIn(secure_channel.REPLAYED_NONCE, detail)


if __name__ == "__main__":
    unittest.main()
