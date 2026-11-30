import ssl
if hasattr(ssl.SSLContext, "_load_windows_store_certs"):
    _orig_ws_certs = ssl.SSLContext._load_windows_store_certs
    def _tolerant_ws_certs(self, *args):
        # Some machines carry a corrupt cert in the Windows store (vendor
        # security agents); frozen apps fail hard on it. Skip bad stores --
        # LAN HTTP traffic does not rely on them.
        try:
            return _orig_ws_certs(self, *args)
        except ssl.SSLError:
            pass
    ssl.SSLContext._load_windows_store_certs = _tolerant_ws_certs

import sys


def _install_console_sink() -> None:
    """无控制台启动时 stdout/stderr 为 None —— 先补一个黑洞 sink。

    pythonw.exe 与 PyInstaller --noconsole 都会这样；任何 print/flush 在 None
    上都会 AttributeError（2026-11-30 用户机上就是这样崩在退出那行）。
    这里是最早的入口，补在最前面，后面无论走 GUI 还是 CLI 都安全。
    """
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        from flixcli.console import ensure_std_streams
        ensure_std_streams()
    except Exception:  # noqa: BLE001 - 入口兜底绝不能再抛
        pass


def main() -> int:
    """One binary, three roles.

    No arguments opens the desktop window. Any argument goes to the CLI, which
    is where `serve` (the background daemon) and `mcp` (the stdio server AI
    clients register) live. Shipping a single file is what stops users from
    ending up with a stale daemon next to a fresh client.
    """
    _install_console_sink()
    args = sys.argv[1:]
    if not args or args[0] in ("--gui", "gui"):
        from flixcli.gui import main as gui_main
        return gui_main()
    from flixcli.cli import main as cli_main
    return cli_main()


if __name__ == "__main__":
    sys.exit(main())
