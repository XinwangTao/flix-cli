"""GUI 的「设备授权」入口：配对 ≠ 授权，特权必须点一次才生效。

现场：能力授权层上线后，CLI 有 `flix trust <fp> --allow exec,screen,control`，
窗口里却没有入口 —— 用户在「更多操作」里找不到「允许远程命令」，只能去猜命令行。
这个文件锁住四件事：

  1. 设备详情 / 设备列表里有入口，写入走 `Store.grant/revoke_grant`（不另开通道）；
  2. 新配对设备只有 message —— 配对不能顺手拿到 exec/screen/control；
  3. 授权 / 撤销后库状态正确，面板立即反映（store 是唯一事实来源）；
  4. 对话框只显示密钥的**来源分级**（强 / 弱 / 无），任何地方都不出现 64 hex 明文。

为什么不直接 `MainWindow()`：Qt 在 pytest 里析构线程会 abort（实测 0xC0000409，
历史记录见 tests/test_gui_model_gateway.py 的 docstring）。所以入口用源码级断言，
行为用离屏对话框 + 临时 store（APPDATA 也指向临时目录，绝不碰真实安装）。
"""
from __future__ import annotations

import atexit
import inspect
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# Store.__init__ 会 ensure_dirs()；把 APPDATA 指到临时目录，别在真实安装里建东西。
_APPDATA = tempfile.mkdtemp(prefix="flix-gui-trust-")
os.environ["APPDATA"] = _APPDATA
atexit.register(lambda: shutil.rmtree(_APPDATA, ignore_errors=True))

try:
    import PySide6  # noqa: F401
except ImportError:
    raise unittest.SkipTest("PySide6 not installed")

from PySide6.QtWidgets import (  # noqa: E402
    QApplication, QListWidget, QWidget,
)

import flixcli.gui as gui  # noqa: E402
from flixcli import config  # noqa: E402

APP = QApplication.instance() or QApplication([])

PEER = "fp-peer-1111-2222-3333"
PHONE = "fp-phone-4444-5555-6666"
LEGACY = "fp-legacy-7777-8888-9999"

# 256-bit 共享密钥（64 hex）。它绝不能出现在任何控件文本里。
SECRET = "0123456789abcdef" * 4
HEX64 = re.compile(r"[0-9a-fA-F]{64}")


def dialog_texts(dialog) -> list[str]:
    """对话框画在屏幕上的每一段文字（含列表行与 tooltip）。"""
    texts = [dialog.windowTitle()]
    for widget in dialog.findChildren(QWidget):
        texts.append(widget.toolTip() or "")
        text = getattr(widget, "text", None)
        if callable(text):
            texts.append(str(text() or ""))
    for listing in dialog.findChildren(QListWidget):
        texts.extend(listing.item(index).text()
                     for index in range(listing.count()))
    return texts


class TrustDialogTestCase(unittest.TestCase):
    """临时库 + 离屏对话框：绝不打开真实安装的数据库。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / "db.sqlite"
        self.store = config.Store(self.db)
        self.addCleanup(self.store.close)

    def factory(self):
        """每次一个新 Store（和真实 GUI 的 `_model_store()` 一样）。"""
        return config.Store(self.db)

    def pair(self, fingerprint, *, alias="", secret="",
             origin=config.SECRET_ORIGIN_HTTP):
        self.store.add_pair(fingerprint, "1234")
        if secret:
            self.store.set_pair_secret(fingerprint, secret, origin=origin)
        if alias:
            self.store.upsert_device(fingerprint, alias=alias,
                                     ip="10.0.0.9", port=8899)

    def dialog(self, fingerprint=""):
        dialog = gui.DeviceTrustDialog(store_factory=self.factory,
                                       fingerprint=fingerprint)
        self.addCleanup(dialog.deleteLater)
        return dialog


class EntryPointSourceTests(unittest.TestCase):
    """入口必须在设备详情 / 设备列表里点得到，且只走 Store 的授权 API。"""

    def test_device_detail_more_menu_offers_the_trust_entry(self):
        source = inspect.getsource(gui.MainWindow.show_more)
        self.assertIn("设备授权", source)
        self.assertIn("device_trust_dialog", source)

    def test_device_list_add_menu_offers_the_trust_entry(self):
        source = inspect.getsource(gui.MainWindow.show_add_menu)
        self.assertIn("设备授权", source)
        self.assertIn("device_trust_dialog", source)

    def test_settings_page_offers_the_trust_entry(self):
        source = inspect.getsource(gui.MainWindow._build_settings)
        self.assertIn("设备授权", source)
        self.assertIn("device_trust_dialog", source)

    def test_dialog_writes_through_store_grants(self):
        source = inspect.getsource(gui.DeviceTrustDialog)
        self.assertIn("store.grant(", source)
        self.assertIn("store.revoke_grant(", source)
        # 直接写 capability_grants 会绕过「只能给已配对设备」的检查。
        self.assertNotIn("capability_grants", source)

    def test_dialog_never_reads_the_shared_secret(self):
        source = inspect.getsource(gui.DeviceTrustDialog)
        self.assertNotIn("pair_secret(", source)
        self.assertIn("_secret_origin_text", source)


class OriginGradeTests(unittest.TestCase):
    """密钥来源只报分级：强 = 二维码带外，弱 = HTTP 明文，无 = legacy 配对。"""

    def test_strong_weak_and_legacy_are_labelled(self):
        self.assertIn("强", gui._secret_origin_text(config.SECRET_ORIGIN_QR))
        self.assertIn("弱", gui._secret_origin_text(config.SECRET_ORIGIN_HTTP))
        self.assertIn("无", gui._secret_origin_text(""))
        self.assertIn("legacy", gui._secret_origin_text(""))

    def test_unknown_origin_falls_back_to_legacy(self):
        self.assertEqual(gui._secret_origin_text("carrier-pigeon"),
                         gui._secret_origin_text(""))


class PairingBaselineTests(TrustDialogTestCase):
    """配对只给 message；exec/screen/control 默认一律拒绝。"""

    def test_pairing_grants_only_message(self):
        self.pair(PEER, alias="TABLET", secret=SECRET,
                  origin=config.SECRET_ORIGIN_QR)
        self.assertEqual(self.store.grants(PEER), ["message"])
        for capability in config.PRIVILEGED_CAPABILITIES:
            self.assertFalse(self.store.has_grant(PEER, capability),
                             f"配对顺手授予了 {capability}")

    def test_dialog_starts_with_every_privileged_box_unchecked(self):
        self.pair(PEER, alias="TABLET", secret=SECRET)
        dialog = self.dialog(PEER)
        self.assertEqual(
            {cap: box.isChecked()
             for cap, box in dialog.capability_checks.items()},
            {cap: False for cap in config.PRIVILEGED_CAPABILITIES})
        self.assertIn("message", dialog.capabilities_label.text())
        self.assertNotIn("exec", dialog.capabilities_label.text())
        self.assertFalse(dialog.revoke_all_button.isEnabled())

    def test_copy_is_honest_about_the_default(self):
        """未授予时文案必须写「默认只允许收发消息与文件」，不能暗示已授权。"""
        self.pair(PEER, alias="TABLET", secret=SECRET)
        joined = "\n".join(dialog_texts(self.dialog(PEER)))
        self.assertIn("默认只允许收发消息与文件", joined)
        self.assertIn("必须在这里显式授予", joined)

    def test_unpaired_device_cannot_be_granted(self):
        self.pair(PEER, alias="TABLET", secret=SECRET)
        dialog = self.dialog("fp-not-paired")
        self.assertFalse(dialog.set_capability("exec", True))
        self.assertFalse(self.store.has_grant("fp-not-paired", "exec"))
        self.assertIn("还没有配对", dialog.device_title.text())

    def test_empty_store_explains_how_to_pair(self):
        dialog = self.dialog()
        self.assertEqual(dialog.device_list.count(), 0)
        self.assertIn("没有已配对设备", dialog.device_title.text())
        self.assertIn("flix pair", dialog.device_detail.text())


class GrantRoundTripTests(TrustDialogTestCase):
    """勾选 / 取消 = 写库 / 删行，面板立即刷新。"""

    def setUp(self):
        super().setUp()
        self.pair(PEER, alias="TABLET", secret=SECRET)

    def test_checking_a_box_writes_the_grant_and_repaints(self):
        dialog = self.dialog(PEER)
        dialog.capability_checks["exec"].setChecked(True)  # 等价于用户点击
        self.assertTrue(self.store.has_grant(PEER, "exec"))
        self.assertEqual(self.store.grants(PEER), ["message", "exec"])
        self.assertIn("message,exec", dialog.capabilities_label.text())
        self.assertTrue(dialog.revoke_all_button.isEnabled())

    def test_unchecking_a_box_revokes_immediately(self):
        self.store.grant(PEER, "exec")
        dialog = self.dialog(PEER)
        self.assertTrue(dialog.capability_checks["exec"].isChecked())
        dialog.capability_checks["exec"].setChecked(False)
        self.assertFalse(self.store.has_grant(PEER, "exec"))
        self.assertEqual(self.store.grants(PEER), ["message"])
        self.assertNotIn("exec", dialog.capabilities_label.text())

    def test_revoke_all_clears_every_privileged_grant(self):
        for capability in config.PRIVILEGED_CAPABILITIES:
            self.store.grant(PEER, capability)
        dialog = self.dialog(PEER)
        self.assertTrue(all(box.isChecked()
                            for box in dialog.capability_checks.values()))
        self.assertEqual(sorted(dialog.revoke_all()),
                         sorted(config.PRIVILEGED_CAPABILITIES))
        self.assertEqual(self.store.grants(PEER), ["message"])
        self.assertFalse(any(box.isChecked()
                             for box in dialog.capability_checks.values()))
        self.assertFalse(dialog.revoke_all_button.isEnabled())

    def test_message_baseline_is_not_a_checkbox_and_cannot_be_revoked(self):
        dialog = self.dialog(PEER)
        self.assertNotIn("message", dialog.capability_checks)
        self.assertTrue(self.store.has_grant(PEER, "message"))
        self.assertFalse(self.store.revoke_grant(PEER, "message"))

    def test_changed_signal_fires_once_per_write(self):
        dialog = self.dialog(PEER)
        hits: list[int] = []
        dialog.changed.connect(lambda: hits.append(1))
        dialog.set_capability("screen", True)
        self.assertEqual(len(hits), 1)


class DeviceListTests(TrustDialogTestCase):
    """每台已配对设备的别名 / 指纹前缀 / 来源 / 当前能力都要看得见。"""

    def test_every_paired_device_shows_origin_and_capabilities(self):
        self.pair(PEER, alias="TABLET", secret=SECRET,
                  origin=config.SECRET_ORIGIN_QR)
        self.store.grant(PEER, "exec")
        self.pair(PHONE, alias="PHONE", secret="f" * 64,
                  origin=config.SECRET_ORIGIN_HTTP)
        self.store.add_pair(LEGACY, "1234")  # 老配对：连密钥都没有
        dialog = self.dialog()
        rows = [dialog.device_list.item(index).text()
                for index in range(dialog.device_list.count())]
        self.assertEqual(len(rows), 3)
        joined = "\n".join(rows)
        for alias in ("TABLET", "PHONE"):
            self.assertIn(alias, joined)
        for prefix in (PEER[:8], PHONE[:8], LEGACY[:8]):
            self.assertIn(prefix, joined)
        self.assertIn("强", joined)   # 二维码
        self.assertIn("弱", joined)   # 明文 HTTP
        self.assertIn("无", joined)   # legacy
        self.assertIn("message,exec", joined)
        # 列表只给前缀，不把完整指纹摊在（可能被共享的）画面上。
        self.assertNotIn(PEER, joined)

    def test_dialog_preselects_the_device_it_was_opened_for(self):
        self.pair(PEER, alias="TABLET", secret=SECRET)
        self.pair(PHONE, alias="PHONE", secret=SECRET)
        dialog = self.dialog(PHONE)
        self.assertEqual(dialog._selected_fingerprint(), PHONE)
        self.assertEqual(dialog.device_title.text(), "PHONE")


class SecretLeakTests(TrustDialogTestCase):
    """这个窗口会出现在共享屏幕上：密钥明文一旦画出来就等于交给了看的人。"""

    def test_no_plaintext_secret_anywhere_in_the_dialog(self):
        self.pair(PEER, alias="TABLET", secret=SECRET,
                  origin=config.SECRET_ORIGIN_QR)
        joined = "\n".join(dialog_texts(self.dialog(PEER)))
        self.assertNotIn(SECRET, joined)
        self.assertIsNone(HEX64.search(joined),
                          "对话框里出现了 64 位十六进制串（疑似明文共享密钥）")

    def test_secret_grade_is_shown_instead_of_the_key(self):
        self.pair(PEER, alias="TABLET", secret=SECRET,
                  origin=config.SECRET_ORIGIN_QR)
        joined = "\n".join(dialog_texts(self.dialog(PEER)))
        self.assertIn("强", joined)
        self.assertIn("二维码", joined)

    def test_legacy_pairing_reports_no_key(self):
        self.store.add_pair(LEGACY, "1234")
        joined = "\n".join(dialog_texts(self.dialog(LEGACY)))
        self.assertIn("无（legacy 配对）", joined)
        self.assertIsNone(HEX64.search(joined))


class OffscreenRenderTests(TrustDialogTestCase):
    """离屏渲染一次，证明控件树能真的画出来（不只是构造成功）。"""

    def test_dialog_renders_offscreen(self):
        self.pair(PEER, alias="TABLET", secret=SECRET)
        dialog = self.dialog(PEER)
        dialog.show()
        APP.processEvents()
        self.assertTrue(dialog.isVisible())
        pixmap = dialog.grab()
        self.assertFalse(pixmap.isNull())
        self.assertGreaterEqual(pixmap.width(), 400)
        dialog.close()


if __name__ == "__main__":
    unittest.main()
