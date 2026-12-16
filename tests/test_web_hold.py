import math
from pathlib import Path

import httpx

from auctiongoblin.collector import BACKFILL_EVERY_S, backfill_history
from auctiongoblin.config import Config
from auctiongoblin.history_sources import FlowCache
from auctiongoblin.market import AnalysisCache, FlipPosition, flip_position
from auctiongoblin.store import DailyRow, Store
from auctiongoblin.web import Dashboard

DAY = 86400
HOUR = 3600
D0 = 1_800_000_000 - 1_800_000_000 % DAY


def wobble(n: int, base: int = 100_000, phase: float = 0.0) -> list[int]:
    return [int(base * (1 + 0.02 * math.sin(i * 1.7 + phase))) for i in range(n)]


def daily(item_id: int, prices: list[int]) -> list[DailyRow]:
    return [DailyRow(item_id, D0 + d * DAY, p, p, p, 50, True) for d, p in enumerate(prices)]


def tk_handler(sold_per_hour: dict[int, int | None]):
    """tk.gg stand-in: per item, units sold each hour (None: 404)."""
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        item = int(request.url.path.rsplit("/", 1)[1])
        calls.append(item)
        sold = sold_per_hour.get(item)
        if sold is None:
            return httpx.Response(404)
        times = [(D0 + h * HOUR) * 1000 for h in range(48)]
        return httpx.Response(200, json={"f": ["ask", "sold"], "series": {"t": times, "sold": [sold] * 48}})

    return handler, calls


def make_dashboard(tmp_path: Path, sold_per_hour: dict[int, int | None]) -> tuple[Dashboard, list[int]]:
    config = Config(client_id="a", client_secret="b", house_ids=(111,), data_dir=tmp_path)
    store = Store(config.db_path)
    rows: list[DailyRow] = []
    for item in (7, 8, 9):
        prices = wobble(20, phase=item)
        prices[-1] = 80_000  # all three dip on the last day
        rows += daily(item, prices)
    store.save_daily(111, rows, "umbral")
    store.close()
    handler, calls = tk_handler(sold_per_hour)
    flows = FlowCache(httpx.Client(transport=httpx.MockTransport(handler)))
    return Dashboard(config, AnalysisCache(config), flows), calls


def test_hold_lists_liquid_candidates_and_hides_unknown_or_illiquid_ones(tmp_path: Path):
    dashboard, calls = make_dashboard(tmp_path, {7: 2, 8: 0, 9: None})

    result = dashboard.hold(111, 3)

    assert result["available"] is True
    assert [c["item_id"] for c in result["candidates"]] == [7]
    row = result["candidates"][0]
    assert row["strategy"] == "dip"
    assert row["soldPerDay"] == 48.0
    assert row["salesSource"] == "tk.gg"
    assert row["position"]["units"] == 36  # a quarter of 3 days of sales
    assert row["position"]["expected_profit"] is None  # nothing validated on 20 days
    assert result["unknownSales"] == 1 and result["illiquid"] == 1
    assert sorted(calls) == [7, 8, 9]

    dashboard.hold(111, 3)
    assert len(calls) == 3  # cached for the hour
    dashboard.close()


def test_hold_without_history_says_so(tmp_path: Path):
    config = Config(client_id="a", client_secret="b", house_ids=(111,), data_dir=tmp_path)
    flows = FlowCache(httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404))))
    dashboard = Dashboard(config, AnalysisCache(config), flows)

    assert dashboard.hold(111, 3)["available"] is False
    dashboard.close()


def test_flip_position_buys_cheapest_first_up_to_two_days_of_sales():
    book = [(800, 3), (850, 10)]

    pos = flip_position(book, fair=1000, sold_per_day=4, cut=0.05)

    assert pos == FlipPosition(units=8, capital=3 * 800 + 5 * 850, profit=8 * 950 - 6650, days_to_sell=2.0)
    assert flip_position([], 1000, 4, 0.05) is None


def umbral_http(seen: list[str]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.params["house"])
        return httpx.Response(
            200,
            json={
                "ts": D0 + 2 * DAY,
                "days": [D0],
                "fields": ["minp", "mkt", "med", "qty"],
                "items": {"7": [[90, 100, 110, 5]]},
            },
        )

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_backfill_runs_once_a_day_per_house(tmp_path: Path):
    config = Config(client_id="a", client_secret="b", house_ids=(111, 116), data_dir=tmp_path)
    store = Store(config.db_path)
    seen: list[str] = []
    http = umbral_http(seen)

    assert backfill_history(config, store, http, lambda _m: None, now=D0 + 3 * DAY)
    assert not backfill_history(config, store, http, lambda _m: None, now=D0 + 3 * DAY + HOUR)
    assert backfill_history(config, store, http, lambda _m: None, now=D0 + 3 * DAY + BACKFILL_EVERY_S)

    assert seen == ["111", "116", "111", "116"]
    assert list(store.daily_history(111, 0)) == [(7, D0, 90, 100, 110, 5.0, 1)]


def test_backfill_respects_the_setting_and_region(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite")
    seen: list[str] = []
    http = umbral_http(seen)
    off = Config(client_id="a", client_secret="b", house_ids=(111,), history_backfill=False)
    korea = Config(client_id="a", client_secret="b", house_ids=(111,), region="kr")

    assert not backfill_history(off, store, http, lambda _m: None)
    assert not backfill_history(korea, store, http, lambda _m: None)
    assert seen == []


def test_a_house_umbral_does_not_know_is_not_retried_every_cycle(tmp_path: Path):
    config = Config(client_id="a", client_secret="b", house_ids=(115,), data_dir=tmp_path)
    store = Store(config.db_path)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.params["house"])
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    backfill_history(config, store, http, lambda _m: None, now=D0)
    backfill_history(config, store, http, lambda _m: None, now=D0 + HOUR)

    assert calls == ["115"]


def test_backfilled_items_are_queued_for_names_after_signals(tmp_path: Path):
    from auctiongoblin.app import name_priority

    config = Config(client_id="a", client_secret="b", house_ids=(111,), data_dir=tmp_path)
    store = Store(config.db_path)
    store.save_daily(111, daily(42, [100_000]) + daily(43, [100_000]), "umbral")

    assert name_priority(AnalysisCache(config), store, config) == [42, 43]
