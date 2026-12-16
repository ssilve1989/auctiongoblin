from pathlib import Path

from luaparser import ast

from auctiongoblin.export_lua import HouseExport, render, write_atomic
from auctiongoblin.listings import Listing
from auctiongoblin.store import MIGRATIONS, Store

HOUR = 3600
T0 = 1_800_000_000


def snapshot(store: Store, ts: int, listings: list[Listing], kind="items"):
    return store.ingest(111, kind, listings, ts, f"lm-{ts}")


def stable_market(store: Store, hours: int, item_id=7, price=1000):
    """Each hour one listing sells (vanishes with VERY_LONG left) and a new one appears."""
    for h in range(hours):
        snapshot(
            store,
            T0 + h * HOUR,
            [
                Listing(1000 + h, item_id, 1, price, "VERY_LONG"),
                Listing(5000, item_id, 5, price, "VERY_LONG"),
            ],
        )


def test_ingest_infers_sales_between_snapshots(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite")

    first = snapshot(store, T0, [Listing(1, 7, 1, 100, "VERY_LONG")])
    second = snapshot(store, T0 + HOUR, [])

    assert first.sales_inferred == 0
    assert second.sales_inferred == 1


def test_no_sales_inferred_across_a_long_gap(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite")

    snapshot(store, T0, [Listing(1, 7, 1, 100, "VERY_LONG")])
    result = snapshot(store, T0 + 10 * HOUR, [])

    assert result.sales_inferred == 0


def test_item_values_and_deals(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite")
    stable_market(store, hours=30)
    # Latest snapshot: someone lists 3 units at 40% of market.
    snapshot(store, T0 + 30 * HOUR, [Listing(9999, 7, 3, 400, "VERY_LONG")])
    now = T0 + 30 * HOUR

    values = store.item_values(111, now)
    deals = store.deals(111, values, cut=0.05, min_confidence=0.4, min_profit=1)

    value = values[7]
    assert 900 <= value.market_value <= 1000
    assert value.min_price == 400
    assert value.sold_per_day > 1
    assert value.confidence >= 0.4
    [deal] = deals
    assert deal.item_id == 7
    assert deal.quantity == 3
    assert deal.profit == 3 * (int(value.market_value * 0.95) - 400)


def test_low_confidence_items_are_not_deals(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite")
    snapshot(store, T0, [Listing(1, 7, 1, 1000, "LONG")])
    snapshot(store, T0 + HOUR, [Listing(2, 7, 1, 100, "LONG")])

    values = store.item_values(111, T0 + HOUR)

    assert store.deals(111, values, cut=0.05, min_confidence=0.4, min_profit=1) == []


def test_rendered_data_file_is_valid_lua(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite")
    stable_market(store, hours=5)
    values = store.item_values(111, T0 + 5 * HOUR)
    house = HouseExport(111, 'Stormwind "Trade" House', 0.05, values, deals=[])

    content = render("us", 2, T0, [house])
    path = write_atomic(tmp_path, content)

    ast.parse(path.read_text())
    assert "[7]={" in content
    assert 'Stormwind \\"Trade\\" House' in content


def test_old_database_is_migrated_in_place(tmp_path: Path):
    import sqlite3

    from auctiongoblin.store import SCHEMA

    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(SCHEMA)  # the v0.1/v0.2 layout, user_version 0
    old.execute(
        "INSERT INTO item_snapshots (snapshot_id, house_id, item_id, ts, min_price, market_price, "
        "median_price, quantity, auctions) VALUES (1, 111, 7, 100, 5, 6, 7, 8, 9)"
    )
    old.commit()
    old.close()

    store = Store(path)

    assert store.conn.execute("PRAGMA user_version").fetchone() == (len(MIGRATIONS),)
    row = store.conn.execute("SELECT market_price, listed_new, sold FROM item_snapshots").fetchone()
    assert row == (6, None, None)
    Store(path).close()  # reopening doesn't re-run migrations


def test_flow_columns_record_new_listings_and_sales(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite")

    snapshot(store, T0, [Listing(1, 7, 1, 100, "VERY_LONG")])
    second = snapshot(store, T0 + HOUR, [Listing(2, 7, 3, 120, "VERY_LONG")])

    rows = store.conn.execute(
        "SELECT snapshot_id, listed_new, sold FROM item_snapshots ORDER BY snapshot_id"
    ).fetchall()
    assert rows == [(1, None, None), (second.snapshot_id, 3, 1)]


def test_server_time_is_used_when_sane():
    from auctiongoblin.collector import data_time

    fetched = 1_800_000_000
    header = "Fri, 15 Jan 2027 07:40:00 GMT"  # 1800000000 is 08:00:00 that day
    assert data_time(header, fetched) == fetched - 20 * 60
    assert data_time(None, fetched) == fetched
    assert data_time("garbage", fetched) == fetched
    assert data_time("Thu, 01 Jan 2026 00:00:00 GMT", fetched) == fetched  # implausibly old


def test_data_file_loads_past_lua_constant_limit():
    """Lua 5.1 caps a function at ~262k constants; 10 houses x 8,000 items is ~500k."""
    import random

    from lupa.lua51 import LuaRuntime

    from auctiongoblin.analytics import Signal
    from auctiongoblin.store import ItemValue

    rng = random.Random(1)
    houses = []
    for h in range(10):
        values, signals = {}, {}
        for i in range(8000):
            values[i] = ItemValue(i, rng.randint(1, 10**7), rng.randint(1, 10**7), 5, 1.5, 100, 0.1, 0.5)
            signals[i] = Signal(
                i,
                "FAIR",
                "",
                200,
                1,
                1,
                5,
                rng.randint(1, 10**7),
                0.5,
                50.0,
                1.0,
                1.0,
                3.0,
                rng.randint(1, 10**7),
                rng.randint(1, 10**7),
                0,
                None,
                None,
                0.0,
            )
        houses.append(HouseExport(100 + h, "H", 0.05, values, [], signals, 3.0, None))
    lua = LuaRuntime()

    lua.execute(render("us", 2, T0, houses))

    assert lua.eval("AuctionGoblinData.houses[109].items[7999][7]") == houses[9].signals[7999].fair


def test_concurrent_first_opens_of_an_old_database_both_succeed(tmp_path: Path):
    import sqlite3
    import threading

    from auctiongoblin.store import SCHEMA

    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(SCHEMA)
    old.close()
    errors: list[BaseException] = []
    start = threading.Barrier(4)

    def open_store():
        start.wait()
        try:
            Store(path).close()
        except BaseException as e:  # noqa: BLE001 - collected for the assertion
            errors.append(e)

    threads = [threading.Thread(target=open_store) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert Store(path).conn.execute("PRAGMA user_version").fetchone() == (len(MIGRATIONS),)
