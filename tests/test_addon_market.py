"""The addon's signal/recommendation logic and Market window, run in Lua 5.1."""

from pathlib import Path

import pytest
from lupa.lua51 import LuaRuntime

from auctiongoblin.analytics import BacktestResult, Signal
from auctiongoblin.export_lua import HouseExport, render
from auctiongoblin.store import ItemValue

ADDON = Path(__file__).resolve().parent.parent / "addon" / "AuctionGoblin"
SNIPER_TESTS = Path(__file__).with_name("test_addon_sniper.py")


def stubs() -> str:
    """Reuse the generic WoW UI stubs from the sniper tests, minus their market data."""
    text = SNIPER_TESTS.read_text()
    block = text.split('STUBS = """', 1)[1].split('"""', 1)[0]
    return block.split("-- 2,000 items", 1)[0]


def signal(item_id: int, action: str, **overrides) -> Signal:
    base = dict(
        item_id=item_id,
        action=action,
        reason="",
        history_hours=200,
        market=100000,
        min_price=100000,
        quantity=50,
        fair=100000,
        z=0.0,
        percentile=50.0,
        trend_pct_day=0.0,
        supply_ratio=1.0,
        sold_per_day=10.0,
        buy_below=80750,
        sell_at=100000,
        profit_per_unit=-5000,
        best_buy_hour=None,
        best_sell_hour=None,
        hour_effect_pct=0.0,
    )
    base.update(overrides)
    return Signal(**base)


def value(item_id: int, market: int, min_price: int) -> ItemValue:
    return ItemValue(item_id, market, min_price, 50, 10.0, 100, 0.05, 0.9)


SIGNALS = {
    1: signal(1, "SELL", market=150000, min_price=150000, sell_at=150000, z=4.0, trend_pct_day=2.5),
    2: signal(2, "HOLD", market=80000, min_price=80000, z=-1.2, best_buy_hour=3, best_sell_hour=20),
    3: signal(3, "BUY", market=50000, min_price=50000, z=-5.0, profit_per_unit=45000),
    4: signal(4, "FAIR"),
}


@pytest.fixture
def lua():
    runtime = LuaRuntime(unpack_returned_tuples=True)
    runtime.execute(stubs())
    values = {i: value(i, s.market, s.min_price) for i, s in SIGNALS.items()}
    house = HouseExport(
        111,
        "Alliance",
        0.05,
        values,
        deals=[],
        signals=SIGNALS,
        history_days=9.5,
        backtest=BacktestResult(signals=40, hits=30, median_return_pct=12.0, items=20),
    )
    runtime.execute(render("us", 2, 1_800_000_000, [house]))  # the collector's real output
    ns = runtime.table()
    load = runtime.eval("loadstring")
    for name in ("Core.lua", "Sniper.lua", "Market.lua"):
        load((ADDON / name).read_text(), name)("AuctionGoblin", ns)
    runtime.globals().ns = ns
    runtime.execute('fire("ADDON_LOADED", "AuctionGoblin")')
    return runtime


def test_collector_output_round_trips_into_signals(lua):
    s = lua.eval("ns.Signal(2)")

    assert s.action == "HOLD"
    assert s.fair == 100000
    assert s.z == pytest.approx(-1.2)
    assert s.bestBuyHour == 3 and s.bestSellHour == 20
    assert lua.eval("ns.Signal(4)").bestBuyHour is None
    assert lua.eval("AuctionGoblinData.houses[111].backtest.hitRate") == 0.75


def test_recommendations_for_things_you_hold(lua):
    sell, sell_price = lua.eval("ns.Recommend(1)")
    hold, hold_price = lua.eval("ns.Recommend(2)")

    assert sell.startswith("Sell now: 50% above normal") and sell_price == 150000
    assert hold.startswith("Hold: price 20% under normal") and hold_price == 100000


def test_recommendations_for_your_listed_auctions(lua):
    cancel, _ = lua.eval("ns.Recommend(2, 80000, 5)")  # 5 listed under normal while depressed
    undercut, price = lua.eval("ns.Recommend(1, 170000)")  # someone is cheaper, still above normal
    cheap, relist = lua.eval("ns.Recommend(4, 70000, 1)")  # far under normal on a fair market
    keep, _ = lua.eval("ns.Recommend(4, 100000)")

    assert cancel.startswith("Cancel")
    assert undercut.startswith("Undercut") and price == 150000
    assert cheap.startswith("Underpriced") and relist == 100000
    assert keep == "Keep listed"


def test_no_cancel_when_gain_does_not_cover_deposit_and_minimum(lua):
    small, _ = lua.eval("ns.Recommend(2, 99000, 1)")  # relisting gains under 1g

    lua.execute(
        "C_AuctionHouse = { CalculateCommodityDeposit = function(_, _, qty) return 200000 * qty end }"
    )
    costly, _ = lua.eval("ns.Recommend(4, 70000, 1)")  # 2.85g gain, 20g deposit

    assert small == "Keep listed"
    assert costly == "Keep listed"


def test_no_relist_advice_on_stale_prices(lua):
    lua.execute("AuctionGoblinData.generated = GetServerTime() - 5 * 3600")

    verdict, _ = lua.eval("ns.Recommend(2, 80000, 5)")

    assert verdict.startswith("Keep listed (prices 5h old)")


def test_purchase_log_gives_average_cost(lua):
    lua.execute("ns.RecordPurchase(3, 10, 400000); ns.RecordPurchase(3, 10, 600000)")

    assert lua.eval("ns.AverageCost(3)") == 50000
    assert lua.eval("ns.AverageCost(99)") is None


def test_market_window_lists_signals_strongest_first(lua):
    lua.execute("ns.ToggleMarket()")
    buy_rows = lua.eval("AuctionGoblinMarketFrame.count.text")
    lua.execute("AuctionGoblinMarketFrame.filters[4].scripts.OnClick()")  # All

    assert buy_rows == "1-1 of 1"
    assert lua.eval("AuctionGoblinMarketFrame.count.text") == "1-4 of 4"
    assert "9.5 days of history" in lua.eval("AuctionGoblinMarketFrame.summary.text")
    assert "75% profitable" in lua.eval("AuctionGoblinMarketFrame.summary.text")


def test_my_items_tab_reads_bags_and_advises(lua):
    lua.execute(
        """
        C_Container = {
          GetContainerNumSlots = function(bag) return bag == 0 and 2 or 0 end,
          GetContainerItemInfo = function(bag, slot)
            if slot == 1 then return { itemID = 1, stackCount = 5 } end
            return { itemID = 2, stackCount = 3 }
          end,
        }
        ns.ToggleMarket()
        AuctionGoblinMarketFrame.tabs.mine.scripts.OnClick()
        """
    )

    assert lua.eval("AuctionGoblinMarketFrame.count.text") == "1-2 of 2"


# itemStatus: 0 = not cached yet, 1 = item, 2 = commodity (as GetItemKeyInfo reports it).
ITEM_KEY_INFO = """
    GetItemKeyInfo = function()
      local status = itemStatus or 1
      if status == 0 then return nil end
      return { isCommodity = status == 2 }
    end,
"""


def test_owned_auction_that_was_undercut_says_relist(lua):
    lua.execute(
        """
        C_Container = { GetContainerNumSlots = function() return 0 end }
            C_AuctionHouse = {
          QueryOwnedAuctions = function() end,
"""
        + ITEM_KEY_INFO
        + """
          GetNumOwnedAuctions = function() return 1 end,
          GetOwnedAuctionInfo = function()
            return { itemKey = { itemID = 1 }, status = 0, quantity = 2, buyoutAmount = 340000 }
          end,
        }
        ns.ToggleMarket()
        AuctionGoblinMarketFrame.tabs.mine.scripts.OnClick()
        fire("OWNED_AUCTIONS_UPDATED")
        verdicts = {}
        for _, f in ipairs(frames) do
          local cells = rawget(f, "cells")
          if type(cells) == "table" and cells.verdict and f.shown then
            verdicts[#verdicts + 1] = cells.verdict.text
          end
        end
        """
    )

    verdicts = list(lua.eval("verdicts").values())
    assert len(verdicts) == 1
    assert verdicts[0].startswith("Undercut")  # listed at 17g each, market cheapest is 15g


OWNED_AUCTION = (
    """
    C_Container = { GetContainerNumSlots = function() return 0 end }
    C_AuctionHouse = {
      QueryOwnedAuctions = function() end,
"""
    + ITEM_KEY_INFO
    + """
      GetNumOwnedAuctions = function() return 1 end,
      GetOwnedAuctionInfo = function()
        return { itemKey = { itemID = 4 }, status = 0, quantity = 200, buyoutAmount = 70000 }
      end,
    }
    ns.ToggleMarket()
    AuctionGoblinMarketFrame.tabs.mine.scripts.OnClick()
"""
)


def shown_count(lua) -> str:
    return lua.eval("AuctionGoblinMarketFrame.count.text")


def test_auction_with_unknown_item_type_waits_for_item_data(lua):
    lua.execute("itemStatus = 0")
    lua.execute(OWNED_AUCTION + 'fire("OWNED_AUCTIONS_UPDATED")')
    unresolved = shown_count(lua)

    lua.execute('itemStatus = 2; fire("GET_ITEM_INFO_RECEIVED", 4)')

    assert unresolved == "nothing to show"  # not guessed as a 350c-per-unit item auction
    assert shown_count(lua) == "1-1 of 1"


def test_leaving_the_auction_house_forgets_listed_auctions(lua):
    lua.execute("itemStatus = 2")
    lua.execute(OWNED_AUCTION + 'fire("OWNED_AUCTIONS_UPDATED")')
    listed = shown_count(lua)

    lua.execute('fire("AUCTION_HOUSE_CLOSED")')

    assert listed == "1-1 of 1"
    assert shown_count(lua) == "nothing to show"
    assert "open the auction house" in lua.eval("AuctionGoblinMarketFrame.summary.text")


def test_undercut_advice_weighs_the_deposit(lua):
    cheap, _ = lua.eval("ns.Recommend(1, 170000, 10)")
    lua.execute("C_AuctionHouse = { CalculateCommodityDeposit = function(_, _, qty) return 5000 * qty end }")
    costly, kept = lua.eval("ns.Recommend(1, 170000, 10)")  # 5g deposit against 1g minimum

    assert cheap.startswith("Undercut: cancel")
    assert costly.startswith("Undercut, but cancelling costs") and kept == 170000


def test_data_age_comes_from_the_snapshot_not_the_export(lua):
    lua.execute("AuctionGoblinData.houses[111].dataTime = GetServerTime() - 48 * 3600")

    assert lua.eval("ns.DataAgeHours()") == 48
    assert lua.eval("ns.Recommend(2, 80000, 5)")[0].startswith("Keep listed (prices 48h old)")


@pytest.mark.parametrize(
    ("now", "expected"),
    [(1_783_000_000, 16), (1_797_000_000, 15)],  # July 2026 (EDT, UTC-4) and Dec 2026 (EST, UTC-5)
)
def test_local_hour_follows_daylight_saving(lua, monkeypatch, now, expected):
    import time

    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        lua.execute(f"date = os.date; time = function(t) if t then return os.time(t) end return {now} end")
        assert lua.eval("ns.LocalHour(20)") == expected
    finally:
        monkeypatch.undo()
        time.tzset()
