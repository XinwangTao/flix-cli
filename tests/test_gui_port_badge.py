"""设备通道端口降级徽标：8891 被占用时状态栏必须看得出来（offscreen）。

v2.10 验收点：`/api/overview` 的 `ports.device.degraded` 为真时状态栏常驻一条
「仅发送模式」提示，恢复 `ok` 时提示必须消失。为什么值得测：入站 /bubble、
/file、/intent 全不可达时界面仍是「一切正常」，这是用户报「设备时有时无」却
查不出原因的那条路径；而「清掉提示」这一半最容易漏，漏了就等于永远报警。
"""
from __future__ import annotations

import os
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    import PySide6  # noqa: F401
except ImportError:  # GUI 是可选依赖，基础环境（CI）里跳过
    raise unittest.SkipTest("PySide6 not installed")

from PySide6.QtWidgets import QApplication  # noqa: E402

import flixcli.gui as gui  # noqa: E402

APP = QApplication.instance() or QApplication([])

ME = "fp-me"


def port_state(**overrides) -> dict:
    """`bindcheck.check_port` / `desktop_api._device_port_state` 的返回形状。"""
    state = {"state": "in_use_foreign", "port": 8891, "owner_pid": 15516,
             "owner_name": "", "degraded": True}
    state.update(overrides)
    return state


def overview(ports=None, **overrides) -> dict:
    payload = {
        "self": {"id": ME, "alias": "me", "port": 8891},
        "devices": [],
        "groups": [],
        "adb": {"devices": []},
        "media": {"sessions": []},
        "settings": {},
        "bubbles": [],
    }
    if ports is not None:
        payload["ports"] = ports
    payload.update(overrides)
    return payload


class PortBadgeTests(unittest.TestCase):
    def setUp(self):
        # 窗口起来时会探测本机服务、自动拉起 daemon —— 单测里全部短路，
        # 只留下 apply_overview 这条要验证的链路。
        patches = [
            mock.patch.object(gui.LocalApi, "discover",
                              staticmethod(lambda port=0: None)),
            mock.patch.object(gui.MainWindow, "start_local_daemon",
                              lambda self: None),
            mock.patch.object(gui.MainWindow, "_discovery_done",
                              lambda self, found: None),
            mock.patch.object(gui.MainWindow, "load_snapshot",
                              lambda self, call_id: None),
            mock.patch.object(gui.MainWindow, "refresh", lambda self: None),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.window = gui.MainWindow(19998)
        self.window.timer.stop()
        self.window.offline_mode = False
        self.window.resize(1000, 620)
        self.window.show()
        APP.processEvents()

    def tearDown(self):
        self.window.close()
        self.window.deleteLater()
        APP.processEvents()

    # -- helpers ---------------------------------------------------------
    def badge(self):
        return self.window.port_badge

    def badge_text(self) -> str:
        return self.badge().text()

    def badge_shown(self) -> bool:
        # isHidden() 只看「有没有被显式藏起来」，不依赖窗口是否真的在屏上。
        return bool(self.badge_text()) and not self.badge().isHidden()

    # -- 文案：按占用者区分 ----------------------------------------------
    def test_official_flix_owner_is_named(self):
        self.window.apply_overview(
            overview({"device": port_state(owner_name="flix.exe")}))
        text = self.badge_text()
        self.assertIn("官方 Flix", text)
        self.assertIn("仅发送模式", text)
        self.assertIn("8891", text)
        self.assertTrue(self.badge_shown())

    def test_other_relaydesk_instance_is_named(self):
        self.window.apply_overview(
            overview({"device": port_state(owner_name="RelayDesk.exe")}))
        text = self.badge_text()
        self.assertIn("另一个 RelayDesk", text)
        self.assertIn("仅发送模式", text)
        self.assertTrue(self.badge_shown())

    def test_unknown_owner_still_warns_without_crashing(self):
        self.window.apply_overview(
            overview({"device": port_state(owner_name="")}))
        text = self.badge_text()
        self.assertIn("被占用", text)
        self.assertIn("仅发送模式", text)
        # 不知道是谁也要说清楚「去关哪个进程」这条路还没走到。
        self.assertIn("未知进程", self.badge().toolTip())

    def test_tooltip_carries_owner_pid_and_recovery_hint(self):
        self.window.apply_overview(overview({"device": port_state(
            owner_name="RelayDesk.exe", owner_pid=4242)}))
        tip = self.badge().toolTip()
        self.assertIn("RelayDesk.exe", tip)
        self.assertIn("4242", tip)
        self.assertIn("腾出端口后重启 serve", tip)

    def test_port_number_comes_from_payload(self):
        self.window.apply_overview(
            overview({"device": port_state(port=18991,
                                           owner_name="flix.exe")}))
        self.assertIn("18991", self.badge_text())

    # -- 恢复：最容易漏掉的一半 -------------------------------------------
    def test_ok_state_clears_the_badge(self):
        self.window.apply_overview(
            overview({"device": port_state(state="ok", degraded=False,
                                           owner_pid=None, owner_name="")}))
        self.assertEqual(self.badge_text(), "")
        self.assertTrue(self.badge().isHidden())
        self.assertEqual(self.badge().toolTip(), "")

    def test_in_use_self_clears_the_badge(self):
        self.window.apply_overview(
            overview({"device": port_state(state="in_use_self", degraded=False,
                                           owner_name="RelayDesk.exe")}))
        self.assertTrue(self.badge().isHidden())

    def test_degraded_then_ok_removes_the_badge(self):
        self.window.apply_overview(
            overview({"device": port_state(owner_name="flix.exe")}))
        self.assertTrue(self.badge_shown())
        self.window.apply_overview(
            overview({"device": port_state(state="ok", degraded=False)}))
        self.assertEqual(self.badge_text(), "")
        self.assertTrue(self.badge().isHidden())

    def test_ok_then_degraded_shows_the_badge_again(self):
        self.window.apply_overview(
            overview({"device": port_state(state="ok", degraded=False)}))
        self.assertTrue(self.badge().isHidden())
        self.window.apply_overview(
            overview({"device": port_state(owner_name="flix.exe")}))
        self.assertEqual(self.badge_text(),
                         "设备通道 8891 被官方 Flix 占用 · 仅发送模式")

    # -- 兼容：旧 daemon 没有 ports ---------------------------------------
    def test_overview_without_ports_is_silent(self):
        self.window.apply_overview(overview())
        self.assertEqual(self.badge_text(), "")
        self.assertTrue(self.badge().isHidden())
        # 旧 daemon 不给端口信息时也不许误报。
        self.assertNotIn("仅发送模式", self.window.statusBar().currentMessage())

    def test_malformed_ports_block_is_silent(self):
        for broken in ({}, {"device": None}, {"device": []}, {"device": "x"}):
            self.window.apply_overview(overview(broken))
            self.assertEqual(self.badge_text(), "", f"payload={broken!r}")
            self.assertTrue(self.badge().isHidden())

    # -- stale：旧结论照样是坏的 ------------------------------------------
    def test_stale_does_not_hide_a_degraded_state(self):
        self.window.apply_overview(overview({"device": port_state(
            owner_name="flix.exe", stale=True)}))
        self.assertIn("官方 Flix", self.badge_text())
        self.assertTrue(self.badge_shown())

    def test_stale_still_clears_when_state_is_healthy(self):
        self.window.apply_overview(
            overview({"device": port_state(state="ok", degraded=False,
                                           stale=True)}))
        self.assertTrue(self.badge().isHidden())

    # -- 第三态：诊断未知不等于「一切正常」，也不等于「被占用」--------------
    # daemon 侧 `desktop_api._stale_port_block` 明说 stale + 正常结论 + 诊断失败
    # 是「假绿」：只按 degraded 清徽标，用户看到的是一片干净，实情是「不知道」。
    def test_probe_error_shows_unknown_state(self):
        self.window.apply_overview(overview({"device": port_state(
            state="ok", degraded=False, stale=True,
            probe_error="TimeoutError: netstat")}))
        self.assertTrue(self.badge_shown(),
                        "带探测失败的 stale 结论被画成了健康")
        self.assertIn("诊断", self.badge_text())
        self.assertNotIn("被占用", self.badge_text(),
                         "诊断失败不等于端口被占用")
        self.assertNotIn("仅发送模式", self.badge_text())
        self.assertIn("TimeoutError", self.badge().toolTip())

    def test_refresh_pending_shows_checking_state(self):
        self.window.apply_overview(overview({"device": port_state(
            state="ok", degraded=False, stale=True,
            diagnostic="refresh-pending")}))
        self.assertTrue(self.badge_shown())
        self.assertIn("核对中", self.badge_text())
        self.assertNotIn("被占用", self.badge_text())

    def test_third_state_clears_and_yields_to_real_degradation(self):
        # 第三态 → 真实占用：文案要换成占用，工具提示不能再带「诊断」。
        self.window.apply_overview(overview({"device": port_state(
            state="ok", degraded=False, probe_error="TimeoutError: netstat")}))
        self.assertIn("诊断", self.badge_text())
        self.window.apply_overview(overview({"device": port_state(
            owner_name="flix.exe")}))
        self.assertIn("官方 Flix", self.badge_text())
        self.assertNotIn("诊断", self.badge_text())
        # 再回到健康：徽标必须清掉，不能停在第三态。
        self.window.apply_overview(overview({"device": port_state(
            state="ok", degraded=False)}))
        self.assertTrue(self.badge().isHidden())
        # 且 degraded 判定没有被第三态污染。
        self.assertNotIn("被占用", self.badge_text())

    # -- 常驻：不许被临时消息冲掉 -----------------------------------------
    def test_badge_survives_transient_status_messages(self):
        self.window.apply_overview(
            overview({"device": port_state(owner_name="flix.exe")}))
        self.window.statusBar().showMessage("最后更新 12:00:00")
        APP.processEvents()
        self.assertIn("仅发送模式", self.badge_text())
        self.assertTrue(self.badge_shown())
        # 提示是常驻控件，不是当前那条临时消息。
        self.assertNotEqual(self.window.statusBar().currentMessage(),
                            self.badge_text())


if __name__ == "__main__":
    unittest.main()
