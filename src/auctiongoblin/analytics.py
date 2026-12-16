"""Market analysis: treat each item's price history like a stock chart.

For every item we compute where the price sits against its own recent history (a robust
z-score against the 7-day median), which way it is moving (7-day trend), whether supply
is unusually thin or flooded, how fast it actually sells, and, once there are enough
days of data, which hours of the day it is cheapest and dearest.

From that come plain signals:
  BUY   price well under its normal level, still selling, not in free fall
  SELL  price well above normal: list what you hold now
  HOLD  price depressed: don't sell into it, wait for it to recover
  AVOID falling hard or barely selling
  FAIR  nothing unusual

Everything here is deliberately simple and explainable, and `backtest` replays the BUY
rule over past data so we can see whether it would actually have made money before
trusting it.
"""

from __future__ import annotations

import math
import statistics
from bisect import bisect_left
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

HOUR = 3600
DAY = 86400

# Windows are measured in real time, not in stored snapshots, so a PC that only collects
# part of the day still gets sensible results.
FAIR_WINDOW_S = 7 * DAY  # "normal price" = median over the last 7 days
RANK_WINDOW_S = 14 * DAY
HISTORY_WINDOW_S = 21 * DAY  # loaded for analysis: 14 days of signals plus backtest lookback
MIN_HISTORY_H = 48  # no signals until this many hours have actually been collected...
DAILY_MIN_DAYS = 5  # ...unless the last week has this many complete days of daily history
SEASONAL_MIN_DAYS = 7  # hour-of-day patterns need at least a week of days with data
MIN_SEASONAL_HOURS = 6  # ...and enough hours of the day covered to compare
MIN_SCALE_FRACTION = 0.03  # treat moves under 3% of fair as noise, however stable the item

Action = Literal["BUY", "SELL", "HOLD", "AVOID", "FAIR", "NEW"]
ACTION_CODES: dict[Action, int] = {"NEW": 0, "BUY": 1, "SELL": 2, "HOLD": 3, "AVOID": 4, "FAIR": 5}


@dataclass(frozen=True)
class Rules:
    cut: float = 0.05
    margin: float = 0.15  # buy at least this far under resale value
    min_profit: int = 10000  # copper per purchase
    min_sold_per_day: float = 1.0  # below this an item is too illiquid to trade
    buy_z: float = -1.5
    sell_z: float = 1.0
    hold_z: float = -1.0
    falling_pct_day: float = -3.0
    crash_pct_day: float = -8.0
    # SELL/HOLD also need a real percentage gap from normal: on a very stable item a
    # "2 deviation" move can be smaller than the AH cut and not worth acting on.
    min_gap: float = 0.10


@dataclass
class Series:
    """Hourly buckets (last observation per hour) for one item."""

    hours: list[int] = field(default_factory=list)  # bucket start, epoch seconds
    market: list[int] = field(default_factory=list)
    min_price: list[int] = field(default_factory=list)
    quantity: list[int] = field(default_factory=list)


@dataclass(frozen=True)
class Signal:
    item_id: int
    action: Action
    reason: str
    history_hours: int
    market: int  # current market price (cheap-end average of the latest snapshot)
    min_price: int  # current cheapest listing
    quantity: int
    fair: int  # 7-day median market price
    z: float  # robust z-score of market vs fair
    percentile: float  # where the current price ranks in 14 days, 0-100
    trend_pct_day: float  # 7-day log-linear trend
    supply_ratio: float  # units listed now vs 7-day median
    sold_per_day: float
    buy_below: int  # highest unit price worth paying
    sell_at: int  # suggested listing price
    profit_per_unit: int  # resale after cut minus current min price
    best_buy_hour: int | None  # UTC hour, when seasonality is known
    best_sell_hour: int | None
    hour_effect_pct: float  # peak-to-trough size of the hour-of-day pattern
    basis: Literal["hourly", "daily"] = "hourly"  # what normal price, trend and rank rest on

    @property
    def code(self) -> int:
        return ACTION_CODES[self.action]


def iter_series(rows: Iterable[tuple[int, int, int, int, int]]) -> Iterator[tuple[int, Series]]:
    """Group rows of (item_id, ts, market, min_price, quantity), ordered by item then ts,
    into hourly series one item at a time, so a whole house never sits in memory."""
    current_id: int | None = None
    s = Series()
    for item_id, ts, market, min_price, quantity in rows:
        if item_id != current_id:
            if current_id is not None:
                yield current_id, s
            current_id, s = item_id, Series()
        hour = ts - ts % HOUR
        if s.hours and s.hours[-1] == hour:
            s.market[-1], s.min_price[-1], s.quantity[-1] = market, min_price, quantity
        else:
            s.hours.append(hour)
            s.market.append(market)
            s.min_price.append(min_price)
            s.quantity.append(quantity)
    if current_id is not None:
        yield current_id, s


def since(hours: list[int], cutoff: int) -> int:
    """Index of the first bucket at or after `cutoff`."""
    return bisect_left(hours, cutoff)


def robust_scale(values: list[int], center: float) -> float:
    mad = statistics.median(abs(v - center) for v in values)
    return max(1.4826 * mad, center * MIN_SCALE_FRACTION, 1.0)


def trend_pct_per_day(hours: list[int], values: list[int]) -> float:
    """Least-squares slope of log(price) against time, as % change per day."""
    points = [(h / DAY, math.log(v)) for h, v in zip(hours, values, strict=True) if v > 0]
    if len(points) < 3:
        return 0.0
    mean_x = sum(x for x, _ in points) / len(points)
    mean_y = sum(y for _, y in points) / len(points)
    var_x = sum((x - mean_x) ** 2 for x, _ in points)
    if var_x == 0:
        return 0.0
    slope = sum((x - mean_x) * (y - mean_y) for x, y in points) / var_x
    return (math.exp(slope) - 1) * 100


def hour_profile(hours: list[int], values: list[int]) -> dict[int, float] | None:
    """Median price ratio to that day's median, per UTC hour.

    Each price is compared with its own day's median so a trend over the week doesn't
    pose as a time-of-day effect. Only hours that were actually collected appear: a PC
    that runs evenings only gets an evenings-only profile. None until a week of data.
    """
    by_day: dict[int, list[int]] = {}
    for h, v in zip(hours, values, strict=True):
        by_day.setdefault(h // DAY, []).append(v)
    day_medians = {d: statistics.median(vs) for d, vs in by_day.items() if len(vs) >= 4}
    if len(day_medians) < SEASONAL_MIN_DAYS:
        return None
    ratios: dict[int, list[float]] = {}
    for h, v in zip(hours, values, strict=True):
        day_median = day_medians.get(h // DAY)
        if day_median:
            ratios.setdefault(datetime.fromtimestamp(h, UTC).hour, []).append(v / day_median)
    profile = {hour: statistics.median(rs) for hour, rs in ratios.items() if len(rs) >= 3}
    return profile if len(profile) >= MIN_SEASONAL_HOURS else None


@dataclass
class DailyPrices:
    """Complete days of market price for one item (backfilled or rolled up from our
    snapshots), oldest first. Stands in for hourly history while ours is too short."""

    days: list[int] = field(default_factory=list)  # UTC day start
    market: list[int] = field(default_factory=list)


def buy_limit(fair: int, rules: Rules) -> int:
    """Highest unit price worth paying for an item whose normal price is `fair`."""
    return int(int(fair * (1 - rules.cut)) * (1 - rules.margin))


def analyse(
    item_id: int,
    s: Series,
    sold_per_day: float,
    rules: Rules,
    with_hour_profile: bool = True,
    daily: DailyPrices | None = None,
    sales_known: bool = True,
) -> Signal:
    """`daily`, when given, stands in for hourly history shorter than MIN_HISTORY_H.
    `sales_known` False means too little watched time to tell an illiquid item from one
    we haven't seen sell yet: `sold_per_day` is then only a lower bound."""
    now = s.hours[-1]
    rank_start = since(s.hours, now - RANK_WINDOW_S)
    fair_start = since(s.hours, now - FAIR_WINDOW_S)
    history = len(s.hours) - rank_start  # hours actually collected in the last 14 days
    market, min_price, quantity = s.market[-1], s.min_price[-1], s.quantity[-1]

    # Normal price, spread, trend and rank come from our own hours once there are enough
    # of them, before that from the item's daily history when the last week is covered.
    times, recent, ranked = s.hours[fair_start:], s.market[fair_start:], s.market[rank_start:]
    basis: Literal["hourly", "daily"] = "hourly"
    if history < MIN_HISTORY_H and daily is not None:
        d_fair = since(daily.days, now - FAIR_WINDOW_S)
        if len(daily.days) - d_fair >= DAILY_MIN_DAYS:
            basis = "daily"
            times, recent = daily.days[d_fair:], daily.market[d_fair:]
            ranked = daily.market[since(daily.days, now - RANK_WINDOW_S) :]
    fair = int(statistics.median(recent))
    scale = robust_scale(recent, fair)
    z = (market - fair) / scale
    gap = market / fair - 1 if fair else 0.0
    percentile = 100 * sum(1 for v in ranked if v < market) / len(ranked)
    trend = trend_pct_per_day(times, recent)
    supply_median = statistics.median(s.quantity[fair_start:]) or 1
    supply_ratio = quantity / supply_median

    resale = int(fair * (1 - rules.cut))
    buy_below = buy_limit(fair, rules)
    # List at the current cheapest price when that's at or above normal; otherwise at
    # the normal price (and the signal will say to hold).
    sell_at = max(min_price, fair)
    profit_per_unit = resale - min_price

    profile = hour_profile(s.hours[rank_start:], s.market[rank_start:]) if with_hour_profile else None
    best_buy = best_sell = None
    effect = 0.0
    if profile:
        best_buy = min(profile, key=profile.__getitem__)
        best_sell = max(profile, key=profile.__getitem__)
        effect = (profile[best_sell] - profile[best_buy]) * 100

    action, reason = _decide(
        history if basis == "hourly" else None,
        z,
        gap,
        trend,
        sold_per_day,
        min_price,
        buy_below,
        profit_per_unit,
        quantity,
        supply_ratio,
        rules,
        sales_known,
    )
    return Signal(
        item_id=item_id,
        action=action,
        reason=reason,
        history_hours=history,
        market=market,
        min_price=min_price,
        quantity=quantity,
        fair=fair,
        z=round(z, 2),
        percentile=round(percentile, 1),
        trend_pct_day=round(trend, 2),
        supply_ratio=round(supply_ratio, 2),
        sold_per_day=round(sold_per_day, 2),
        buy_below=buy_below,
        sell_at=sell_at,
        profit_per_unit=profit_per_unit,
        best_buy_hour=best_buy if effect >= 3 else None,
        best_sell_hour=best_sell if effect >= 3 else None,
        hour_effect_pct=round(effect, 1),
        basis=basis,
    )


def _decide(
    history: int | None,  # None: daily history stands in for ours
    z: float,
    gap: float,
    trend: float,
    sold_per_day: float,
    min_price: int,
    buy_below: int,
    profit_per_unit: int,
    quantity: int,
    supply_ratio: float,
    rules: Rules,
    sales_known: bool = True,
) -> tuple[Action, str]:
    if history is not None and history < MIN_HISTORY_H:
        return "NEW", f"collecting history ({history}h of {MIN_HISTORY_H}h)"
    if sold_per_day < rules.min_sold_per_day:
        if not sales_known:
            return "NEW", "waiting for a day of sales to judge how fast it sells"
        return "AVOID", f"barely sells ({sold_per_day:.1f}/day)"
    if trend <= rules.crash_pct_day:
        return "AVOID", f"falling {abs(trend):.1f}%/day"

    # A buy needs to clear the per-purchase minimum on a realistic quantity: what is
    # listed, capped at about two days of sales.
    sellable = max(1, min(quantity, round(sold_per_day * 2)))
    if (
        min_price <= buy_below
        and z <= rules.buy_z
        and trend > rules.falling_pct_day
        and profit_per_unit * sellable >= rules.min_profit
    ):
        supply = f", supply {supply_ratio:.1f}x normal" if supply_ratio >= 1.5 else ""
        return "BUY", f"{-z:.1f} deviations under normal{supply}"
    if z >= rules.sell_z and gap >= rules.min_gap:
        thin = f", supply {supply_ratio:.1f}x normal" if supply_ratio <= 0.6 else ""
        return "SELL", f"{gap:.0%} above normal{thin}"
    if z <= rules.hold_z and gap <= -rules.min_gap:
        if trend <= rules.falling_pct_day:
            # Depressed *and* still sliding: holding just loses more. Don't buy; sell if you must.
            return "AVOID", f"{-gap:.0%} under normal and falling {abs(trend):.1f}%/day"
        return "HOLD", f"{-gap:.0%} under normal, expect recovery"
    return "FAIR", "near normal price"


@dataclass(frozen=True)
class BacktestResult:
    signals: int  # times the BUY rule fired (at most once per item per day)
    hits: int  # typical price over the horizon beat the buy price, after the cut
    median_return_pct: float  # median of (typical resale over horizon - buy) / buy
    items: int  # items with enough history to test

    @property
    def hit_rate(self) -> float:
        return self.hits / self.signals if self.signals else 0.0


@dataclass
class Backtest:
    """Replays the BUY rule item by item, using only data available at each point.

    Simplifications: liquidity is judged over the whole window, and a "buy" assumes you
    got the cheapest listing. Treat the result as a sanity check, not a promise.
    """

    rules: Rules
    horizon_h: int = 72
    step_h: int = 6
    signals: int = 0
    hits: int = 0
    items: int = 0
    returns: list[float] = field(default_factory=list)

    def add(self, s: Series, sold_per_day: float) -> None:
        """Replay the live rule (`analyse`) on past points, seeing only data up to each."""
        horizon_s = self.horizon_h * HOUR
        if len(s.hours) <= MIN_HISTORY_H or s.hours[-1] - s.hours[MIN_HISTORY_H] < horizon_s:
            return
        self.items += 1
        next_check = 0
        last_signal = -DAY
        for i in range(MIN_HISTORY_H, len(s.hours)):
            t = s.hours[i]
            if t + horizon_s > s.hours[-1]:
                break  # outcome not known yet
            if t < next_check or t - last_signal < DAY:
                continue
            next_check = t + self.step_h * HOUR
            # Cheap exact pre-check: a BUY always needs the cheapest listing under the
            # buy limit, so skip the full analysis (trend fit etc.) when it isn't.
            fair_start = since(s.hours, t - FAIR_WINDOW_S)
            fair = int(statistics.median(s.market[fair_start : i + 1]))
            if s.min_price[i] > buy_limit(fair, self.rules):
                continue
            start = since(s.hours, t - RANK_WINDOW_S)
            past = Series(
                s.hours[start : i + 1],
                s.market[start : i + 1],
                s.min_price[start : i + 1],
                s.quantity[start : i + 1],
            )
            signal = analyse(0, past, sold_per_day, self.rules, with_hour_profile=False)
            if signal.action != "BUY":
                continue
            future = s.market[i + 1 : since(s.hours, t + horizon_s + 1)]
            price = s.min_price[i]
            if len(future) < 3 or price <= 0:
                continue  # price 0: a stack sold for under 1c each, no meaningful return
            self.signals += 1
            last_signal = t
            # The median, not the best, future price: you won't reliably sell at the peak.
            resale = statistics.median(future) * (1 - self.rules.cut)
            if resale > price:
                self.hits += 1
            self.returns.append((resale - price) / price * 100)

    def result(self) -> BacktestResult:
        return BacktestResult(
            signals=self.signals,
            hits=self.hits,
            median_return_pct=round(statistics.median(self.returns), 1) if self.returns else 0.0,
            items=self.items,
        )
