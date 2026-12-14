"""Local dashboard: JSON API plus a single page with charts, served on 127.0.0.1 only."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from urllib.parse import parse_qs, urlparse

from .config import BLACKWATER_HOUSE_IDS, Config
from .market import AnalysisCache, item_chart
from .store import Store


class Dashboard:
    def __init__(self, config: Config, cache: AnalysisCache) -> None:
        self.config = config
        self.cache = cache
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

    def close(self) -> None:
        with self.lock:
            self.store.close()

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
        signals = []
        for signal in analysis.signals.values():
            row = asdict(signal)
            row["name"] = names.get(signal.item_id)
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
            chart = item_chart(self.store, house_id, item_id)
            analysis = self.cache.get(self.store, house_id)
            name = self.store.names([item_id]).get(item_id)
        if chart is None:
            return None
        signal = analysis.signals.get(item_id) if analysis else None
        return {
            "itemId": item_id,
            "name": name,
            "hours": chart.series.hours,
            "market": chart.series.market,
            "min": chart.series.min_price,
            "quantity": chart.series.quantity,
            "salesPerDay": chart.sales_per_day,
            "hourProfile": chart.hour_profile,
            "signal": asdict(signal) if signal else None,
        }


def make_handler(dashboard: Dashboard) -> type[BaseHTTPRequestHandler]:
    page = resources.files("auctionwhore").joinpath("dashboard.html").read_bytes()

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
