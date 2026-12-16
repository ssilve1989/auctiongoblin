"""Command-line entry point. Run with no arguments to set up (first run) or start collecting."""

from __future__ import annotations

import argparse
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from . import __version__
from .app import AppController, echo_to_console, setup_problem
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
from .market import AnalysisCache
from .service import LogBuffer
from .store import Store
from .updater import UpdateError, apply_update, fetch_latest, is_newer, plan_update, running_executable
from .web import start_dashboard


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


def start_dashboard_logged(config: Config, cache: AnalysisCache) -> bool:
    try:
        start_dashboard(config, cache)
    except OSError as exc:
        log(f"dashboard not started on port {config.dashboard_port}: {exc}")
        return False
    log(f"dashboard: http://127.0.0.1:{config.dashboard_port}")
    return True


def cmd_run(config_path: Path, relaunch_args: list[str]) -> int:
    """Headless collection: the dashboard, the collector loop and self-updates, no window."""
    buffer = LogBuffer(echo=echo_to_console)
    app = AppController(config_path, buffer, relaunch_args)
    problem = setup_problem(app.config)
    if problem:
        print(f"Config problem: {problem}\nConfig file: {config_path}", file=sys.stderr)
        return 2
    exiting = threading.Event()
    app.on_exit = exiting.set
    # After an update the new version runs in this terminal and this process waits for
    # it, so the log stays visible and Ctrl+C still stops it.
    app.detach_relaunch = False
    try:
        server = app.start_server(attempts=10)
        buffer(f"dashboard: {server.url}")
    except OSError as exc:
        buffer(f"dashboard not started on port {app.config.dashboard_port}: {exc}")
    app.start()
    buffer("Ctrl+C to stop.")
    try:
        # Ends when an update has launched the new version, or the loop died.
        while not exiting.wait(1):
            if not app.service.running and not app.update.applying:
                return 1
    finally:
        app.close()
    return wait_for(app.relaunched) if app.relaunched else 0


def wait_for(process: subprocess.Popen[bytes]) -> int:
    """Wait for the updated version. Ctrl+C reaches it too (same console); let it stop."""
    while True:
        try:
            return process.wait()
        except KeyboardInterrupt:
            continue


def cmd_update(config: Config, check_only: bool) -> int:
    try:
        release = fetch_latest(config.update_repo, config.github_token)
    except UpdateError as exc:
        print(f"update check failed: {exc}", file=sys.stderr)
        return 1
    if not is_newer(release):
        print(f"up to date: {__version__} (latest release {release.tag})")
        return 0
    print(f"update available: {__version__} -> {release.tag} {release.url}")
    if check_only:
        return 0
    exe = running_executable()
    if exe is None:
        print("running from source: update with git pull instead", file=sys.stderr)
        return 1
    try:
        apply_update(plan_update(release), exe, config.addon_dir, config.github_token, log)
    except (UpdateError, OSError) as exc:
        print(f"update failed: {exc}", file=sys.stderr)
        return 1
    print("done. Start auctiongoblin again to use the new version.")
    return 0


def cmd_dashboard(config: Config) -> int:
    if not start_dashboard_logged(config, AnalysisCache(config)):
        return 1
    log("serving stored data only (not collecting). Ctrl+C to stop.")
    while True:
        time.sleep(3600)


def cmd_signals(config: Config, store: Store, limit: int) -> int:
    cache = AnalysisCache(config)
    for house_id in config.house_ids:
        analysis = cache.get(store, house_id)
        print(f"== house {house_id} {store.house_name(house_id) or ''}")
        if analysis is None:
            print("  no data yet")
            continue
        print(f"  {analysis.history_days:.1f} days of history, {len(analysis.signals)} items")
        names = store.names(analysis.signals)
        for action in ("BUY", "SELL"):
            picked = sorted(
                (s for s in analysis.signals.values() if s.action == action),
                key=lambda s: (
                    max(0, s.profit_per_unit) * max(1.0, s.sold_per_day) if action == "BUY" else s.z
                ),
                reverse=True,
            )[:limit]
            print(f"  {action} ({sum(1 for s in analysis.signals.values() if s.action == action)})")
            for s in picked:
                price = f"buy under {gold(s.buy_below)}" if action == "BUY" else f"list at {gold(s.sell_at)}"
                print(
                    f"    {names.get(s.item_id) or f'item {s.item_id}'}: {price} | now {gold(s.min_price)}"
                    f" | normal {gold(s.fair)} | {s.sold_per_day:.1f}/day | {s.reason}"
                )
    return 0


def cmd_backtest(config: Config, store: Store) -> int:
    cache = AnalysisCache(config)
    for house_id in config.house_ids:
        analysis = cache.get(store, house_id)
        if analysis is None:
            print(f"house {house_id}: no data yet")
            continue
        bt = analysis.backtest
        print(
            f"house {house_id}: {analysis.history_days:.1f} days, "
            f"{bt.items} liquid items with enough history, "
            f"{bt.signals} BUY signals, {bt.hit_rate:.0%} profitable after the cut, "
            f"median return {bt.median_return_pct:+.1f}% over 3 days"
        )
        if bt.signals < 10:
            print("  too few signals to judge yet; keep collecting")
    return 0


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
    parser = argparse.ArgumentParser(prog="auctiongoblin", description="WoW: Forever auction house collector")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--config", type=Path, help="config file (default: per-user config dir)")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("init", help="create a config file to fill in")
    sub.add_parser("config-path", help="print where the config file lives")
    probe = sub.add_parser("probe", help="check the Battle.net routes work and show what they return")
    probe.add_argument("--house", type=int)
    sub.add_parser("houses", help="list auction houses and their IDs")
    sub.add_parser("collect", help="fetch once, store, and export Data.lua")
    gui = sub.add_parser("gui", help="open the app window (default when run with no command)")
    gui.add_argument("--self-test", action="store_true", help=argparse.SUPPRESS)
    sub.add_parser("run", help="collect forever without a window, updating itself if enabled")
    update = sub.add_parser("update", help="install the latest GitHub release (collector and addon)")
    update.add_argument("--check", action="store_true", help="only report whether an update exists")
    sub.add_parser("export", help="re-export Data.lua from stored data")
    deals = sub.add_parser("deals", help="show current below-market listings")
    deals.add_argument("--limit", type=int, default=25)
    sub.add_parser("status", help="show what has been collected")
    signals = sub.add_parser("signals", help="print the strongest BUY and SELL signals")
    signals.add_argument("--limit", type=int, default=15)
    sub.add_parser("backtest", help="how the BUY rule would have done on stored history")
    sub.add_parser("dashboard", help="serve the dashboard for stored data without collecting")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config_path: Path = args.config or default_config_path()
    command: str | None = args.command

    passthrough = ["--config", str(args.config)] if args.config else []

    if command == "config-path":
        print(config_path)
        return 0
    if command is None:
        # Double-clicking the packaged app opens the window. From source, keep the old
        # behaviour: create the config on first run, otherwise collect without a window.
        if running_executable() is not None:
            command = "gui"
        elif not config_path.exists():
            command = "init"
        else:
            command = "run"
    if command == "gui":
        from .gui import run_gui, self_test  # pywebview loads only when a window is wanted

        if getattr(args, "self_test", False):
            return self_test()
        return run_gui(config_path, passthrough)
    if command == "init":
        return cmd_init(config_path)
    if command == "update":
        try:
            return cmd_update(load_config(config_path, require_credentials=False), args.check)
        except ConfigError as exc:
            print(f"Config problem: {exc}", file=sys.stderr)
            return 2

    try:
        config = load_config(config_path)
    except ConfigError as exc:
        print(f"Config problem: {exc}", file=sys.stderr)
        print(f"Config file: {config_path}", file=sys.stderr)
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
            case "signals":
                return cmd_signals(config, store, args.limit)
            case "backtest":
                return cmd_backtest(config, store)
            case "dashboard":
                return cmd_dashboard(config)
            case "run":
                store.close()  # the collector thread opens its own connection
                return cmd_run(config_path, [*passthrough, "run"])
            case _:
                raise AssertionError(f"unhandled command {command}")
    except KeyboardInterrupt:
        log("stopped")
        return 0
    except (BnetError, ValueError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        store.close()
        client.close()


if __name__ == "__main__":
    sys.exit(main())
