"""Parsing auction payloads into flat listings, tolerating missing or odd fields."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Kind = Literal["items", "commodities"]

# Battle.net time_left buckets, shortest first.
TIME_LEFT_ORDER = ("SHORT", "MEDIUM", "LONG", "VERY_LONG")


@dataclass(frozen=True)
class Listing:
    auction_id: int
    item_id: int
    quantity: int
    unit_price: int | None  # copper per unit; None for bid-only auctions
    time_left: str


@dataclass(frozen=True)
class ParseResult:
    listings: list[Listing]
    skipped: int
    # False when the payload had no `auctions` list: never store that as an empty market,
    # or every live listing would be booked as sold.
    has_auctions: bool = True


def parse_auctions(payload: dict[str, object], kind: Kind) -> ParseResult:
    raw = payload.get("auctions")
    if not isinstance(raw, list):
        return ParseResult([], 0, has_auctions=False)

    listings: list[Listing] = []
    skipped = 0
    for entry in raw:
        listing = _parse_one(entry, kind)
        if listing is None:
            skipped += 1
        else:
            listings.append(listing)
    return ParseResult(listings, skipped)


def _parse_one(entry: object, kind: Kind) -> Listing | None:
    if not isinstance(entry, dict):
        return None
    auction_id = entry.get("id")
    item = entry.get("item")
    quantity = entry.get("quantity", 1)
    if not isinstance(auction_id, int) or not isinstance(item, dict):
        return None
    item_id = item.get("id")
    if not isinstance(item_id, int) or not isinstance(quantity, int) or quantity <= 0:
        return None

    unit_price: int | None
    if kind == "commodities":
        price = entry.get("unit_price")
        unit_price = price if isinstance(price, int) and price > 0 else None
    else:
        buyout = entry.get("buyout")
        unit_price = buyout // quantity if isinstance(buyout, int) and buyout > 0 else None

    time_left = entry.get("time_left")
    return Listing(
        auction_id=auction_id,
        item_id=item_id,
        quantity=quantity,
        unit_price=unit_price,
        time_left=time_left if isinstance(time_left, str) else "UNKNOWN",
    )
