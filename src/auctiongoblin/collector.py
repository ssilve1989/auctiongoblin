"""Fetch configured houses, store snapshots, and export the addon data file."""

from __future__ import annotations

import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Protocol

import httpx

from .analytics import DAY
from .bnet import BnetClient, BnetError, FetchResult
from .config import Config
from .export_lua import HouseExport, render, write_atomic
from .history_sources import SUPPORTED_REGIONS, HistoryError, fetch_umbral_house
from .listings import Kind, parse_auctions
from .market import AnalysisCache
from .store import Store

Log = Callable[[str], None]
BACKFILL_EVERY_S = 20 * 3600  # Umbral's daily rows change once a day; one fetch per house
BACKFILL_RETRY_S = 3600  # after a failed fetch


class NameSource(Protocol):
    def item_name(self, item_id: int) -> str | None: ...


def fetch_house_names(client: BnetClient, ruleset_id: int) -> dict[int, str]:
    result = client.auction_house_index(ruleset_id)
    names: dict[int, str] = {}
    raw = result.data.get("auctions") if result.data else None
    if isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, dict) and isinstance(entry.get("id"), int):
                name = entry.get("name")
                names[entry["id"]] = name if isinstance(name, str) else f"House {entry['id']}"
    return names


def data_time(last_modified: str | None, fetched_at: int) -> int:
    """When the snapshot's data is from: the server's Last-Modified if it is sane.

    Hour-of-day patterns need the data's own time, not when we happened to poll it.
    """
    if last_modified:
        try:
            stamp = int(parsedate_to_datetime(last_modified).timestamp())
        except (TypeError, ValueError):
            return fetched_at
        if fetched_at - 6 * 3600 <= stamp <= fetched_at + 300:
            return stamp
    return fetched_at


def collect_once(config: Config, client: BnetClient, store: Store, log: Log) -> bool:
    """Fetch every configured house. Returns True if any new data was stored."""
    if not config.house_ids:
        raise ValueError("No house_ids configured. Run `auctiongoblin houses` and add some.")

    if any(store.house_name(h) is None for h in config.house_ids):
        store.save_houses(fetch_house_names(client, config.ruleset_id))

    changed = False
    for house_id in config.house_ids:
        fetchers: list[tuple[Kind, Callable[[str | None], FetchResult]]] = [
            ("items", lambda ims, h=house_id: client.house_auctions(config.ruleset_id, h, ims)),
            (
                "commodities",
                lambda ims, h=house_id: client.house_commodities(config.ruleset_id, h, ims),
            ),
        ]
        for kind, fetch in fetchers:
            prev_modified, prev_digest = store.latest_version(house_id, kind)
            result = fetch(prev_modified)
            label = f"house {house_id} {kind}"
            # Storing the same hourly data twice would inflate the snapshot count that
            # confidence depends on, so skip it whether or not the server honours
            # If-Modified-Since.
            if (
                result.not_modified
                or (result.last_modified and result.last_modified == prev_modified)
                or (result.digest and result.digest == prev_digest)
            ):
                log(f"{label}: unchanged")
                continue
            if result.data is None:
                log(f"{label}: not available (HTTP {result.status})")
                continue
            parsed = parse_auctions(result.data, kind)
            if not parsed.has_auctions:
                keys = ", ".join(sorted(result.data)) or "none"
                log(f"{label}: response has no auctions list (keys: {keys}); skipped")
                continue
            fetched_at = int(time.time())
            ingest = store.ingest(
                house_id,
                kind,
                parsed.listings,
                data_time(result.last_modified, fetched_at),
                result.last_modified,
                result.digest,
                fetched_at,
            )
            changed = True
            log(
                f"{label}: {ingest.listings} listings, {ingest.items} items, "
                f"{ingest.sales_inferred} sales inferred"
                + (f", {parsed.skipped} malformed skipped" if parsed.skipped else "")
                + f" ({result.size_bytes / 1e6:.1f} MB in {result.elapsed_s:.1f}s)"
            )
    return changed


def export(config: Config, store: Store, log: Log, cache: AnalysisCache | None = None) -> Path | None:
    if config.addon_dir is None:
        log("addon_dir not set; skipping Data.lua export")
        return None
    cache = cache or AnalysisCache(config)
    now = int(time.time())
    houses: list[HouseExport] = []
    for house_id in config.export_house_ids:
        values = store.item_values(house_id, now)
        cut = config.ah_cut(house_id)
        deals = store.deals(house_id, values, cut, config.min_confidence, config.min_profit_copper)
        analysis = cache.get(store, house_id)
        houses.append(
            HouseExport(
                house_id=house_id,
                name=store.house_name(house_id) or f"House {house_id}",
                cut=cut,
                values=values,
                deals=deals,
                signals=analysis.signals if analysis else {},
                history_days=analysis.history_days if analysis else 0.0,
                data_time=analysis.last_ts if analysis else None,
                backtest=analysis.backtest if analysis else None,
            )
        )
    path = write_atomic(config.addon_dir, render(config.region, config.ruleset_id, now, houses))
    total = sum(len(h.values) for h in houses)
    log(f"wrote {path} ({total} items, {sum(len(h.deals) for h in houses)} deals). /reload in game.")
    return path


def fill_names(
    client: NameSource,
    store: Store,
    item_ids: list[int],
    log: Log,
    limit: int = 4000,
    budget_s: float = 300.0,
    stop: Callable[[], bool] = lambda: False,
    workers: int = 8,
) -> int:
    """Look up names for items that have none yet, a batch per collection cycle.

    Lookups run `workers` at a time, so a fresh database's few thousand items are named
    within a cycle or two instead of hours. Each lookup can take three requests (Forever,
    Classic, retail namespaces): 4000 items per 20-minute cycle is at most 36,000 requests
    an hour, Blizzard's hourly allowance, and in practice well under half that since most
    names are found in the first namespace. One item that keeps erroring is skipped rather
    than blocking the rest; several errors in a row pause lookups until the next cycle.
    Results are written on the calling thread, which owns the Store.
    """
    missing = store.missing_names(item_ids)
    deadline = time.monotonic() + budget_s
    looked_up = unnamed = failures = 0
    pending = iter(missing[:limit])
    in_flight: dict[Future[str | None], int] = {}
    pool = ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="names")

    def submit_next() -> bool:
        if stop() or time.monotonic() > deadline:
            return False
        item_id = next(pending, None)
        if item_id is None:
            return False
        in_flight[pool.submit(client.item_name, item_id)] = item_id
        return True

    try:
        for _ in range(max(1, workers)):
            if not submit_next():
                break
        while in_flight:
            done, _ = wait(in_flight, return_when=FIRST_COMPLETED)
            paused = False
            for future in done:
                item_id = in_flight.pop(future)
                try:
                    name = future.result()
                except BnetError as exc:
                    failures += 1
                    if failures >= 3:
                        log(f"name lookup paused until next cycle: {exc}")
                        paused = True
                        break
                    continue
                failures = 0
                store.cache_name(item_id, name)
                looked_up += 1
                unnamed += name is None
            if paused:
                break
            for _ in done:
                submit_next()
    finally:
        # Lookups already running finish in the background; their results are dropped.
        pool.shutdown(wait=False, cancel_futures=True)
    if looked_up:
        left = len(missing) - looked_up
        note = f", {unnamed} unknown to Blizzard (retried weekly)" if unnamed else ""
        log(f"looked up {looked_up} item names{note}; {left} still to look up")
    return looked_up


def backfill_history(
    config: Config, store: Store, http: httpx.Client, log: Log, now: int | None = None
) -> bool:
    """Fetch Umbral Market's daily history for each tracked house about once a day.
    Returns True if any house was refreshed."""
    if not config.history_backfill or config.region not in SUPPORTED_REGIONS:
        return False
    now = int(time.time()) if now is None else now
    changed = False
    for house_id in config.house_ids:
        if not store.backfill_due(house_id, now):
            continue
        try:
            rows = fetch_umbral_house(http, config.region, house_id)
        except HistoryError as exc:
            log(f"house {house_id} history backfill: {exc} (retrying in an hour)")
            store.record_backfill(house_id, now, now + BACKFILL_RETRY_S)
            continue
        saved = store.save_daily(house_id, rows, "umbral")
        store.record_backfill(house_id, now, now + BACKFILL_EVERY_S)
        if not rows:
            log(f"house {house_id}: Umbral Market has no history for this house")
            continue
        changed = True
        log(f"house {house_id}: history backfill from Umbral Market, {len(rows)} daily rows ({saved} stored)")
    return changed


def rollup_days(config: Config, store: Store) -> None:
    """Summarise our own snapshots into daily rows (where Umbral has nothing better),
    from the day before the last one summarised: that day may have filled in since, and
    a restart doesn't re-aggregate the whole history."""
    for house_id in config.house_ids:
        latest = store.latest_own_day(house_id)
        store.rollup_own_days(house_id, latest - DAY if latest is not None else 0)
