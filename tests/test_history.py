from pathlib import Path

import httpx
import pytest

from auctiongoblin.history_sources import (
    FlowCache,
    HistoryError,
    fetch_tk_item,
    fetch_umbral_house,
    parse_tk_item,
    parse_umbral_house,
)
from auctiongoblin.listings import Listing
from auctiongoblin.store import DailyRow, Store

DAY = 86400
D0 = 1_800_000_000 - 1_800_000_000 % DAY
HOUR = 3600


def umbral_payload(scanned: int) -> dict[str, object]:
    return {
        "res": "1d",
        "ts": scanned,
        "days": [D0, D0 + DAY],
        "fields": ["minp", "mkt", "med", "qty"],
        "items": {
            "7": [[90, 100.4, 110, 5.5], [80, 95, 100, 4]],
            "8": [None, [10, 12, 13, 2]],
            "bad": [[1, 1, 1, 1]],
        },
    }


def test_umbral_rows_mark_the_running_day_as_partial():
    rows = parse_umbral_house(umbral_payload(scanned=D0 + DAY + 5 * HOUR))

    assert rows == [
        DailyRow(7, D0, 90, 100, 110, 5.5, True),
        DailyRow(7, D0 + DAY, 80, 95, 100, 4.0, False),
        DailyRow(8, D0 + DAY, 10, 12, 13, 2.0, False),
    ]


def test_umbral_fetch_asks_for_one_house():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=umbral_payload(D0 + 3 * DAY))

    http = httpx.Client(transport=httpx.MockTransport(handler))
    rows = fetch_umbral_house(http, "us", 113)

    assert len(rows) == 3
    assert seen[0].url.params["region"] == "us"
    assert seen[0].url.params["house"] == "113"


def test_store_prefers_complete_days_and_umbral_over_partial_own_days(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite")
    own_partial = DailyRow(7, D0, 50, 50, 50, 1, False)
    umbral_full = DailyRow(7, D0, 90, 100, 110, 5, True)
    own_full = DailyRow(7, D0, 60, 60, 60, 2, True)

    store.save_daily(111, [own_partial], "own")
    store.save_daily(111, [umbral_full], "umbral")
    store.save_daily(111, [own_full], "own")  # loses: Umbral covers every hour

    assert list(store.daily_history(111, 0)) == [(7, D0, 90, 100, 110, 5.0, 1)]


def test_own_rollup_fills_days_umbral_lacks_and_marks_coverage(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite")
    for h in range(3):
        store.ingest(111, "items", [Listing(h, 7, 2, 100 + h, "LONG")], D0 + h * HOUR, f"v{h}")

    store.rollup_own_days(111)

    ((item, day, low, market, _median, qty, complete),) = list(store.daily_history(111, 0))
    assert (item, day, low, market, qty, complete) == (7, D0, 100, 101, 2.0, 0)


def test_sales_per_day_counts_only_hours_that_were_watched(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite")
    # Two short sessions two days apart: 2 hours covered in total.
    for ts in (D0, D0 + HOUR, D0 + 2 * DAY, D0 + 2 * DAY + HOUR):
        store.ingest(111, "items", [], ts, f"v{ts}")

    assert store.covered_seconds(111, 0) == 2 * HOUR


def tk_payload() -> dict[str, object]:
    start = D0 * 1000
    times = [start + h * HOUR * 1000 for h in range(48)]
    return {
        "f": ["ask", "sold"],
        "series": {"t": times, "ask": [100] * 48, "sold": [None] + [2] * 47},
    }


def test_tk_sales_per_day_uses_hours_with_a_comparison():
    flow = parse_tk_item(tk_payload())

    assert flow.hours[0] == D0
    assert flow.sold_per_day == 48.0  # 2 a hour


def test_tk_unknown_item_is_none_and_cache_reuses_answers():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/item/1"):
            return httpx.Response(404)
        return httpx.Response(200, json=tk_payload())

    http = httpx.Client(transport=httpx.MockTransport(handler))
    assert fetch_tk_item(http, "us", 2, 113, 1) is None
    assert fetch_tk_item(http, "kr", 2, 113, 5) is None  # not covered: no request

    cache = FlowCache(http)
    first = cache.get(("us", 2, 113, 5))
    again = cache.get(("us", 2, 113, 5))

    assert first is again
    assert calls == ["/api/m/us-2-113/item/1", "/api/m/us-2-113/item/5"]


def test_a_changed_tk_format_is_an_error_and_counts_as_no_data():
    payload = tk_payload()
    payload["series"]["sold"] = payload["series"]["sold"][:-5]  # type: ignore[index]

    with pytest.raises(HistoryError):
        parse_tk_item(payload)
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payload)))
    assert FlowCache(http).get(("us", 2, 113, 5)) is None


def test_coverage_counts_each_auction_kind_separately(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite")
    for h in range(7):  # commodities every hour
        store.ingest(111, "commodities", [], D0 + h * HOUR, f"c{h}")
    for h in (0, 6):  # items missed five hours: no sales inferable in between
        store.ingest(111, "items", [], D0 + h * HOUR, f"i{h}")

    assert store.covered_seconds(111, 0, "commodities") == 6 * HOUR
    assert store.covered_seconds(111, 0, "items") == 0


def test_daily_version_moves_only_when_complete_days_change(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite")
    store.save_daily(111, [DailyRow(7, D0, 50, 50, 50, 1, False)], "own")
    assert store.daily_version(111) == 0  # today's running row: analyses don't use it

    store.save_daily(111, [DailyRow(7, D0, 60, 60, 60, 2, True)], "own")  # the day completes
    completed = store.daily_version(111)
    assert completed > 0

    assert store.save_daily(111, [DailyRow(7, D0, 60, 60, 60, 2, True)], "own") == 0  # no change
    assert store.daily_version(111) == completed


def test_rollup_resumes_from_the_last_summarised_day(tmp_path: Path):
    from auctiongoblin.collector import rollup_days
    from auctiongoblin.config import Config

    config = Config(client_id="a", client_secret="b", house_ids=(111,), data_dir=tmp_path)
    store = Store(config.db_path)
    for d in range(5):
        store.ingest(111, "items", [Listing(d, 7, 1, 100, "LONG")], D0 + d * DAY, f"v{d}")
    rollup_days(config, store)
    assert store.latest_own_day(111) == D0 + 4 * DAY

    calls: list[int] = []
    original = store.rollup_own_days
    store.rollup_own_days = lambda house, since=0: calls.append(since) or original(house, since)  # type: ignore[method-assign]
    rollup_days(config, store)

    assert calls == [D0 + 3 * DAY]  # the last day again (it may have filled in), not all history
