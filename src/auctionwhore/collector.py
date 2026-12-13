"""Fetch configured houses, store snapshots, and export the addon data file."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

from .bnet import BnetClient, FetchResult
from .config import Config
from .export_lua import HouseExport, render, write_atomic
from .listings import Kind, parse_auctions
from .store import Store

Log = Callable[[str], None]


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


def collect_once(config: Config, client: BnetClient, store: Store, log: Log) -> bool:
    """Fetch every configured house. Returns True if any new data was stored."""
    if not config.house_ids:
        raise ValueError("No house_ids configured. Run `auctionwhore houses` and add some.")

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
            ingest = store.ingest(
                house_id, kind, parsed.listings, int(time.time()), result.last_modified, result.digest
            )
            changed = True
            log(
                f"{label}: {ingest.listings} listings, {ingest.items} items, "
                f"{ingest.sales_inferred} sales inferred"
                + (f", {parsed.skipped} malformed skipped" if parsed.skipped else "")
                + f" ({result.size_bytes / 1e6:.1f} MB in {result.elapsed_s:.1f}s)"
            )
    return changed


def export(config: Config, store: Store, log: Log) -> Path | None:
    if config.addon_dir is None:
        log("addon_dir not set; skipping Data.lua export")
        return None
    now = int(time.time())
    houses: list[HouseExport] = []
    for house_id in config.house_ids:
        values = store.item_values(house_id, now)
        cut = config.ah_cut(house_id)
        deals = store.deals(house_id, values, cut, config.min_confidence, config.min_profit_copper)
        houses.append(
            HouseExport(
                house_id=house_id,
                name=store.house_name(house_id) or f"House {house_id}",
                cut=cut,
                values=values,
                deals=deals,
            )
        )
    path = write_atomic(config.addon_dir, render(config.region, config.ruleset_id, now, houses))
    total = sum(len(h.values) for h in houses)
    log(f"wrote {path} ({total} items, {sum(len(h.deals) for h in houses)} deals). /reload in game.")
    return path
