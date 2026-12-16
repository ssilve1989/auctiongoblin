"""SQLite storage: snapshot history, live listings (for diffing), inferred sales, item names."""

from __future__ import annotations

import math
import random
import sqlite3
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .listings import Kind, Listing
from .pricing import (
    MAX_SALE_GAP_S,
    PreviousListing,
    aggregate_snapshot,
    confidence,
    infer_sales,
    net_profit_per_unit,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS houses (
    house_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY,
    house_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    ts INTEGER NOT NULL,
    last_modified TEXT,
    digest TEXT,
    listings INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS snapshots_house ON snapshots (house_id, kind, ts);
CREATE TABLE IF NOT EXISTS live_listings (
    house_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    auction_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    quantity INTEGER NOT NULL,
    unit_price INTEGER,
    time_left TEXT NOT NULL,
    first_seen INTEGER NOT NULL,
    PRIMARY KEY (house_id, kind, auction_id)
);
CREATE TABLE IF NOT EXISTS item_snapshots (
    snapshot_id INTEGER NOT NULL,
    house_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    ts INTEGER NOT NULL,
    min_price INTEGER NOT NULL,
    market_price INTEGER NOT NULL,
    median_price INTEGER NOT NULL,
    quantity INTEGER NOT NULL,
    auctions INTEGER NOT NULL,
    PRIMARY KEY (snapshot_id, item_id)
);
CREATE INDEX IF NOT EXISTS item_snapshots_item ON item_snapshots (house_id, item_id, ts);
CREATE TABLE IF NOT EXISTS sales (
    house_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    ts INTEGER NOT NULL,
    quantity INTEGER NOT NULL,
    unit_price INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS sales_item ON sales (house_id, item_id, ts);
CREATE TABLE IF NOT EXISTS item_names (
    item_id INTEGER PRIMARY KEY,
    name TEXT
);
"""

# Applied in order to bring any database (fresh or from an older release) up to date.
# PRAGMA user_version records how many have run.
MIGRATIONS = [
    # v1: flow data that can't be reconstructed later. Per item per snapshot: units newly
    # listed and units inferred sold since the previous snapshot (NULL when there was no
    # usable previous snapshot). Snapshots also keep the local fetch time, since `ts` is
    # now the server's Last-Modified time when available.
    """
    ALTER TABLE item_snapshots ADD COLUMN listed_new INTEGER;
    ALTER TABLE item_snapshots ADD COLUMN sold INTEGER;
    ALTER TABLE snapshots ADD COLUMN fetched_at INTEGER;
    """,
    # v2: when a name lookup last ran, so items Blizzard had no name for get retried.
    """
    ALTER TABLE item_names ADD COLUMN checked_at INTEGER;
    """,
    # v3: one row per item per UTC day, from our own snapshots or a history backfill
    # (Umbral Market). `complete` marks a day observed across (nearly) all its hours.
    """
    CREATE TABLE daily_history (
        house_id INTEGER NOT NULL,
        item_id INTEGER NOT NULL,
        day INTEGER NOT NULL,
        min_price INTEGER NOT NULL,
        market_price INTEGER NOT NULL,
        median_price INTEGER NOT NULL,
        quantity REAL NOT NULL,
        source TEXT NOT NULL,
        complete INTEGER NOT NULL,
        PRIMARY KEY (house_id, item_id, day)
    );
    CREATE TABLE backfills (
        house_id INTEGER PRIMARY KEY,
        attempted_at INTEGER NOT NULL,
        next_at INTEGER NOT NULL
    );
    CREATE TABLE daily_versions (
        house_id INTEGER PRIMARY KEY,
        version INTEGER NOT NULL
    );
    """,
]

DAY_S = 86400
COMPLETE_DAY_HOURS = 20  # own snapshots in at least this many hours make a full day
NAME_RETRY_S = 7 * DAY_S  # retry items Blizzard had no name for after this long
WINDOW_DAYS = 14
HALF_LIFE_DAYS = 3


@dataclass(frozen=True)
class IngestResult:
    snapshot_id: int
    listings: int
    items: int
    sales_inferred: int


@dataclass(frozen=True)
class DailyRow:
    item_id: int
    day: int  # 00:00 UTC, epoch seconds
    min_price: int
    market_price: int
    median_price: int
    quantity: float
    complete: bool


@dataclass(frozen=True)
class ObservedDays:
    items: float
    commodities: float
    commodity_ids: frozenset[int]

    def watched(self, item_id: int) -> float:
        """Watched days for the item's kind."""
        return self.commodities if item_id in self.commodity_ids else self.items

    def for_item(self, item_id: int) -> float:
        """Watched days for the item's kind, never less than one: a few hours of data
        shouldn't extrapolate wildly."""
        return max(1.0, self.watched(item_id))

    @property
    def least(self) -> float:
        return min(self.items, self.commodities)


@dataclass(frozen=True)
class ItemValue:
    item_id: int
    market_value: int  # recency-weighted market price, copper
    min_price: int  # cheapest buyout in the latest snapshot
    quantity: int  # units listed in the latest snapshot
    sold_per_day: float
    snapshots: int
    cv: float
    confidence: float


@dataclass(frozen=True)
class Deal:
    item_id: int
    quantity: int
    max_unit_price: int
    avg_unit_price: int
    market_value: int
    profit: int  # total copper after the AH cut, deposit ignored
    confidence: float


class Store:
    def __init__(self, path: Path, shared: bool = False) -> None:
        """`shared` allows use from several threads; callers must serialise access."""
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=not shared)
        self._set_up()
        # Registered in Python so we don't depend on SQLite being built with math functions.
        self.conn.create_function("aw_decay", 1, _decay, deterministic=True)

    def _set_up(self, attempts: int = 50) -> None:
        """Switch to WAL, create tables and migrate, retrying while another connection
        is doing the same: SQLite reports the WAL switch as locked at once, without
        waiting out the busy timeout, so connections opened together (the window's
        dashboard and its collector) can collide."""
        for attempt in range(attempts):
            try:
                self.conn.execute("PRAGMA journal_mode=WAL")
                self.conn.execute("PRAGMA foreign_keys=ON")
                self.conn.executescript(SCHEMA)
                self._migrate()
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) or attempt == attempts - 1:
                    raise
                if self.conn.in_transaction:
                    self.conn.rollback()
                time.sleep(0.05 + random.random() * 0.05)

    def close(self) -> None:
        self.conn.close()

    def _migrate(self) -> None:
        if self.conn.execute("PRAGMA user_version").fetchone()[0] >= len(MIGRATIONS):
            return
        # Take the write lock first, then re-read the version: another process (the
        # dashboard and the collector starting together) may have migrated meanwhile.
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            version = self.conn.execute("PRAGMA user_version").fetchone()[0]
            for index in range(version, len(MIGRATIONS)):
                for statement in MIGRATIONS[index].split(";"):
                    if statement.strip():
                        self.conn.execute(statement)
                self.conn.execute(f"PRAGMA user_version = {index + 1}")
        except BaseException:
            self.conn.rollback()
            raise
        self.conn.commit()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self.conn:
            yield self.conn

    def save_houses(self, houses: dict[int, str]) -> None:
        with self.transaction() as conn:
            conn.executemany(
                "INSERT INTO houses (house_id, name) VALUES (?, ?) "
                "ON CONFLICT(house_id) DO UPDATE SET name = excluded.name",
                houses.items(),
            )

    def house_name(self, house_id: int) -> str | None:
        row = self.conn.execute("SELECT name FROM houses WHERE house_id = ?", (house_id,)).fetchone()
        return row[0] if row else None

    def latest_version(self, house_id: int, kind: Kind) -> tuple[str | None, str | None]:
        """(Last-Modified, body digest) of the most recent stored snapshot."""
        row = self.conn.execute(
            "SELECT last_modified, digest FROM snapshots WHERE house_id = ? AND kind = ? "
            "ORDER BY id DESC LIMIT 1",
            (house_id, kind),
        ).fetchone()
        return (row[0], row[1]) if row else (None, None)

    def has_snapshots(self) -> bool:
        return self.conn.execute("SELECT 1 FROM snapshots LIMIT 1").fetchone() is not None

    def ingest(
        self,
        house_id: int,
        kind: Kind,
        listings: list[Listing],
        ts: int,
        last_modified: str | None,
        digest: str | None = None,
        fetched_at: int | None = None,
    ) -> IngestResult:
        """Store one snapshot. `ts` is when the data is from (server time if known)."""
        current = {listing.auction_id: listing for listing in listings}
        with self.transaction() as conn:
            prev_row = conn.execute(
                "SELECT ts FROM snapshots WHERE house_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
                (house_id, kind),
            ).fetchone()
            previous = self._live_listings(house_id, kind)

            sales = []
            # Flow numbers are only meaningful against a recent previous snapshot.
            has_flow = prev_row is not None and 0 < ts - prev_row[0] <= MAX_SALE_GAP_S
            if has_flow:
                sales = infer_sales(previous, current)
            sold_by_item: dict[int, int] = {}
            for sale in sales:
                sold_by_item[sale.item_id] = sold_by_item.get(sale.item_id, 0) + sale.quantity
            listed_by_item: dict[int, int] = {}
            if has_flow:
                for listing in listings:
                    if listing.auction_id not in previous:
                        listed_by_item[listing.item_id] = (
                            listed_by_item.get(listing.item_id, 0) + listing.quantity
                        )
            conn.executemany(
                "INSERT INTO sales (house_id, item_id, ts, quantity, unit_price) VALUES (?,?,?,?,?)",
                [(house_id, s.item_id, ts, s.quantity, s.unit_price) for s in sales],
            )

            cur = conn.execute(
                "INSERT INTO snapshots (house_id, kind, ts, last_modified, digest, listings, fetched_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (house_id, kind, ts, last_modified, digest, len(listings), fetched_at or ts),
            )
            snapshot_id = cur.lastrowid
            if snapshot_id is None:
                raise RuntimeError("snapshot insert returned no row id")

            first_seen = conn.execute(
                "SELECT auction_id, first_seen FROM live_listings WHERE house_id = ? AND kind = ?",
                (house_id, kind),
            ).fetchall()
            seen_at = dict(first_seen)
            conn.execute("DELETE FROM live_listings WHERE house_id = ? AND kind = ?", (house_id, kind))
            conn.executemany(
                "INSERT INTO live_listings (house_id, kind, auction_id, item_id, quantity, "
                "unit_price, time_left, first_seen) VALUES (?,?,?,?,?,?,?,?)",
                [
                    (
                        house_id,
                        kind,
                        listing.auction_id,
                        listing.item_id,
                        listing.quantity,
                        listing.unit_price,
                        listing.time_left,
                        seen_at.get(listing.auction_id, ts),
                    )
                    for listing in listings
                ],
            )

            aggregates = aggregate_snapshot(listings)
            conn.executemany(
                "INSERT INTO item_snapshots (snapshot_id, house_id, item_id, ts, min_price, "
                "market_price, median_price, quantity, auctions, listed_new, sold) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        snapshot_id,
                        house_id,
                        a.item_id,
                        ts,
                        a.min_price,
                        a.market_price,
                        a.median_price,
                        a.quantity,
                        a.auctions,
                        listed_by_item.get(a.item_id, 0) if has_flow else None,
                        sold_by_item.get(a.item_id, 0) if has_flow else None,
                    )
                    for a in aggregates
                ],
            )
        return IngestResult(snapshot_id, len(listings), len(aggregates), len(sales))

    def _live_listings(self, house_id: int, kind: Kind) -> dict[int, PreviousListing]:
        rows = self.conn.execute(
            "SELECT auction_id, item_id, quantity, unit_price, time_left FROM live_listings "
            "WHERE house_id = ? AND kind = ?",
            (house_id, kind),
        ).fetchall()
        return {row[0]: PreviousListing(*row) for row in rows}

    def item_values(self, house_id: int, now: int) -> dict[int, ItemValue]:
        window_start = now - WINDOW_DAYS * DAY_S
        rows = self.conn.execute(
            """
            SELECT item_id,
                   COUNT(*),
                   SUM(market_price * w) / SUM(w),
                   AVG(market_price * 1.0),
                   AVG(market_price * 1.0 * market_price)
            FROM (SELECT item_id, market_price, aw_decay(? - ts) AS w
                  FROM item_snapshots WHERE house_id = ? AND ts >= ?)
            GROUP BY item_id
            """,
            (now, house_id, window_start),
        ).fetchall()

        latest: dict[int, tuple[int, int]] = {
            item_id: (min_price, quantity)
            for item_id, min_price, quantity in self.conn.execute(
                """
                SELECT item_id, min_price, quantity FROM (
                    SELECT item_id, min_price, quantity,
                           ROW_NUMBER() OVER (PARTITION BY item_id ORDER BY ts DESC) AS rn
                    FROM item_snapshots WHERE house_id = ? AND ts >= ?
                ) WHERE rn = 1
                """,
                (house_id, window_start),
            )
        }

        sold = dict(
            self.conn.execute(
                "SELECT item_id, SUM(quantity) FROM sales WHERE house_id = ? AND ts >= ? GROUP BY item_id",
                (house_id, window_start),
            ).fetchall()
        )
        # Sales are only inferred across short gaps, so divide by the time actually covered.
        observed = self.observed_days(house_id, window_start)

        values: dict[int, ItemValue] = {}
        for item_id, count, weighted, mean, mean_sq in rows:
            variance = max(0.0, mean_sq - mean * mean)
            cv = math.sqrt(variance) / mean if mean > 0 else 0.0
            sold_per_day = sold.get(item_id, 0) / observed.for_item(item_id)
            min_price, quantity = latest.get(item_id, (int(weighted), 0))
            values[item_id] = ItemValue(
                item_id=item_id,
                market_value=int(weighted),
                min_price=min_price,
                quantity=quantity,
                sold_per_day=round(sold_per_day, 2),
                snapshots=count,
                cv=round(cv, 3),
                confidence=confidence(count, cv, sold_per_day),
            )
        return values

    def deals(
        self,
        house_id: int,
        values: dict[int, ItemValue],
        cut: float,
        min_confidence: float,
        min_profit: int,
        limit: int = 100,
    ) -> list[Deal]:
        """Listings in the latest snapshot priced far enough under market value to flip."""
        grouped: dict[int, list[tuple[int, int]]] = {}
        for item_id, quantity, unit_price in self.conn.execute(
            "SELECT item_id, quantity, unit_price FROM live_listings "
            "WHERE house_id = ? AND unit_price IS NOT NULL",
            (house_id,),
        ):
            value = values.get(item_id)
            if value is None or value.confidence < min_confidence:
                continue
            per_unit = net_profit_per_unit(unit_price, value.market_value, cut)
            # Require a real margin, not just a rounding-error edge over market.
            if per_unit <= 0 or unit_price > value.market_value * 0.85:
                continue
            grouped.setdefault(item_id, []).append((unit_price, quantity))

        deals: list[Deal] = []
        for item_id, rows in grouped.items():
            value = values[item_id]
            qty = sum(q for _, q in rows)
            spent = sum(p * q for p, q in rows)
            profit = sum(net_profit_per_unit(p, value.market_value, cut) * q for p, q in rows)
            if profit < min_profit:
                continue
            deals.append(
                Deal(
                    item_id=item_id,
                    quantity=qty,
                    max_unit_price=max(p for p, _ in rows),
                    avg_unit_price=spent // qty,
                    market_value=value.market_value,
                    profit=profit,
                    confidence=value.confidence,
                )
            )
        deals.sort(key=lambda d: d.profit * d.confidence, reverse=True)
        return deals[:limit]

    def item_history(self, house_id: int, since: int) -> Iterator[tuple[int, int, int, int, int]]:
        """(item_id, ts, market, min_price, quantity) ordered by item then time, streamed
        from the cursor so a whole house's history is never held in memory."""
        return iter(
            self.conn.execute(
                "SELECT item_id, ts, market_price, min_price, quantity FROM item_snapshots "
                "WHERE house_id = ? AND ts >= ? ORDER BY item_id, ts",
                (house_id, since),
            )
        )

    def single_item_history(
        self, house_id: int, item_id: int, since: int
    ) -> list[tuple[int, int, int, int, int]]:
        return self.conn.execute(
            "SELECT item_id, ts, market_price, min_price, quantity FROM item_snapshots "
            "WHERE house_id = ? AND item_id = ? AND ts >= ? ORDER BY ts",
            (house_id, item_id, since),
        ).fetchall()

    def units_sold(self, house_id: int, since: int) -> dict[int, int]:
        """Inferred units sold per item since `since`, summed in SQL."""
        return dict(
            self.conn.execute(
                "SELECT item_id, SUM(quantity) FROM sales WHERE house_id = ? AND ts >= ? GROUP BY item_id",
                (house_id, since),
            ).fetchall()
        )

    def daily_sales(self, house_id: int, item_id: int, since: int) -> list[tuple[int, int]]:
        """(UTC day start, units) for one item."""
        return self.conn.execute(
            "SELECT ts - ts % 86400 AS day, SUM(quantity) FROM sales "
            "WHERE house_id = ? AND item_id = ? AND ts >= ? GROUP BY day ORDER BY day",
            (house_id, item_id, since),
        ).fetchall()

    def data_span(self, house_id: int) -> tuple[int, int] | None:
        """(first ts, latest ts) of stored snapshots for a house."""
        row = self.conn.execute(
            "SELECT MIN(ts), MAX(ts) FROM snapshots WHERE house_id = ?", (house_id,)
        ).fetchone()
        return (row[0], row[1]) if row and row[0] is not None else None

    def latest_snapshot_id(self, house_id: int) -> int:
        row = self.conn.execute("SELECT MAX(id) FROM snapshots WHERE house_id = ?", (house_id,)).fetchone()
        return row[0] or 0

    def names(self, item_ids: Iterable[int]) -> dict[int, str]:
        ids = list(item_ids)
        found: dict[int, str] = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            placeholders = ",".join("?" * len(chunk))
            for item_id, name in self.conn.execute(
                "SELECT item_id, name FROM item_names "
                f"WHERE name IS NOT NULL AND item_id IN ({placeholders})",
                chunk,
            ):
                found[item_id] = name
        return found

    def missing_names(self, item_ids: Iterable[int], now: int | None = None) -> list[int]:
        """IDs to look up: never looked up, or looked up with no name more than
        NAME_RETRY_S ago (Blizzard's item data fills in over time)."""
        ids = list(item_ids)
        retry_before = (int(time.time()) if now is None else now) - NAME_RETRY_S
        known: set[int] = set()
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            placeholders = ",".join("?" * len(chunk))
            known.update(
                row[0]
                for row in self.conn.execute(
                    f"SELECT item_id FROM item_names WHERE item_id IN ({placeholders}) "
                    "AND (name IS NOT NULL OR checked_at >= ?)",
                    [*chunk, retry_before],
                )
            )
        return [i for i in ids if i not in known]

    def cached_name(self, item_id: int) -> tuple[bool, str | None]:
        row = self.conn.execute("SELECT name FROM item_names WHERE item_id = ?", (item_id,)).fetchone()
        return (True, row[0]) if row else (False, None)

    def cache_name(self, item_id: int, name: str | None, now: int | None = None) -> None:
        checked_at = int(time.time()) if now is None else now
        with self.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO item_names (item_id, name, checked_at) VALUES (?, ?, ?)",
                (item_id, name, checked_at),
            )

    def save_daily(self, house_id: int, rows: Iterable[DailyRow], source: str) -> int:
        """Store daily rows; returns how many changed. A row replaces an existing one only
        if it differs and is at least as good: complete beats partial, and at equal
        completeness Umbral's full-hour averages beat our own snapshots, which only cover
        the hours this PC was collecting. Changes to complete days bump the house's
        daily version (analyses use complete days only, so today's running row doesn't)."""

        def rank(table: str) -> str:
            return f"({table}.complete * 2 + ({table}.source = 'umbral'))"

        upsert = (
            "INSERT INTO daily_history (house_id, item_id, day, min_price, market_price, "
            "median_price, quantity, source, complete) VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(house_id, item_id, day) DO UPDATE SET "
            "min_price = excluded.min_price, market_price = excluded.market_price, "
            "median_price = excluded.median_price, quantity = excluded.quantity, "
            "source = excluded.source, complete = excluded.complete "
            f"WHERE {rank('excluded')} >= {rank('daily_history')} AND "
            "(daily_history.min_price, daily_history.market_price, daily_history.median_price, "
            "daily_history.quantity, daily_history.source, daily_history.complete) IS NOT "
            "(excluded.min_price, excluded.market_price, excluded.median_price, "
            "excluded.quantity, excluded.source, excluded.complete)"
        )
        by_completeness: dict[bool, list[tuple[object, ...]]] = {True: [], False: []}
        for r in rows:
            by_completeness[r.complete].append(
                (
                    house_id,
                    r.item_id,
                    r.day,
                    r.min_price,
                    r.market_price,
                    r.median_price,
                    r.quantity,
                    source,
                    int(r.complete),
                )
            )
        with self.transaction() as conn:
            complete = conn.executemany(upsert, by_completeness[True]).rowcount
            partial = conn.executemany(upsert, by_completeness[False]).rowcount
            if complete > 0:
                conn.execute(
                    "INSERT INTO daily_versions (house_id, version) VALUES (?, 1) "
                    "ON CONFLICT(house_id) DO UPDATE SET version = version + 1",
                    (house_id,),
                )
        return complete + partial

    def rollup_own_days(self, house_id: int, since: int = 0) -> int:
        """Summarise our own snapshots from `since` into daily rows."""
        start = since - since % DAY_S
        hours = dict(
            self.conn.execute(
                "SELECT ts - ts % ?, COUNT(DISTINCT ts / 3600) FROM snapshots "
                "WHERE house_id = ? AND ts >= ? GROUP BY 1",
                (DAY_S, house_id, start),
            ).fetchall()
        )
        rows = [
            DailyRow(
                item_id,
                day,
                int(min_price),
                int(round(market)),
                int(round(median)),
                float(quantity),
                hours.get(day, 0) >= COMPLETE_DAY_HOURS,
            )
            for item_id, day, min_price, market, median, quantity in self.conn.execute(
                # Through the snapshots' (house, kind, ts) index: item_snapshots has none on ts.
                "SELECT item_id, ts - ts % ? AS day, MIN(min_price), AVG(market_price), "
                "AVG(median_price), AVG(quantity) FROM item_snapshots WHERE snapshot_id IN "
                "(SELECT id FROM snapshots WHERE house_id = ? AND ts >= ?) GROUP BY item_id, day",
                (DAY_S, house_id, start),
            )
        ]
        return self.save_daily(house_id, rows, "own")

    def daily_history(
        self, house_id: int, since: int
    ) -> Iterator[tuple[int, int, int, int, int, float, int]]:
        """(item_id, day, min, market, median, quantity, complete) ordered by item then day."""
        return iter(
            self.conn.execute(
                "SELECT item_id, day, min_price, market_price, median_price, quantity, complete "
                "FROM daily_history WHERE house_id = ? AND day >= ? ORDER BY item_id, day",
                (house_id, since),
            )
        )

    def single_item_daily(
        self, house_id: int, item_id: int, since: int
    ) -> list[tuple[int, int, int, float, int]]:
        """(day, min, market, quantity, complete) for one item."""
        return self.conn.execute(
            "SELECT day, min_price, market_price, quantity, complete FROM daily_history "
            "WHERE house_id = ? AND item_id = ? AND day >= ? ORDER BY day",
            (house_id, item_id, since),
        ).fetchall()

    def daily_version(self, house_id: int) -> int:
        """Bumped whenever a complete day of the house's daily history changes; 0 before
        there are any. For caching analyses built on it."""
        row = self.conn.execute(
            "SELECT version FROM daily_versions WHERE house_id = ?", (house_id,)
        ).fetchone()
        return row[0] if row else 0

    def latest_own_day(self, house_id: int) -> int | None:
        """The latest day summarised from our own snapshots."""
        row = self.conn.execute(
            "SELECT MAX(day) FROM daily_history WHERE house_id = ? AND source = 'own'", (house_id,)
        ).fetchone()
        return row[0] if row else None

    def daily_item_ids(self, house_ids: Iterable[int]) -> list[int]:
        """Items with daily history in any of these houses."""
        ids = list(house_ids)
        placeholders = ",".join("?" * len(ids)) or "NULL"
        return [
            row[0]
            for row in self.conn.execute(
                f"SELECT DISTINCT item_id FROM daily_history WHERE house_id IN ({placeholders})", ids
            )
        ]

    def backfill_due(self, house_id: int, now: int) -> bool:
        row = self.conn.execute("SELECT next_at FROM backfills WHERE house_id = ?", (house_id,)).fetchone()
        return row is None or now >= row[0]

    def record_backfill(self, house_id: int, attempted_at: int, next_at: int) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO backfills (house_id, attempted_at, next_at) VALUES (?, ?, ?) "
                "ON CONFLICT(house_id) DO UPDATE SET "
                "attempted_at = excluded.attempted_at, next_at = excluded.next_at",
                (house_id, attempted_at, next_at),
            )

    def covered_seconds(self, house_id: int, since: int, kind: Kind = "items") -> int:
        """Time since `since` during which sales of `kind` could be inferred: the gaps
        between consecutive snapshots of that kind close enough to compare. A PC that
        collects only in the evenings gets evenings, not the whole wall-clock span."""
        times = [
            row[0]
            for row in self.conn.execute(
                "SELECT ts FROM snapshots WHERE house_id = ? AND kind = ? AND ts >= ? ORDER BY ts",
                (house_id, kind, since),
            )
        ]
        return sum(b - a for a, b in zip(times, times[1:], strict=False) if b - a <= MAX_SALE_GAP_S)

    def observed_days(self, house_id: int, since: int) -> ObservedDays:
        """Days of watched time per auction kind, for turning sales into sales per day."""
        commodities = {
            row[0]
            for row in self.conn.execute(
                "SELECT DISTINCT s.item_id FROM item_snapshots s JOIN snapshots p ON p.id = s.snapshot_id "
                "WHERE s.house_id = ? AND s.ts >= ? AND p.kind = 'commodities'",
                (house_id, since),
            )
        }
        return ObservedDays(
            self.covered_seconds(house_id, since, "items") / DAY_S,
            self.covered_seconds(house_id, since, "commodities") / DAY_S,
            frozenset(commodities),
        )

    def order_books(self, house_id: int, max_prices: dict[int, int]) -> dict[int, list[tuple[int, int]]]:
        """Per item, (unit price, units) of live listings at or under its max price,
        cheapest first. One pass over the house's listings for all the items."""
        books: dict[int, list[tuple[int, int]]] = {item_id: [] for item_id in max_prices}
        ids = list(max_prices)
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            placeholders = ",".join("?" * len(chunk))
            for item_id, price, quantity in self.conn.execute(
                "SELECT item_id, unit_price, quantity FROM live_listings WHERE house_id = ? "
                f"AND unit_price IS NOT NULL AND item_id IN ({placeholders}) ORDER BY unit_price",
                [house_id, *chunk],
            ):
                if price <= max_prices[item_id]:
                    books[item_id].append((price, quantity))
        return books

    def stats(self) -> list[tuple[int, str, int, int, int]]:
        """(house_id, kind, snapshots, first_ts, last_ts) per tracked house/kind."""
        return self.conn.execute(
            "SELECT house_id, kind, COUNT(*), MIN(ts), MAX(ts) FROM snapshots "
            "GROUP BY house_id, kind ORDER BY house_id, kind"
        ).fetchall()


def _decay(age_s: float) -> float:
    return 0.5 ** (max(0.0, age_s) / (HALF_LIFE_DAYS * DAY_S))
