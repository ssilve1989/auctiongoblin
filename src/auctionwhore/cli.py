"""Command-line entry point. Run with no arguments to set up (first run) or start collecting."""

from __future__ import annotations

import argparse
import contextlib
import sys
import time
from datetime import datetime
from pathlib import Path

from . import __version__
from .bnet import BnetClient, BnetError
from .collector import collect_once, export, fetch_house_names
from .config import (
    BLACKWATER_HOUSE_IDS,
    Config,
    ConfigError,
    default_config_path,
    load_config,
    write_template,
)
from .listings import parse_auctions
from .store import Store


def log(message: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {message}", flush=True)


def gold(copper: int) -> str:
    g, rest = divmod(copper, 10000)
    s, c = divmod(rest, 100)
    return f"{g}g {s:02d}s {c:02d}c" if g else f"{s}s {c:02d}c"


def cmd_init(path: Path) -> int:
    if path.exists():
        print(f"Config already exists: {path}")
        return 0
    write_template(path)
    print(f"Created {path}")
    print("Edit it: add your Battle.net client_id/client_secret and house_ids, then run again.")
    return 0


def cmd_probe(config: Config, client: BnetClient, house_id: int | None) -> int:
    """Hit each community-documented route and report what actually comes back."""
    ok = True
    try:
        rulesets = client.ruleset_index()
        print(f"ruleset index: HTTP {rulesets.status}")
        print(f"  {rulesets.data}")
    except BnetError as exc:
        print(f"ruleset index: FAILED {exc}")
        ok = False

    try:
        names = fetch_house_names(client, config.ruleset_id)
        print(f"auction house index (ruleset {config.ruleset_id}): {len(names)} houses")
        for hid, name in sorted(names.items()):
            print(f"  {hid}: {name}")
    except BnetError as exc:
        print(f"auction house index: FAILED {exc}")
        return 1

    target = house_id or (config.house_ids[0] if config.house_ids else next(iter(names), None))
    if target is None:
        print("no house to probe")
        return 1
    for kind, fetch in (
        ("items", client.house_auctions),
        ("commodities", client.house_commodities),
    ):
        try:
            result = fetch(config.ruleset_id, target)
        except BnetError as exc:
            print(f"house {target} {kind}: FAILED {exc}")
            ok = False
            continue
        if result.data is None:
            print(f"house {target} {kind}: HTTP {result.status}, no data")
            continue
        shape = ", ".join(f"{k}: {type(v).__name__}" for k, v in sorted(result.data.items()))
        print(f"house {target} {kind}: top-level keys {{{shape}}}")
        parsed = parse_auctions(result.data, kind)
        if not parsed.has_auctions:
            print("  WARNING: no `auctions` list in this response; the collector would skip it")
        bid_only = sum(1 for listing in parsed.listings if listing.unit_price is None)
        print(
            f"house {target} {kind}: HTTP {result.status}, {len(parsed.listings)} listings "
            f"({bid_only} bid-only, {parsed.skipped} malformed), "
            f"{result.size_bytes / 1e6:.1f} MB, {result.elapsed_s:.1f}s, "
            f"Last-Modified={result.last_modified!r}"
        )
        if parsed.listings:
            print(f"  sample: {parsed.listings[0]}")
        if result.last_modified:
            again = fetch(config.ruleset_id, target, result.last_modified)
            print(f"  conditional re-fetch with If-Modified-Since: HTTP {again.status}")
        else:
            again = fetch(config.ruleset_id, target)
            same = again.digest == result.digest
            print(f"  no Last-Modified header; immediate re-fetch identical body: {same}")
    return 0 if ok else 1


def cmd_houses(config: Config, client: BnetClient) -> int:
    names = fetch_house_names(client, config.ruleset_id)
    for hid, name in sorted(names.items()):
        tracked = " (tracked)" if hid in config.house_ids else ""
        cut = config.ah_cut(hid)
        flag = " [Blackwater]" if hid in BLACKWATER_HOUSE_IDS else ""
        print(f"{hid}: {name}{flag} cut {cut:.0%}{tracked}")
    return 0


def cmd_collect(config: Config, client: BnetClient, store: Store) -> int:
    collect_once(config, client, store, log)
    export(config, store, log)
    return 0


def cmd_run(config: Config, client: BnetClient, store: Store) -> int:
    log(
        f"collecting houses {', '.join(map(str, config.house_ids))} "
        f"every {config.poll_minutes} min. Ctrl+C to stop."
    )
    # Export what we already have right away: installing or updating the addon replaces
    # Data.lua with the empty placeholder, and the next new data can be an hour off.
    if store.has_snapshots():
        try:
            export(config, store, log)
        except OSError as exc:
            log(f"error: {exc}")
    while True:
        try:
            if collect_once(config, client, store, log):
                export(config, store, log)
        except (BnetError, OSError) as exc:
            log(f"error: {exc} (will retry)")
        time.sleep(config.poll_minutes * 60)


def cmd_deals(config: Config, client: BnetClient, store: Store, limit: int) -> int:
    now = int(time.time())
    for house_id in config.house_ids:
        values = store.item_values(house_id, now)
        cut = config.ah_cut(house_id)
        deals = store.deals(house_id, values, cut, config.min_confidence, config.min_profit_copper, limit)
        print(f"== house {house_id} {store.house_name(house_id) or ''} (cut {cut:.0%})")
        if not deals:
            print("  no deals yet (needs a few hours of history to build confidence)")
        for d in deals:
            cached, name = store.cached_name(d.item_id)
            if not cached:
                name = client.item_name(d.item_id)
                store.cache_name(d.item_id, name)
            print(
                f"  {name or f'item {d.item_id}'}: {d.quantity}x up to {gold(d.max_unit_price)}"
                f" | market {gold(d.market_value)} | profit {gold(d.profit)}"
                f" | conf {d.confidence:.2f}"
            )
    return 0


def cmd_status(config: Config, store: Store) -> int:
    print(f"database: {store.path}")
    rows = store.stats()
    if not rows:
        print("no snapshots yet")
    for house_id, kind, count, first, last in rows:
        print(
            f"house {house_id} {kind}: {count} snapshots, "
            f"{datetime.fromtimestamp(first):%Y-%m-%d %H:%M} -> "
            f"{datetime.fromtimestamp(last):%Y-%m-%d %H:%M}"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="auctionwhore", description="WoW: Forever auction house collector")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--config", type=Path, help="config file (default: per-user config dir)")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("init", help="create a config file to fill in")
    sub.add_parser("config-path", help="print where the config file lives")
    probe = sub.add_parser("probe", help="check the Battle.net routes work and show what they return")
    probe.add_argument("--house", type=int)
    sub.add_parser("houses", help="list auction houses and their IDs")
    sub.add_parser("collect", help="fetch once, store, and export Data.lua")
    sub.add_parser("run", help="collect forever on the configured interval (default)")
    sub.add_parser("export", help="re-export Data.lua from stored data")
    deals = sub.add_parser("deals", help="show current below-market listings")
    deals.add_argument("--limit", type=int, default=25)
    sub.add_parser("status", help="show what has been collected")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config_path: Path = args.config or default_config_path()
    command: str | None = args.command

    if command == "config-path":
        print(config_path)
        return 0
    if command == "init" or (command is None and not config_path.exists()):
        code = cmd_init(config_path)
        if command is None:
            _pause_if_double_clicked()
        return code

    try:
        config = load_config(config_path)
    except ConfigError as exc:
        print(f"Config problem: {exc}", file=sys.stderr)
        print(f"Config file: {config_path}", file=sys.stderr)
        if command is None:
            _pause_if_double_clicked()
        return 2

    client = BnetClient(config.client_id, config.client_secret, config.region)
    store = Store(config.db_path)
    try:
        match command:
            case "probe":
                return cmd_probe(config, client, args.house)
            case "houses":
                return cmd_houses(config, client)
            case "collect":
                return cmd_collect(config, client, store)
            case "export":
                export(config, store, log)
                return 0
            case "deals":
                return cmd_deals(config, client, store, args.limit)
            case "status":
                return cmd_status(config, store)
            case _:
                return cmd_run(config, client, store)
    except KeyboardInterrupt:
        log("stopped")
        return 0
    except (BnetError, ValueError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        if command is None:
            _pause_if_double_clicked()
        return 1
    finally:
        store.close()
        client.close()


def _pause_if_double_clicked() -> None:
    """Keep the console window open when the exe was launched from Explorer/Finder."""
    if getattr(sys, "frozen", False) and sys.stdin and sys.stdin.isatty():
        with contextlib.suppress(EOFError):
            input("Press Enter to close...")


if __name__ == "__main__":
    sys.exit(main())
