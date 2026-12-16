"""Ties config, dashboard server, collector and self-update together.

The window (gui.py) and the headless `auctiongoblin run` both drive one AppController.
"""

from __future__ import annotations

import contextlib
import os
import socket
import subprocess
import sys
import threading
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from . import __version__
from .bnet import BnetClient, BnetError
from .collector import fetch_house_names
from .config import (
    BLACKWATER_HOUSE_IDS,
    REGIONS,
    Config,
    ConfigError,
    load_config,
    parse_config,
    save_config,
    template_config,
)
from .market import AnalysisCache
from .service import CollectorService, LogBuffer
from .store import Store
from .updater import (
    UpdateError,
    apply_update,
    cleanup_old,
    fetch_latest,
    is_newer,
    just_installed_tag,
    plan_update,
    relaunch,
    running_executable,
)
from .web import DashboardServer, start_dashboard

UPDATE_CHECK_SECONDS = 6 * 3600
FIRST_UPDATE_CHECK_DELAY = 15  # let the window come up and the first collection start


@dataclass
class UpdateStatus:
    checking: bool = False
    applying: bool = False
    latest: str | None = None
    available: bool = False
    url: str | None = None
    checked_at: int | None = None
    error: str | None = None


def name_priority(cache: AnalysisCache, store: Store, config: Config) -> list[int]:
    """Item IDs to look up names for: actionable signals first, then by liquidity, then
    items known only from the history backfill (the hold view lists those too)."""
    order = {"BUY": 0, "SELL": 1, "HOLD": 2, "FAIR": 3, "AVOID": 4, "NEW": 5}
    ranked: list[tuple[int, float, int]] = []
    for house_id in config.house_ids:
        analysis = cache.get(store, house_id)
        if analysis:
            ranked.extend((order[s.action], -s.sold_per_day, s.item_id) for s in analysis.signals.values())
    ranked.sort()
    ranked.extend((9, 0.0, i) for i in store.daily_item_ids(config.house_ids))
    seen: set[int] = set()
    return [i for _, _, i in ranked if not (i in seen or seen.add(i))]


def port_is_free(port: int) -> bool:
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def setup_problem(config: Config) -> str | None:
    """Why collection can't start yet, in words for the Settings page."""
    if not config.has_credentials:
        return "Add your Battle.net client ID and secret."
    if not config.house_ids:
        return "Pick at least one auction house to track."
    return None


class AppController:
    def __init__(self, config_path: Path, log: LogBuffer, relaunch_args: list[str]) -> None:
        self.config_path = config_path
        self.log = log
        self.relaunch_args = relaunch_args
        self.config = self._load()
        self.cache = AnalysisCache(self.config)
        self.server: DashboardServer | None = None
        self.service = CollectorService(log, lambda cache, store: name_priority(cache, store, self.config))
        self.update = UpdateStatus()
        self._update_lock = threading.Lock()
        self._closing = threading.Event()
        # Serialises applying settings, installing an update and shutting down, so none of
        # them restarts the collector while another is stopping it.
        self._ops = threading.RLock()
        # Called once an update is installed and the new version launched: the owner exits.
        self.on_exit: Callable[[], None] = lambda: None
        # The window relaunches detached; headless `run` waits on the new process instead,
        # so it keeps its terminal and Ctrl+C.
        self.detach_relaunch = True
        self.relaunched: subprocess.Popen[bytes] | None = None

    def _load(self) -> Config:
        if not self.config_path.exists():
            config = template_config()
            save_config(self.config_path, config)
            self.log(f"created {self.config_path}")
            return config
        return load_config(self.config_path, require_credentials=False)

    # --- lifecycle -------------------------------------------------------------

    def start_server(self, attempts: int = 10) -> DashboardServer:
        """Bind the dashboard port, retrying briefly: after an update, the previous
        version may still be letting go of it. Raises OSError if it stays taken."""
        for attempt in range(attempts):
            try:
                self.server = start_dashboard(self.config, self.cache)
                return self.server
            except OSError:
                if attempt == attempts - 1:
                    raise
                time.sleep(0.5)
        raise AssertionError("unreachable")

    def start(self) -> None:
        exe = running_executable()
        if exe:
            cleanup_old(exe)
        self.log(f"auctiongoblin {__version__}, config {self.config_path}")
        self.start_collector()
        threading.Thread(target=self._update_loop, name="updates", daemon=True).start()

    def start_collector(self) -> str | None:
        problem = setup_problem(self.config)
        if problem:
            self.log(f"not collecting yet: {problem}")
            return problem
        self.service.start(self.config, self.cache)
        return None

    def stop_collector(self) -> None:
        self.service.stop()

    def close(self) -> None:
        """Stop everything. Waits for an update being installed to finish or back out."""
        self._closing.set()
        with self._ops:
            self.service.stop(timeout=60)
            if self.server:
                self.server.close()
                self.server = None

    # --- settings --------------------------------------------------------------

    def settings(self) -> dict[str, object]:
        c = self.config
        return {
            "client_id": c.client_id,
            "client_secret": c.client_secret,
            "region": c.region,
            "regions": list(REGIONS),
            "ruleset_id": c.ruleset_id,
            "house_ids": list(c.house_ids),
            "addon_house_ids": list(c.addon_house_ids),
            "addon_dir": c.addon_dir.as_posix() if c.addon_dir else "",
            "poll_minutes": c.poll_minutes,
            "dashboard_port": c.dashboard_port,
            "min_confidence": c.min_confidence,
            "min_profit_copper": c.min_profit_copper,
            "auto_update": c.auto_update,
            "github_token": c.github_token,
            "history_backfill": c.history_backfill,
            "config_path": str(self.config_path),
            "problem": setup_problem(c),
        }

    def save_settings(self, values: dict[str, object]) -> dict[str, object]:
        """Validate, write and apply. Returns {ok, error?, url?}."""
        raw: dict[str, object] = {key: values[key] for key in SETTING_KEYS if key in values}
        raw["cuts"] = {str(h): cut for h, cut in self.config.cut_overrides.items()}
        if self.config.data_dir != template_config().data_dir:
            raw["data_dir"] = self.config.data_dir.as_posix()
        raw["update_repo"] = self.config.update_repo
        try:
            config = parse_config(raw, require_credentials=False)
        except ConfigError as exc:
            return {"ok": False, "error": str(exc)}
        # parse_config applies environment overrides; the file keeps its own values.
        on_disk = self._raw_file()
        kept = {key: str(on_disk.get(key, "")) for key, env in ENV_OVERRIDES.items() if os.environ.get(env)}
        if (
            self.server
            and config.dashboard_port != self.server.port
            and not port_is_free(config.dashboard_port)
        ):
            return {"ok": False, "error": f"port {config.dashboard_port} is in use by another program"}
        try:
            save_config(self.config_path, replace(config, **kept))
            # Apply what the app will read back, environment overrides included.
            saved = load_config(self.config_path, require_credentials=False)
        except (OSError, ConfigError) as exc:
            return {"ok": False, "error": f"could not save {self.config_path}: {exc}"}
        self.log("settings saved")
        return self.apply_config(saved)

    def _raw_file(self) -> dict[str, object]:
        try:
            return tomllib.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            return {}

    def apply_config(self, config: Config) -> dict[str, object]:
        """Use new settings now for the dashboard; restart the collector in the background,
        since stopping it waits for a download in progress to finish."""
        was_set_up = setup_problem(self.config) is None
        restart = self.service.running or not was_set_up  # the save that completes setup starts it
        port_changed = self.server is not None and config.dashboard_port != self.server.port
        self.config = config
        self.cache = AnalysisCache(config)
        result: dict[str, object] = {"ok": True}
        if self.server and port_changed:
            old = self.server
            try:
                self.server = start_dashboard(config, self.cache)
                old.close()
                result["url"] = self.server.url
            except OSError as exc:
                self.server.dashboard.set_config(replace(config, dashboard_port=old.port), self.cache)
                result["error"] = f"port {config.dashboard_port} is taken ({exc}); still on {old.port}"
        elif self.server:
            self.server.dashboard.set_config(config, self.cache)
        if restart:
            if self.service.running:
                self.log("new settings apply once the current collection step finishes")
            threading.Thread(target=self._restart_collector, name="restart", daemon=True).start()
        return result

    def _restart_collector(self) -> None:
        with self._ops:
            if self._closing.is_set() or self.update.applying:
                return
            self.service.stop()
            problem = setup_problem(self.config)
            if problem:
                self.log(f"collector not started: {problem}")
                return
            self.service.start(self.config, self.cache)

    def list_houses(
        self, client_id: str, client_secret: str, region: str, ruleset_id: int
    ) -> dict[str, object]:
        """Test the credentials by listing auction houses. Used by the Settings page."""
        if region not in REGIONS:
            return {"ok": False, "error": f"unknown region {region!r}"}
        client = BnetClient(client_id.strip(), client_secret.strip(), region)
        try:
            names = fetch_house_names(client, ruleset_id)
        except BnetError as exc:
            return {"ok": False, "error": str(exc)}
        finally:
            client.close()
        houses = [
            {"id": hid, "name": name, "blackwater": hid in BLACKWATER_HOUSE_IDS}
            for hid, name in sorted(names.items())
        ]
        return {"ok": True, "houses": houses}

    # --- updates ---------------------------------------------------------------

    def update_status(self) -> dict[str, object]:
        return {**vars(self.update), "current": __version__, "frozen": running_executable() is not None}

    def check_update(self) -> UpdateStatus:
        with self._update_lock:
            self.update.checking = True
            try:
                release = fetch_latest(self.config.update_repo, self.config.github_token)
            except UpdateError as exc:
                self.update.error = str(exc)
                return self.update
            finally:
                self.update.checking = False
                self.update.checked_at = int(time.time())
            self.update.error = None
            self.update.latest = release.tag
            self.update.url = release.url
            self.update.available = is_newer(release)
            return self.update

    def install_update(self) -> dict[str, object]:
        """Download, swap, restart. Only for the packaged executable."""
        exe = running_executable()
        if exe is None:
            return {"ok": False, "error": "Running from source: update with git pull instead."}
        with self._update_lock:
            if self.update.applying:
                return {"ok": False, "error": "already updating"}
            self.update.applying = True
        with self._ops:
            return self._install_update(exe)

    def _install_update(self, exe: Path) -> dict[str, object]:
        was_running = self.service.running

        def back_out(error: str) -> dict[str, object]:
            self.log(f"update not installed: {error}")
            self.update.error = error
            # Restart before clearing `applying`: headless `run` exits when it sees neither.
            if was_running and not self._closing.is_set():
                self.start_collector()
            self.update.applying = False
            return {"ok": False, "error": error}

        try:
            release = fetch_latest(self.config.update_repo, self.config.github_token)
            if not is_newer(release):
                return back_out(f"already up to date ({__version__})")
            self.log(f"updating {__version__} -> {release.tag}")
            plan = plan_update(release)
            # Finish the current collection first: never swap mid-write to the database.
            self.service.stop()
            if self._closing.is_set():
                return back_out("the app is closing")
            apply_update(plan, exe, self.config.addon_dir, self.config.github_token, self.log)
        except (UpdateError, OSError) as exc:
            return back_out(str(exc))
        if self._closing.is_set():
            # The user closed the app meanwhile: the new version is in place for next time.
            self.update.applying = False
            return {"ok": True}
        self.log("restarting into the new version")
        if self.server:
            self.server.close()  # free the port for the new process
            self.server = None
        try:
            self.relaunched = relaunch(
                exe, self.relaunch_args, installed_tag=release.tag, detach=self.detach_relaunch
            )
        except OSError as exc:
            try:
                self.start_server()
            except OSError as bind_error:
                self.log(f"dashboard not restarted: {bind_error}")
            return back_out(f"installed {release.tag} but could not start it ({exc}); restart the app")
        self.close()
        self.on_exit()
        return {"ok": True}

    def _update_loop(self) -> None:
        if self._closing.wait(FIRST_UPDATE_CHECK_DELAY):
            return
        while not self._closing.is_set():
            status = self.check_update()
            if status.error:
                self.log(f"update check: {status.error}")
            elif status.available:
                self.log(f"update available: {status.latest} (running {__version__})")
                if status.latest == just_installed_tag():
                    # The release's executable reports an older version than its tag, so
                    # installing it again would restart forever. Leave it to the user.
                    self.log(f"not reinstalling {status.latest}: its build reports version {__version__}")
                elif self.config.auto_update and running_executable() is not None:
                    self.install_update()
            if self._closing.wait(UPDATE_CHECK_SECONDS):
                return


ENV_OVERRIDES = {
    "client_id": "BNET_CLIENT_ID",
    "client_secret": "BNET_CLIENT_SECRET",
    "github_token": "AUCTIONGOBLIN_GITHUB_TOKEN",
}

SETTING_KEYS = (
    "client_id",
    "client_secret",
    "region",
    "ruleset_id",
    "house_ids",
    "addon_house_ids",
    "addon_dir",
    "poll_minutes",
    "dashboard_port",
    "min_confidence",
    "min_profit_copper",
    "auto_update",
    "github_token",
    "history_backfill",
)


def echo_to_console(line: str) -> None:
    """Print a log line when there is a console to print to (not in a windowed launch)."""
    if sys.stdout is not None:
        with contextlib.suppress(OSError):
            print(line, flush=True)
