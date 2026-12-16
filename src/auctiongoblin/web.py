"""Local dashboard: JSON API plus a single page with charts, served on 127.0.0.1 only."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from urllib.parse import parse_qs, urlparse

from .config import BLACKWATER_HOUSE_IDS, Config
from .history_sources import SUPPORTED_REGIONS, UMBRAL_HOME, FlowCache
from .hold import EXPERIMENTAL_HORIZONS, HORIZONS, select
from .market import HOLD_HISTORY_S, AnalysisCache, HoldCache, flip_position, hold_sales, item_chart
from .store import Store

LIQUIDITY_LOOKUPS = 20  # tk.gg sales fetched for at most this many hold candidates
LOOKUP_BUDGET_S = 20.0  # ...and for at most this long per request


class Dashboard:
    def __init__(self, config: Config, cache: AnalysisCache, flows: FlowCache | None = None) -> None:
        self.config = config
        self.cache = cache
        self.hold_cache = HoldCache(config)
        self.flows = flows or FlowCache()
        self.store = Store(config.db_path, shared=True)
        self.lock = threading.Lock()  # one query at a time on the shared connection

    def set_config(self, config: Config, cache: AnalysisCache) -> None:
        """Apply saved settings without restarting; reopens the database if it moved."""
        with self.lock:
            if config.db_path != self.store.path:
                self.store.close()
                self.store = Store(config.db_path, shared=True)
            self.config = config
            self.cache = cache
            self.hold_cache = HoldCache(config)

    def close(self) -> None:
        with self.lock:
            self.store.close()
            self.flows.close()

    def houses(self) -> list[dict[str, object]]:
        with self.lock:
            return [
                {
                    "id": house_id,
                    "name": self.store.house_name(house_id) or f"House {house_id}",
                    "cut": self.config.ah_cut(house_id),
                    "blackwater": house_id in BLACKWATER_HOUSE_IDS,
                }
                for house_id in self.config.house_ids
            ]

    def analysis(self, house_id: int) -> dict[str, object] | None:
        with self.lock:
            config = self.config
            analysis = self.cache.get(self.store, house_id)
            if analysis is None:
                return None
            names = self.store.names(analysis.signals)
            books = self.store.order_books(
                house_id, {s.item_id: s.buy_below for s in analysis.signals.values() if s.action == "BUY"}
            )
        cut = config.ah_cut(house_id)
        signals = []
        for signal in analysis.signals.values():
            row = asdict(signal)
            row["name"] = names.get(signal.item_id)
            book = books.get(signal.item_id)
            flip = flip_position(book, signal.fair, signal.sold_per_day, cut) if book else None
            row["flip"] = asdict(flip) if flip else None
            signals.append(row)
        bt = analysis.backtest
        return {
            "house": house_id,
            "firstTs": analysis.first_ts,
            "lastTs": analysis.last_ts,
            "historyDays": round(analysis.history_days, 1),
            "computedAt": analysis.computed_at,
            "cut": config.ah_cut(house_id),
            "minProfit": config.min_profit_copper,
            "backtest": {
                "signals": bt.signals,
                "hits": bt.hits,
                "hitRate": round(bt.hit_rate, 3),
                "medianReturnPct": bt.median_return_pct,
                "items": bt.items,
            },
            "signals": signals,
        }

    def item(self, house_id: int, item_id: int) -> dict[str, object] | None:
        with self.lock:
            chart = item_chart(self.store, house_id, item_id, self.config.ah_cut(house_id))
            analysis = self.cache.get(self.store, house_id)
            name = self.store.names([item_id]).get(item_id)
            key = (self.config.region, self.config.ruleset_id, house_id, item_id)
        if chart is None:
            return None
        signal = analysis.signals.get(item_id) if analysis else None
        flow = self.flows.get(key)  # one item a person opened: tk.gg's intended use
        return {
            "itemId": item_id,
            "name": name,
            "daily": chart.daily,
            "downsidePct": chart.downside_pct,
            "tkSalesPerDay": flow.sold_per_day if flow else None,
            "hours": chart.series.hours,
            "market": chart.series.market,
            "min": chart.series.min_price,
            "quantity": chart.series.quantity,
            "salesPerDay": chart.sales_per_day,
            "hourProfile": chart.hour_profile,
            "signal": asdict(signal) if signal else None,
        }

    def hold(self, house_id: int, horizon: int) -> dict[str, object]:
        if horizon not in HORIZONS:
            raise ValueError(f"horizon must be one of {', '.join(map(str, HORIZONS))}")
        # Read under the lock; analyse and look up sales outside it, so the rest of the
        # dashboard isn't kept waiting.
        with self.lock:
            config, hold_cache = self.config, self.hold_cache
            version = self.store.daily_version(house_id)
            analysis = hold_cache.cached(house_id, version)
            rows = None
            if analysis is None and version:
                rows = list(self.store.daily_history(house_id, int(time.time()) - HOLD_HISTORY_S))
            own = self.cache.get(self.store, house_id)
        if rows is not None:
            analysis = hold_cache.compute(house_id, version, rows)
        base: dict[str, object] = {
            "house": house_id,
            "horizon": horizon,
            "experimental": horizon in EXPERIMENTAL_HORIZONS,
            "credit": UMBRAL_HOME,
            "backfill": config.history_backfill and config.region in SUPPORTED_REGIONS,
        }
        if analysis is None:
            return {**base, "available": False}

        sales = hold_sales(
            own,
            self.flows,
            lambda item_id: (config.region, config.ruleset_id, house_id, item_id),
            LIQUIDITY_LOOKUPS,
            LOOKUP_BUDGET_S,
        )
        live = {i: s.min_price for i, s in own.signals.items()} if own else {}
        selection = select(analysis, horizon, sales, live)
        with self.lock:
            names = self.store.names(p.candidate.item_id for p in selection.picks)
        rows_out = []
        for p in selection.picks:
            row = asdict(p.candidate)
            own_outcome = p.candidate.own.get(horizon)
            row.update(
                own=asdict(own_outcome) if own_outcome else None,
                name=names.get(p.candidate.item_id),
                validated=p.validated,
                soldPerDay=p.sold_per_day,
                salesSource=p.sales_source,
                entry=p.entry,
                position=asdict(p.position) if p.position else None,
            )
            rows_out.append(row)
        return {
            **base,
            "available": True,
            "firstDay": analysis.first_day,
            "lastDay": analysis.last_day,
            "items": analysis.items,
            "validations": {s: asdict(v) for s, v in analysis.validations[horizon].items()},
            "candidates": rows_out,
            "unknownSales": selection.unknown_sales,
            "illiquid": selection.illiquid,
        }


def make_handler(dashboard: Dashboard) -> type[BaseHTTPRequestHandler]:
    page = resources.files("auctiongoblin").joinpath("dashboard.html").read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - stdlib signature
            pass  # keep the collector console readable

        def do_GET(self) -> None:  # noqa: N802 - stdlib naming
            url = urlparse(self.path)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            routes: dict[str, Callable[[], object]] = {
                "/api/houses": dashboard.houses,
                "/api/analysis": lambda: dashboard.analysis(_int(query, "house")),
                "/api/item": lambda: dashboard.item(_int(query, "house"), _int(query, "item")),
                "/api/hold": lambda: dashboard.hold(
                    _int(query, "house"), _int(query, "horizon") if "horizon" in query else HORIZONS[0]
                ),
            }
            if url.path in ("/", "/index.html"):
                self._send(HTTPStatus.OK, page, "text/html; charset=utf-8")
                return
            route = routes.get(url.path)
            if route is None:
                self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")
                return
            try:
                body = route()
            except ValueError as exc:
                self._send(HTTPStatus.BAD_REQUEST, str(exc).encode(), "text/plain")
                return
            if body is None:
                self._send(HTTPStatus.NOT_FOUND, b"no data yet", "text/plain")
                return
            self._send(HTTPStatus.OK, json.dumps(body).encode(), "application/json")

        def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

    return Handler


def _int(query: dict[str, str], key: str) -> int:
    try:
        return int(query[key])
    except (KeyError, ValueError) as exc:
        raise ValueError(f"query parameter {key} must be an integer") from exc


class DashboardServer:
    """The HTTP server and its Dashboard, served from a background thread."""

    def __init__(self, dashboard: Dashboard, port: int) -> None:
        self.dashboard = dashboard
        self.port = port
        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(dashboard))
        self.thread = threading.Thread(target=self.httpd.serve_forever, name="dashboard", daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.dashboard.close()


def start_dashboard(config: Config, cache: AnalysisCache) -> DashboardServer:
    """Serve in a background thread. Raises OSError if the port is taken."""
    dashboard = Dashboard(config, cache)
    try:
        return DashboardServer(dashboard, config.dashboard_port)
    except OSError:
        dashboard.close()
        raise
