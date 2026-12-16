"""The collection loop as a background thread that a window (or the CLI) can control."""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from .bnet import BnetClient, BnetError
from .collector import backfill_history, collect_once, export, fill_names, rollup_days
from .config import Config
from .history_sources import make_http
from .market import AnalysisCache
from .store import Store

State = Literal["stopped", "idle", "collecting", "stopping"]


class LogBuffer:
    """Recent log lines for the window, each with a sequence number so it can fetch only new ones."""

    def __init__(self, echo: Callable[[str], None] | None = None, size: int = 1000) -> None:
        self._lines: deque[tuple[int, str]] = deque(maxlen=size)
        self._seq = 0
        self._lock = threading.Lock()
        self._echo = echo

    def __call__(self, message: str) -> None:
        line = f"[{datetime.now():%H:%M:%S}] {message}"
        with self._lock:
            self._seq += 1
            self._lines.append((self._seq, line))
        if self._echo:
            self._echo(line)

    def since(self, seq: int) -> list[tuple[int, str]]:
        with self._lock:
            return [entry for entry in self._lines if entry[0] > seq]


@dataclass
class ServiceStatus:
    state: State = "stopped"
    last_run_at: int | None = None  # when a collection cycle last finished
    last_data_at: int | None = None  # when new data was last stored
    next_run_at: int | None = None
    last_error: str | None = None
    houses: tuple[int, ...] = field(default_factory=tuple)


def default_client(config: Config) -> BnetClient:
    return BnetClient(config.client_id, config.client_secret, config.region)


class CollectorService:
    """Runs collect -> export -> name lookups every `poll_minutes` on its own thread.

    The thread owns its Store and BnetClient: SQLite connections stay on one thread.
    """

    def __init__(
        self,
        log: Callable[[str], None],
        name_priority: Callable[[AnalysisCache, Store], list[int]],
        make_client: Callable[[Config], BnetClient] = lambda c: BnetClient(
            c.client_id, c.client_secret, c.region
        ),
    ) -> None:
        self._log = log
        self._make_client = make_client or default_client
        self._name_priority = name_priority
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._status = ServiceStatus()

    def status(self) -> ServiceStatus:
        with self._lock:
            return ServiceStatus(**vars(self._status))

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, config: Config, cache: AnalysisCache) -> None:
        if self.running:
            return
        self._stop.clear()
        self._wake.clear()
        with self._lock:
            self._status = ServiceStatus(state="idle", houses=config.house_ids)
        self._thread = threading.Thread(target=self._run, args=(config, cache), name="collector", daemon=True)
        self._thread.start()

    def stop(self, timeout: float | None = None) -> bool:
        """Ask the loop to stop after the current step and wait. True once it has stopped."""
        thread = self._thread
        if thread is None:
            return True
        self._set(state="stopping")
        self._stop.set()
        self._wake.set()
        thread.join(timeout)
        if thread.is_alive():
            return False
        self._thread = None
        self._set(state="stopped", next_run_at=None)
        return True

    def collect_now(self) -> None:
        self._wake.set()

    def _set(self, **changes: object) -> None:
        with self._lock:
            for key, value in changes.items():
                setattr(self._status, key, value)

    def _run(self, config: Config, cache: AnalysisCache) -> None:
        log = self._log
        client: BnetClient | None = None
        store: Store | None = None
        history_http = make_http()
        try:
            client = self._make_client(config)
            store = Store(config.db_path)
            rollup_days(config, store)
            log(f"collecting houses {', '.join(map(str, config.house_ids))} every {config.poll_minutes} min")
            # Export what we already have right away: installing or updating the addon
            # replaces Data.lua with the empty placeholder, and new data can be an hour off.
            if store.has_snapshots():
                try:
                    export(config, store, log, cache)
                except OSError as exc:
                    log(f"error: {exc}")
            while not self._stop.is_set():
                self._set(state="collecting", next_run_at=None)
                try:
                    if collect_once(config, client, store, log):
                        export(config, store, log, cache)
                        self._set(last_data_at=int(time.time()))
                        rollup_days(config, store)
                    if not self._stop.is_set():
                        backfill_history(config, store, history_http, log)
                    if not self._stop.is_set():
                        fill_names(
                            client, store, self._name_priority(cache, store), log, stop=self._stop.is_set
                        )
                    self._set(last_error=None)
                except (BnetError, OSError, ValueError) as exc:
                    log(f"error: {exc} (will retry)")
                    self._set(last_error=str(exc))
                now = int(time.time())
                self._set(state="idle", last_run_at=now, next_run_at=now + config.poll_minutes * 60)
                self._wake.wait(config.poll_minutes * 60)
                self._wake.clear()
        except Exception as exc:  # noqa: BLE001 - a crashed loop must show in the window, not vanish
            log(f"collector stopped unexpectedly: {exc!r}")
            self._set(last_error=repr(exc))
        finally:
            if store is not None:
                store.close()
            if client is not None:
                client.close()
            history_http.close()
            self._set(state="stopped", next_run_at=None)
            log("collector stopped")
