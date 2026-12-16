import math
from pathlib import Path

from auctiongoblin.analytics import (
    DAY,
    HOUR,
    Backtest,
    DailyPrices,
    Rules,
    Series,
    analyse,
    hour_profile,
    iter_series,
    trend_pct_per_day,
)
from auctiongoblin.listings import Listing
from auctiongoblin.market import analyse_house, item_chart
from auctiongoblin.store import DailyRow, Store

T0 = 1_800_000_000 - 1_800_000_000 % DAY  # midnight UTC
RULES = Rules(cut=0.05, margin=0.15, min_profit=10000)


def series(prices: list[int], quantity: int = 50, mins: list[int] | None = None) -> Series:
    return Series(
        hours=[T0 + i * HOUR for i in range(len(prices))],
        market=list(prices),
        min_price=list(mins if mins is not None else prices),
        quantity=[quantity] * len(prices),
    )


def wobble(n: int, base: int = 100000, amplitude: float = 0.02) -> list[int]:
    """A stable market with a little noise."""
    return [int(base * (1 + amplitude * math.sin(i * 1.7))) for i in range(n)]


def test_iter_series_keeps_last_observation_per_hour_and_splits_items():
    rows = [
        (7, T0, 100, 90, 5),
        (7, T0 + 1200, 110, 95, 6),  # same hour: replaces
        (7, T0 + HOUR, 120, 100, 7),
        (8, T0, 50, 40, 1),
    ]

    result = dict(iter_series(rows))

    assert result[7].market == [110, 120]
    assert result[7].hours == [T0, T0 + HOUR]
    assert result[8].quantity == [1]


def test_new_items_wait_for_history():
    signal = analyse(7, series(wobble(20)), sold_per_day=50, rules=RULES)

    assert signal.action == "NEW"


def test_sharp_dip_in_liquid_stable_item_is_a_buy():
    prices = wobble(200)
    prices[-1] = 60000  # 40% under normal

    signal = analyse(7, series(prices), sold_per_day=20, rules=RULES)

    assert signal.action == "BUY", signal.reason
    assert signal.fair > 95000
    assert signal.buy_below == int(int(signal.fair * 0.95) * 0.85)
    assert signal.profit_per_unit > 30000


def test_dip_too_small_to_make_the_minimum_is_not_a_buy():
    prices = wobble(200, base=1000)  # a 10s item: even 40% off can't make 1g per purchase
    prices[-1] = 600

    signal = analyse(7, series(prices, quantity=3), sold_per_day=1, rules=RULES)

    assert signal.action != "BUY"


def test_spike_is_a_sell_with_sell_price_at_market():
    prices = wobble(200)
    prices[-1] = 150000

    signal = analyse(7, series(prices), sold_per_day=20, rules=RULES)

    assert signal.action == "SELL", signal.reason
    assert signal.sell_at == 150000


def test_mild_depression_says_hold():
    prices = wobble(200, amplitude=0.01)
    prices[-1] = 86000  # 14% under normal: worth holding, not a deep enough discount to buy

    signal = analyse(7, series(prices), sold_per_day=20, rules=RULES)

    assert signal.action == "HOLD", signal.reason
    assert signal.sell_at == signal.fair  # don't list below normal


def test_small_moves_on_stable_items_are_fair():
    """On a very stable item 7% is many deviations but less than the cut plus noise."""
    up, down = wobble(200, amplitude=0.005), wobble(200, amplitude=0.005)
    up[-1], down[-1] = 107000, 93000

    assert analyse(7, series(up), sold_per_day=20, rules=RULES).action == "FAIR"
    assert analyse(7, series(down), sold_per_day=20, rules=RULES).action == "FAIR"


def test_depressed_and_still_falling_is_avoid_not_hold():
    prices = [int(100000 * (0.95 ** (h / 24))) for h in range(200)]  # -5%/day
    prices[-1] = int(prices[-2] * 0.8)

    signal = analyse(7, series(prices), sold_per_day=20, rules=RULES)

    assert signal.action == "AVOID", signal.reason
    assert "falling" in signal.reason


def test_signals_use_real_time_when_collection_has_gaps():
    """A PC that only collects 6 hours a day still reaches 48 collected hours and a week of history."""
    hours = [d * 86400 + h * 3600 for d in range(12) for h in range(18, 24)]
    prices = [100000] * len(hours)
    prices[-1] = 150000
    s = Series(hours, prices, prices, [50] * len(hours))

    signal = analyse(7, s, sold_per_day=20, rules=RULES)

    assert signal.history_hours == 72
    assert signal.action == "SELL"


def test_illiquid_and_crashing_items_are_avoided():
    illiquid = analyse(7, series(wobble(200)), sold_per_day=0.2, rules=RULES)
    crashing = analyse(7, series([int(100000 * 0.9 ** (i / 24)) for i in range(200)]), 20, RULES)

    assert illiquid.action == "AVOID"
    assert crashing.action == "AVOID"
    assert crashing.trend_pct_day < -8


def test_trend_measures_percent_per_day():
    hours = [T0 + i * HOUR for i in range(168)]
    values = [int(100000 * 1.02 ** (i / 24)) for i in range(168)]

    assert abs(trend_pct_per_day(hours, values) - 2.0) < 0.05


def test_hour_profile_finds_evening_peak_after_a_week():
    hours = [T0 + i * HOUR for i in range(10 * 24)]
    values = [120000 if (h // HOUR) % 24 == 20 else 100000 for h in hours]

    profile = hour_profile(hours, values)
    too_short = hour_profile(hours[: 3 * 24], values[: 3 * 24])

    assert profile is not None
    assert max(profile, key=profile.__getitem__) == 20
    assert too_short is None


def test_backtest_scores_a_mean_reverting_market():
    # Normal 10g with a 40% dip every 4 days that recovers within hours.
    prices = wobble(24 * 20)
    for day in range(3, 20, 4):
        prices[day * 24] = 60000

    bt = Backtest(RULES, step_h=1)
    bt.add(series(prices), sold_per_day=20)
    result = bt.result()

    assert result.signals >= 3
    assert result.hit_rate == 1.0
    assert result.median_return_pct > 40


def test_backtest_works_when_only_evenings_are_collected():
    # 6 collected hours a day for 21 days: 126 snapshots, dips every 4 days at 20:00.
    hours = [d * 86400 + h * 3600 for d in range(21) for h in range(18, 24)]
    prices = wobble(len(hours))
    for i, hour in enumerate(hours):
        if hour // 86400 % 4 == 3 and hour % 86400 == 20 * 3600:
            prices[i] = 60000
    s = Series(hours, prices, prices, [50] * len(hours))

    bt = Backtest(RULES, step_h=1)
    bt.add(s, sold_per_day=20)
    result = bt.result()

    # Days 3 and 7 fall before 48 collected hours; day 19 has no 3-day outcome yet.
    assert result.signals == 2
    assert result.hit_rate == 1.0


def test_backtest_punishes_a_falling_knife():
    # Each dip is a new lower level: buying the dip loses money.
    prices = []
    level = 100000
    for day in range(20):
        if day % 4 == 3:
            level = int(level * 0.6)
        prices.extend(wobble(24, base=level))

    bt = Backtest(RULES, step_h=1)
    bt.add(series(prices), sold_per_day=20)

    assert bt.result().hit_rate < 0.5


def test_analyse_house_end_to_end(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite")
    for h in range(80):
        listings = [Listing(10_000 + h, 7, 1, 100000 + (h % 5) * 1000, "VERY_LONG")]
        listings += [Listing(i, 7, 1, 100000, "VERY_LONG") for i in range(1, 11)]
        if h == 79:
            listings = [Listing(99_999, 7, 5, 55000, "VERY_LONG")] + listings
        store.ingest(111, "items", listings, T0 + h * HOUR, f"lm{h}")

    analysis = analyse_house(store, 111, RULES)
    chart = item_chart(store, 111, 7)

    assert analysis is not None
    signal = analysis.signals[7]
    assert signal.history_hours == 80
    assert signal.sold_per_day > 20  # one listing sells every hour
    assert signal.min_price == 55000
    assert chart is not None
    assert len(chart.series.hours) == 80


def test_backtest_ignores_zero_copper_listings():
    prices = wobble(24 * 10)
    mins = list(prices)
    prices[24 * 5] = 60000  # a dip that fires BUY...
    mins[24 * 5] = 0  # ...where the cheapest stack was listed for less than 1c each

    bt = Backtest(RULES, step_h=1)
    bt.add(series(prices, mins=mins), sold_per_day=20)

    assert bt.result().signals == 0


def test_analysis_is_labelled_with_the_snapshot_read_before_the_data(tmp_path: Path):
    """A snapshot landing mid-analysis must not make the cache treat the result as current."""
    store = Store(tmp_path / "db.sqlite")
    for h in range(3):
        store.ingest(111, "items", [Listing(h, 7, 1, 100000, "VERY_LONG")], T0 + h * HOUR, f"lm{h}")
    before = store.latest_snapshot_id(111)
    store.ingest(111, "items", [Listing(9, 7, 1, 100000, "VERY_LONG")], T0 + 3 * HOUR, "lm3")

    analysis = analyse_house(store, 111, RULES, snapshot_id=before)

    assert analysis is not None
    assert analysis.snapshot_id == before


def week_of_days(end: int, price: int = 100000, n: int = 7) -> DailyPrices:
    """`n` complete days of a steady daily price, ending the day before `end`."""
    start = end - end % DAY - n * DAY
    return DailyPrices(
        [start + d * DAY for d in range(n)], [int(price * (1 + 0.02 * math.sin(d))) for d in range(n)]
    )


def test_daily_history_stands_in_for_short_hourly_history():
    s = series([100000, 100000, 60000])  # three hours of ours, the latest 40% under normal
    daily = week_of_days(s.hours[-1])

    signal = analyse(7, s, sold_per_day=20, rules=RULES, daily=daily)

    assert signal.basis == "daily"
    assert 98000 <= signal.fair <= 102000
    assert signal.action == "BUY"


def test_too_little_daily_history_still_waits():
    s = series([100000, 100000, 60000])

    signal = analyse(7, s, sold_per_day=20, rules=RULES, daily=week_of_days(s.hours[-1], n=4))

    assert signal.basis == "hourly"
    assert signal.action == "NEW"


def test_long_own_history_ignores_daily_history():
    s = series(wobble(72))

    signal = analyse(7, s, sold_per_day=20, rules=RULES, daily=week_of_days(s.hours[-1], price=300000))

    assert signal.basis == "hourly"
    assert signal.action == "FAIR"


def test_unknown_sales_are_new_not_avoid():
    s = series([100000, 100000, 100000])
    daily = week_of_days(s.hours[-1])

    waiting = analyse(7, s, sold_per_day=0.0, rules=RULES, daily=daily, sales_known=False)
    seen_selling = analyse(7, s, sold_per_day=5, rules=RULES, daily=daily, sales_known=False)
    illiquid = analyse(7, s, sold_per_day=0.0, rules=RULES, daily=daily, sales_known=True)

    assert waiting.action == "NEW"
    assert "sales" in waiting.reason
    assert seen_selling.action == "FAIR"
    assert illiquid.action == "AVOID"


def test_analyse_house_uses_backfilled_days_and_recomputes_after_a_backfill(tmp_path: Path):
    from auctiongoblin.config import Config
    from auctiongoblin.market import AnalysisCache

    config = Config(client_id="a", client_secret="b", house_ids=(111,), data_dir=tmp_path)
    store = Store(config.db_path)
    now = T0 + 10 * DAY
    for h in range(30):  # 30 hours of ours: one listing sells each hour
        listings = [Listing(10_000 + h, 7, 1, 100000, "VERY_LONG")]
        listings += [Listing(i, 7, 1, 100000, "VERY_LONG") for i in range(1, 11)]
        store.ingest(111, "items", listings, now + h * HOUR, f"lm{h}")
    cache = AnalysisCache(config)

    assert cache.get(store, 111).signals[7].action == "NEW"

    store.save_daily(
        111, [DailyRow(7, T0 + d * DAY, 100000, 150000, 150000, 10, True) for d in range(10)], "umbral"
    )
    signal = cache.get(store, 111).signals[7]

    assert signal.basis == "daily"
    assert signal.fair == 150000
    assert signal.action == "BUY"  # a third under its normal price, and selling
