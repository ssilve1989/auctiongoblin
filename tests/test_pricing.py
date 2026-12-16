from auctiongoblin.listings import Listing, parse_auctions
from auctiongoblin.pricing import (
    PreviousListing,
    aggregate_snapshot,
    confidence,
    infer_sales,
    net_profit_per_unit,
)


def listing(auction_id, item_id, qty, price, time_left="VERY_LONG"):
    return Listing(auction_id, item_id, qty, price, time_left)


def prev(auction_id, item_id, qty, price, time_left="VERY_LONG"):
    return PreviousListing(auction_id, item_id, qty, price, time_left)


def test_parse_item_auctions_computes_unit_price_and_keeps_bid_only():
    payload = {
        "auctions": [
            {"id": 1, "item": {"id": 10}, "buyout": 900, "quantity": 3, "time_left": "LONG"},
            {"id": 2, "item": {"id": 11}, "bid": 50, "quantity": 1, "time_left": "SHORT"},
            {"id": "bad", "item": {"id": 12}},
            "garbage",
        ]
    }

    result = parse_auctions(payload, "items")

    assert result.listings == [
        Listing(1, 10, 3, 300, "LONG"),
        Listing(2, 11, 1, None, "SHORT"),
    ]
    assert result.skipped == 2


def test_parse_commodities_uses_unit_price():
    payload = {"auctions": [{"id": 5, "item": {"id": 2589}, "quantity": 20, "unit_price": 45}]}

    result = parse_auctions(payload, "commodities")

    assert result.listings == [Listing(5, 2589, 20, 45, "UNKNOWN")]


def test_parse_house_without_auctions_field_is_empty():
    assert parse_auctions({"id": 112, "name": "x"}, "items").listings == []


def test_market_price_ignores_a_single_troll_listing():
    # 1 unit at 1 copper among 99 units at ~100: market uses the cheapest 15 units.
    rows = [listing(1, 7, 1, 1)] + [listing(i, 7, 1, 100) for i in range(2, 101)]

    [agg] = aggregate_snapshot(rows)

    assert agg.min_price == 1
    assert agg.market_price == (1 + 14 * 100) // 15
    assert agg.median_price == 100
    assert agg.quantity == 100


def test_aggregate_skips_bid_only_listings():
    assert aggregate_snapshot([listing(1, 7, 1, None)]) == []


def test_vanished_long_listing_counts_as_sale_but_short_does_not():
    previous = {
        1: prev(1, 7, 2, 100, "VERY_LONG"),
        2: prev(2, 8, 1, 100, "SHORT"),
    }

    sales = infer_sales(previous, current={})

    assert [(s.item_id, s.quantity) for s in sales] == [(7, 2)]


def test_partial_commodity_purchase_counts_the_difference():
    previous = {1: prev(1, 7, 20, 45)}
    current = {1: listing(1, 7, 12, 45)}

    [sale] = infer_sales(previous, current)

    assert (sale.quantity, sale.unit_price) == (8, 45)


def test_confidence_rewards_history_stability_and_sales():
    assert confidence(snapshots=24, cv=0.0, sold_per_day=1000) > 0.99
    assert confidence(snapshots=2, cv=0.0, sold_per_day=1000) < 0.1
    assert confidence(snapshots=24, cv=0.0, sold_per_day=0) == 0.25
    assert confidence(snapshots=24, cv=0.5, sold_per_day=1000) < 0.51


def test_net_profit_subtracts_cut():
    assert net_profit_per_unit(buy_price=50, market_value=100, cut=0.05) == 45
    assert net_profit_per_unit(buy_price=50, market_value=100, cut=0.15) == 35
