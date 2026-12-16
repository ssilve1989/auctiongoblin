"""The desktop window: the dashboard page in a native webview, plus a JS bridge for the
Collector and Settings tabs.

Actions that change things (saving the Battle.net secret, installing an update) go through
the pywebview bridge rather than HTTP routes, so a web page open in the user's browser
can't trigger them by posting to 127.0.0.1.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import traceback
import webbrowser
from pathlib import Path

from . import __version__
from .app import AppController, echo_to_console
from .config import ConfigError
from .service import LogBuffer


class Bridge:
    """Exposed to the page as `window.pywebview.api`. pywebview runs each call on a worker
    thread and only exposes public attributes, so internals stay underscored."""

    def __init__(self, app: AppController) -> None:
        self._app = app
        self._window: object | None = None

    def _guard(self) -> None:
        """Answer only the app's own page: if the window ever shows another site, that
        site must not read the secrets or install anything."""
        import webview

        window, server = self._window, self._app.server
        if not isinstance(window, webview.Window) or server is None:
            raise PermissionError("not ready")
        url = window.get_current_url() or ""
        if not url.startswith(server.url):
            raise PermissionError("the bridge only serves the AuctionGoblin page")

    def open_url(self, url: str) -> None:
        """Links to other sites open in the system browser, never inside the window."""
        self._guard()
        if url.startswith(("https://", "http://")):
            webbrowser.open(url)

    def version(self) -> str:
        return __version__

    def status(self, log_since: int = 0) -> dict[str, object]:
        self._guard()
        status = self._app.service.status()
        return {
            "state": status.state,
            "lastRunAt": status.last_run_at,
            "lastDataAt": status.last_data_at,
            "nextRunAt": status.next_run_at,
            "lastError": status.last_error,
            "houses": list(status.houses),
            "problem": self._app.settings()["problem"],
            "log": [[seq, line] for seq, line in self._app.log.since(int(log_since))],
            "update": self._app.update_status(),
            "url": self._app.server.url if self._app.server else None,
        }

    def start(self) -> dict[str, object]:
        self._guard()
        problem = self._app.start_collector()
        return {"ok": problem is None, "error": problem}

    def stop(self) -> dict[str, object]:
        self._guard()
        self._app.stop_collector()
        return {"ok": True}

    def collect_now(self) -> dict[str, object]:
        self._guard()
        if not self._app.service.running:
            return self.start()
        self._app.service.collect_now()
        return {"ok": True}

    def settings(self) -> dict[str, object]:
        self._guard()
        return self._app.settings()

    def save_settings(self, values: dict[str, object]) -> dict[str, object]:
        self._guard()
        return self._app.save_settings(values)

    def list_houses(
        self, client_id: str, client_secret: str, region: str, ruleset_id: int
    ) -> dict[str, object]:
        self._guard()
        return self._app.list_houses(client_id, client_secret, region, int(ruleset_id))

    def browse_addon_dir(self) -> str | None:
        self._guard()
        import webview

        window = self._window
        if not isinstance(window, webview.Window):
            return None
        picked = window.create_file_dialog(webview.FileDialog.FOLDER)
        return picked[0] if picked else None

    def check_update(self) -> dict[str, object]:
        self._guard()
        self._app.check_update()
        return self._app.update_status()

    def install_update(self) -> dict[str, object]:
        self._guard()
        return self._app.install_update()

    def open_in_browser(self) -> None:
        self._guard()
        if self._app.server:
            webbrowser.open(self._app.server.url)

    def open_config_folder(self) -> None:
        self._guard()
        open_path(self._app.config_path.parent)


def open_path(path: Path) -> None:
    if sys.platform == "win32":
        os.startfile(path)
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)])


def self_test() -> int:
    """Load the window backend without opening a window, so CI catches a broken bundle."""
    import webview  # noqa: F401 - the import is the test
    from webview import guilib  # noqa: F401

    if sys.platform == "win32":
        from webview.platforms import winforms  # noqa: F401
    elif sys.platform == "darwin":
        from webview.platforms import cocoa  # noqa: F401
    print("gui ok")
    return 0


def run_gui(config_path: Path, relaunch_args: list[str]) -> int:
    """Open the window. Any failure is shown, never swallowed: a double-clicked exe has
    no visible console, so an unreported error would look like nothing happening."""
    try:
        return _run_gui(config_path, relaunch_args)
    except Exception:  # noqa: BLE001 - last-resort report of any startup failure
        details = traceback.format_exc()
        log_file = config_path.parent / "auctiongoblin-error.log"
        with contextlib.suppress(OSError):
            log_file.parent.mkdir(parents=True, exist_ok=True)
            log_file.write_text(details, encoding="utf-8")
        message = (
            f"AuctionGoblin could not start.\n\n{details.strip().splitlines()[-1]}\n\nDetails: {log_file}"
        )
        try:
            return show_error(message)
        except Exception:  # noqa: BLE001 - the window itself is what failed
            return native_error(message)


def native_error(message: str) -> int:
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, message, "AuctionGoblin", 0x10)
    else:
        print(message, file=sys.stderr)
    return 1


def _run_gui(config_path: Path, relaunch_args: list[str]) -> int:
    import webview

    log = LogBuffer(echo=echo_to_console)
    try:
        app = AppController(config_path, log, relaunch_args)
    except ConfigError as exc:
        return show_error(f"Config problem: {exc}\n\nConfig file: {config_path}")
    try:
        server = app.start_server()
    except OSError as exc:
        return show_error(
            f"Port {app.config.dashboard_port} is in use ({exc}).\n\n"
            "AuctionGoblin is probably already running. If not, change dashboard_port in\n"
            f"{config_path}"
        )
    bridge = Bridge(app)
    window = webview.create_window(
        f"AuctionGoblin {__version__}",
        server.url,
        js_api=bridge,
        width=1400,
        height=900,
        min_size=(900, 600),
        background_color="#111317",
    )
    bridge._window = window  # set after creation: the window needs the bridge first
    app.on_exit = window.destroy
    app.start()
    try:
        webview.start()
    finally:
        # Window closed (or restarting after an update): finish the current collection
        # so the database is never left mid-write.
        app.close()
    return 0


ERROR_STYLE = "font:14px system-ui;background:#111317;color:#e6e8eb;padding:24px"


def show_error(message: str) -> int:
    import webview

    escaped = message.replace("&", "&amp;").replace("<", "&lt;").replace("\n", "<br>")
    webview.create_window(
        "AuctionGoblin",
        html=f'<body style="{ERROR_STYLE}">{escaped}</body>',
        width=640,
        height=260,
    )
    webview.start()
    return 1
