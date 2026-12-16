"""Price math: per-snapshot aggregates, sale inference, and the confidence score."""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass

from .listings import Listing

# Market price of one snapshot = quantity-weighted mean of the cheapest 15% of units.
# Using the cheap end tracks what you'd actually pay/compete with; using 15% rather than
# the single lowest listing stops one troll or fat-finger listing moving the value.
MARKET_FRACTION = 0.15

# A listing that vanishes while it still had LONG/VERY_LONG time left almost certainly
# didn't expire, so it was bought (or cancelled; the API can't tell). SHORT/MEDIUM
# vanishings are treated as expiries since snapshots are about an hour apart.
SOLD_TIME_LEFT = frozenset({"LONG", "VERY_LONG"})

# Don't infer sales across gaps where listings could have run their full duration.
MAX_SALE_GAP_S = 3 * 3600


@dataclass(frozen=True)
class SnapshotAggregate:
    item_id: int
    min_price: int
    market_price: int
    median_price: int
    quantity: int
    auctions: int


def aggregate_snapshot(listings: Iterable[Listing]) -> list[SnapshotAggregate]:
    by_item: dict[int, list[tuple[int, int]]] = {}
    for listing in listings:
        if listing.unit_price is None:
            continue
        by_item.setdefault(listing.item_id, []).append((listing.unit_price, listing.quantity))
    return [_aggregate_item(item_id, rows) for item_id, rows in by_item.items()]


def _aggregate_item(item_id: int, rows: list[tuple[int, int]]) -> SnapshotAggregate:
    rows.sort()
    total_qty = sum(qty for _, qty in rows)
    target = max(1, math.ceil(total_qty * MARKET_FRACTION))

    taken = 0
    spent = 0
    for price, qty in rows:
        take = min(qty, target - taken)
        spent += price * take
        taken += take
        if taken >= target:
            break

    half = total_qty / 2
    running = 0
    median = rows[-1][0]
    for price, qty in rows:
        running += qty
        if running >= half:
            median = price
            break

    return SnapshotAggregate(
        item_id=item_id,
        min_price=rows[0][0],
        market_price=spent // taken,
        median_price=median,
        quantity=total_qty,
        auctions=len(rows),
    )


@dataclass(frozen=True)
class PreviousListing:
    auction_id: int
    item_id: int
    quantity: int
    unit_price: int | None
    time_left: str


@dataclass(frozen=True)
class InferredSale:
    item_id: int
    quantity: int
    unit_price: int


def infer_sales(previous: dict[int, PreviousListing], current: dict[int, Listing]) -> list[InferredSale]:
    sales: list[InferredSale] = []
    for auction_id, before in previous.items():
        if before.unit_price is None:
            continue
        after = current.get(auction_id)
        if after is None:
            if before.time_left in SOLD_TIME_LEFT:
                sales.append(InferredSale(before.item_id, before.quantity, before.unit_price))
        elif after.quantity < before.quantity:
            # Partial purchase of a commodity stack.
            sales.append(InferredSale(before.item_id, before.quantity - after.quantity, before.unit_price))
    return sales


def confidence(snapshots: int, cv: float, sold_per_day: float) -> float:
    """0..1. Enough history x stable price x actually sells.

    - history saturates at 24 snapshots (about a day of hourly data)
    - a coefficient of variation of 0.5 halves the score
    - an item that never sells keeps at most 25% (it might, but we have no evidence)
    """
    history = min(1.0, snapshots / 24)
    stability = 1 / (1 + 2 * max(0.0, cv))
    liquidity = sold_per_day / (sold_per_day + 1)
    return round(history * stability * (0.25 + 0.75 * liquidity), 2)


def net_profit_per_unit(buy_price: int, market_value: int, cut: float) -> int:
    """Copper made per unit by buying at buy_price and reselling at market_value.

    Ignores the listing deposit: Forever's deposit rules are still unconfirmed.
    """
    return int(market_value * (1 - cut)) - buy_price
