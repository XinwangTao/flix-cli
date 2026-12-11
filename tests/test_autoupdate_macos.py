"""macOS bundle updates: payload recognition, digest, swap and rollback.

Kept separate from test_autoupdate.py, whose fixtures model the Windows
single-exe layout and skip everywhere else.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from unittest import mock
import zipfile
from pathlib import Path

# 本文件里有 4 条用例验证的是 macOS 专属语义（POSIX 可执行位 / zip 符号链接 /
# Mach-O 载荷 / sh shebang）。在非 darwin 上它们不可能成立，失败得还很「像 bug」：
# 断言取的是 0o111 与 posixpath 分隔符。按平台 skip（理由逐条写在装饰器里）而不是
# 删断言；其余纯逻辑用例（digest/缓存/资产模式）照常在每个平台跑。

from flixcli import autoupdate as au

MACHO = b"\xcf\xfa\xed\xfe"


def make_bundle(root: Path, marker: bytes, *, size: int = 1 << 20) -> Path:
    app = root / au.APP_NAME
    inner = app / "Contents" / "MacOS" / "RelayDesk"
    inner.parent.mkdir(parents=True, exist_ok=True)
    inner.write_bytes(MACHO + marker + b"\x00" * max(0, size - 4 - len(marker)))
    (app / "Contents" / "Info.plist").write_text("<plist/>", encoding="utf-8")
    return app


def zip_bundle(app: Path, dest: Path) -> Path:
    """Same shape as `ditto --keepParent`: RelayDesk.app/... at the root."""
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(app.rglob("*")):
            if path.is_file():
                zf.write(path, path.relative_to(app.parent))
    return dest


class TokenAndCacheTests(unittest.TestCase):
    def test_token_comes_from_env_or_the_app_dir_file(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(au, "APP_DIR", Path(tmp)), \
                 mock.patch.dict(os.environ, {"GITHUB_TOKEN": "env-token"}):
                self.assertEqual(au.default_token(), "env-token")
            token_file = Path(tmp) / "github_token"
            token_file.write_text("file-token\n", encoding="utf-8")
            with mock.patch.object(au, "APP_DIR", Path(tmp)), \
                 mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("GITHUB_TOKEN", None)
                os.environ.pop("GH_TOKEN", None)
                self.assertEqual(au.default_token(), "file-token")

    def test_successful_fetch_is_cached(self):
        import json as json_mod
        payload = [{"tag_name": "v9.9.9", "name": "9.9.9", "draft": False,
                    "prerelease": False, "html_url": "https://x",
                    "assets": []}]
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "releases_cache.json"
            fake = mock.MagicMock()
            fake.__enter__.return_value.read.return_value = json_mod.dumps(payload).encode()
            fake.__exit__.return_value = False
            with mock.patch.object(au, "CACHE_PATH", cache), \
                 mock.patch.object(au, "_open", return_value=fake):
                releases = au.fetch_releases(token="t")
            self.assertEqual(releases[0].tag, "v9.9.9")
            self.assertTrue(cache.exists())

    def test_rate_limit_falls_back_to_the_cache(self):
        import json as json_mod
        import urllib.error
        payload = [{"tag_name": "v9.9.9", "name": "9.9.9", "draft": False,
                    "prerelease": False, "html_url": "https://x", "assets": []}]
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "releases_cache.json"
            cache.write_text(json_mod.dumps({"repo": au.REPO_DEFAULT,
                                             "at": 2 ** 31,
                                             "releases": payload}), encoding="utf-8")
            limited = urllib.error.HTTPError("u", 403, "rate limited", {}, None)
            with mock.patch.object(au, "CACHE_PATH", cache), \
                 mock.patch.object(au, "_open", side_effect=limited):
                releases = au.fetch_releases(token="t")
            self.assertEqual(releases[0].tag, "v9.9.9",
                             "限流时应回退到缓存而不是报失败")


    def test_token_never_goes_to_a_mirror(self):
        sent = []

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return b"[]"

        def fake_urlopen(request, timeout=20):
            sent.append((request.full_url, request.get_header("Authorization")))
            return FakeResponse()

        with mock.patch.object(au.urllib.request, "urlopen", fake_urlopen):
            au._open("https://api.github.com/repos/x/y/releases", token="secret")
            au._open("https://gh-proxy.com/https://api.github.com/x", token="secret")
            au._open("https://ghfast.top/https://api.github.com/x", token="secret")
        self.assertEqual(sent[0][1], "Bearer secret")
        self.assertIsNone(sent[1][1], "镜像收到了 GitHub 令牌")
        self.assertIsNone(sent[2][1], "镜像收到了 GitHub 令牌")


class StateRecordTests(unittest.TestCase):
    def test_stale_tag_is_dropped_when_the_bytes_changed(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = make_bundle(Path(tmp), b"v1")
            record = {"tag": "v9.9.9", "exe_sha256": "0" * 64}
            self.assertEqual(au.effective_record(record, app), {},
                             "磁盘字节已变，旧 tag 不能继续压制更新")

    def test_matching_record_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = make_bundle(Path(tmp), b"v1")
            record = {"tag": "v2.6.0", "exe_sha256": au.target_digest(app)}
            self.assertEqual(au.effective_record(record, app), record)

    def test_record_without_digest_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = make_bundle(Path(tmp), b"v1")
            record = {"tag": "v2.6.0"}
            self.assertEqual(au.effective_record(record, app), record)


class HealthGateTests(unittest.TestCase):
    @unittest.skipUnless(
        sys.platform == "darwin",
        "健康门跑的是 /bin/sh 脚本（shebang + 0o755）：Windows 上没有该解释器语义，"
        "CreateProcess 会直接拒绝执行无扩展名的 Mach-O/脚本，本机无法验证")
    def test_health_is_the_binary_running_not_a_new_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / au.APP_NAME
            inner = au.bundle_executable(app)
            inner.parent.mkdir(parents=True)
            inner.write_text("#!/bin/sh\necho 'flix 9.9.9'\n", encoding="utf-8")
            inner.chmod(0o755)
            self.assertTrue(au.wait_app_healthy(app, timeout=5, expected="9.9.9"))
            # Release.version is a parsed tuple; comparing must not raise.
            self.assertTrue(au.wait_app_healthy(app, timeout=5, expected=(9, 9, 9)))
            self.assertFalse(au.wait_app_healthy(app, timeout=2, expected="1.0.0"))

    def test_health_fails_when_the_binary_cannot_execute(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / au.APP_NAME
            inner = au.bundle_executable(app)
            inner.parent.mkdir(parents=True)
            inner.write_text("not a program", encoding="utf-8")
            inner.chmod(0o644)
            self.assertFalse(au.wait_app_healthy(app, timeout=2))


class AssetPatternTests(unittest.TestCase):
    def test_intel_host_never_picks_the_arm64_zip(self):
        pattern = au.platform_asset_pattern("darwin", "x86_64")
        self.assertRegex("RelayDesk-v2.5.2-macos-x86_64.zip", pattern)
        self.assertNotRegex("RelayDesk-v2.5.2-macos-arm64.zip", pattern)

    def test_apple_silicon_never_picks_the_intel_zip(self):
        pattern = au.platform_asset_pattern("darwin", "arm64")
        self.assertRegex("RelayDesk-v2.5.2-macos-arm64.zip", pattern)
        self.assertNotRegex("RelayDesk-v2.5.2-macos-x86_64.zip", pattern)

    def test_windows_and_linux_keep_their_own_patterns(self):
        self.assertRegex("RelayDesk-v2.5.2-win64.zip",
                         au.platform_asset_pattern("win32", "AMD64"))
        self.assertRegex("RelayDesk-v2.5.2-linux-x86_64.zip",
                         au.platform_asset_pattern("linux", "x86_64"))


class BundlePayloadTests(unittest.TestCase):
    @unittest.skipUnless(
        sys.platform == "darwin",
        "validate_payload 在 win32 上按 PE(MZ) magic 校验载荷（autoupdate.validate_payload），"
        "Mach-O 的 .app 会被判 bad-payload；这条用例验证的是 macOS 分支")
    def test_zip_with_app_is_recognised_as_a_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = make_bundle(root / "src", b"v1")
            archive = zip_bundle(app, root / "release.zip")
            payload = au.extract_payload(archive, root / "staging")
            self.assertEqual(payload.kind, "app")
            self.assertTrue(au.bundle_executable(payload.path).is_file())
            au.validate_payload(payload)

    def test_zip_without_the_macho_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "broken.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("RelayDesk.app/Contents/Info.plist", "<plist/>")
            with self.assertRaises(au.UpdateError):
                au.extract_payload(archive, root / "staging")

    @unittest.skipUnless(
        sys.platform == "darwin",
        "解包后的 0o111 可执行位只存在于 POSIX 文件系统：Windows 的 chmod/stat 不承载"
        "执行位（恒得 0o666），zipfile 也不保留 mode，本机无法验证这条断言")
    def test_extracted_bundle_keeps_the_executable_bit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = make_bundle(root / "src", b"v1")
            au.bundle_executable(app).chmod(0o644)  # what zipfile would give us
            archive = zip_bundle(app, root / "release.zip")
            payload = au.extract_payload(archive, root / "staging")
            inner = au.bundle_executable(payload.path)
            self.assertTrue(inner.stat().st_mode & 0o111,
                            "解包后丢了可执行位，装完的应用无法启动")
            au.validate_payload(payload)

    @unittest.skipUnless(
        sys.platform == "darwin",
        "zip 符号链接恢复是 POSIX 语义：Windows 建链接需要开发者模式/管理员特权，"
        "且 readlink 返回 '..\\MacOS\\RelayDesk'（反斜杠分隔），断言 a/b 两条都过不去")
    def test_zip_symlinks_are_restored_as_links(self):
        import stat as stat_mod
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = make_bundle(root / "src", b"v1")
            frameworks = app / "Contents" / "Frameworks"
            frameworks.mkdir(parents=True)
            (frameworks / "Python").write_bytes(b"placeholder")
            archive = root / "release.zip"
            with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
                for path in sorted(app.rglob("*")):
                    if path.is_file():
                        zf.write(path, path.relative_to(app.parent))
                link = zipfile.ZipInfo("RelayDesk.app/Contents/Frameworks/Link")
                link.external_attr = (stat_mod.S_IFLNK | 0o777) << 16
                zf.writestr(link, "../MacOS/RelayDesk")
            payload = au.extract_payload(archive, root / "staging")
            restored = payload.path / "Contents" / "Frameworks" / "Link"
            self.assertTrue(restored.is_symlink(), "符号链接被解成了普通文件")
            self.assertEqual(str(restored.readlink()), "../MacOS/RelayDesk")

    def test_non_macho_payload_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = make_bundle(root / "src", b"v1")
            inner = au.bundle_executable(app)
            inner.write_bytes(b"PK\x03\x04" + b"\x00" * (1 << 20))
            archive = zip_bundle(app, root / "release.zip")
            payload = au.extract_payload(archive, root / "staging")
            with self.assertRaises(au.UpdateError):
                au.validate_payload(payload)


class BundleSwapTests(unittest.TestCase):
    def test_swap_replaces_the_bundle_and_keeps_a_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            current = make_bundle(root / "installed", b"old")
            new = make_bundle(root / "incoming", b"new")
            old_digest = au.target_digest(current)
            backup = au.swap_app_bundle(current, new, stamp="20260101-000000")
            self.assertTrue(backup.is_dir())
            self.assertNotEqual(au.target_digest(current), old_digest)
            self.assertEqual(au.target_digest(backup), old_digest)
            # The bundle still has its structure after the swap.
            self.assertTrue(au.bundle_executable(current).is_file())
            self.assertTrue((current / "Contents" / "Info.plist").is_file())

    def test_restore_puts_the_old_bundle_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            current = make_bundle(root / "installed", b"old")
            new = make_bundle(root / "incoming", b"new")
            old_digest = au.target_digest(current)
            backup = au.swap_app_bundle(current, new, stamp="20260101-000001")
            au._restore([backup], current)
            self.assertEqual(au.target_digest(current), old_digest)

    def test_detect_target_accepts_an_explicit_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = make_bundle(Path(tmp), b"v1")
            found = au.detect_target(explicit=str(app), platform="darwin")
            self.assertEqual(found, app)

    def test_detect_target_rejects_a_bundle_without_the_macho(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / au.APP_NAME
            (app / "Contents").mkdir(parents=True)
            with self.assertRaises(au.UpdateError):
                au.detect_target(explicit=str(app), platform="darwin")


if __name__ == "__main__":
    unittest.main()
