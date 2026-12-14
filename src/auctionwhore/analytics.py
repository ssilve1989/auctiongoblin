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
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

HOUR = 3600
DAY = 86400

FAIR_WINDOW_H = 7 * 24  # "normal price" = median over this many hourly buckets
RANK_WINDOW_H = 14 * 24
MIN_HISTORY_H = 48  # no signals with less than this much hourly history
SEASONAL_MIN_DAYS = 7  # hour-of-day patterns need at least a week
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
    """Median price ratio to that day's median, per UTC hour. None until a week of data."""
    by_day: dict[int, list[int]] = {}
    for h, v in zip(hours, values, strict=True):
        by_day.setdefault(h // DAY, []).append(v)
    full_days = {d: statistics.median(vs) for d, vs in by_day.items() if len(vs) >= 12}
    if len(full_days) < SEASONAL_MIN_DAYS:
        return None
    ratios: dict[int, list[float]] = {}
    for h, v in zip(hours, values, strict=True):
        day_median = full_days.get(h // DAY)
        if day_median:
            ratios.setdefault(datetime.fromtimestamp(h, UTC).hour, []).append(v / day_median)
    if len(ratios) < 12:
        return None
    return {hour: statistics.median(rs) for hour, rs in ratios.items() if len(rs) >= 3}


def analyse(
    item_id: int, s: Series, sold_per_day: float, rules: Rules, with_hour_profile: bool = True
) -> Signal:
    history = len(s.hours)
    market, min_price, quantity = s.market[-1], s.min_price[-1], s.quantity[-1]

    recent = s.market[-FAIR_WINDOW_H:]
    fair = int(statistics.median(recent))
    scale = robust_scale(recent, fair)
    z = (market - fair) / scale
    ranked = s.market[-RANK_WINDOW_H:]
    percentile = 100 * sum(1 for v in ranked if v < market) / len(ranked)
    trend = trend_pct_per_day(s.hours[-FAIR_WINDOW_H:], recent)
    supply_median = statistics.median(s.quantity[-FAIR_WINDOW_H:]) or 1
    supply_ratio = quantity / supply_median

    resale = int(fair * (1 - rules.cut))
    buy_below = int(resale * (1 - rules.margin))
    # List at the current cheapest price when that's at or above normal; otherwise at
    # the normal price (and the signal will say to hold).
    sell_at = max(min_price, fair)
    profit_per_unit = resale - min_price

    profile = hour_profile(s.hours, s.market) if with_hour_profile else None
    best_buy = best_sell = None
    effect = 0.0
    if profile:
        best_buy = min(profile, key=profile.__getitem__)
        best_sell = max(profile, key=profile.__getitem__)
        effect = (profile[best_sell] - profile[best_buy]) * 100

    action, reason = _decide(
        history, z, trend, sold_per_day, min_price, buy_below, profit_per_unit, quantity, supply_ratio, rules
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
    )


def _decide(
    history: int,
    z: float,
    trend: float,
    sold_per_day: float,
    min_price: int,
    buy_below: int,
    profit_per_unit: int,
    quantity: int,
    supply_ratio: float,
    rules: Rules,
) -> tuple[Action, str]:
    if history < MIN_HISTORY_H:
        return "NEW", f"collecting history ({history}h of {MIN_HISTORY_H}h)"
    if sold_per_day < rules.min_sold_per_day:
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
    if z >= rules.sell_z:
        thin = f", supply {supply_ratio:.1f}x normal" if supply_ratio <= 0.6 else ""
        return "SELL", f"{z:.1f} deviations above normal{thin}"
    if z <= rules.hold_z:
        why = "and still falling" if trend <= rules.falling_pct_day else "expect recovery"
        return "HOLD", f"price depressed ({z:.1f}), {why}"
    return "FAIR", "near normal price"


def sold_per_day(sales: Iterable[tuple[int, int]], since: int, now: int) -> float:
    total = sum(q for ts, q in sales if ts >= since)
    return total / max(1.0, (now - since) / DAY)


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
        """Replay the live rule (`analyse`) on each past point, seeing only data up to it."""
        if len(s.hours) < MIN_HISTORY_H + self.horizon_h:
            return
        self.items += 1
        last_signal_hour = -DAY
        for i in range(MIN_HISTORY_H, len(s.hours) - self.horizon_h, self.step_h):
            if s.hours[i] - last_signal_hour < DAY:
                continue
            start = max(0, i + 1 - RANK_WINDOW_H)
            past = Series(
                s.hours[start : i + 1],
                s.market[start : i + 1],
                s.min_price[start : i + 1],
                s.quantity[start : i + 1],
            )
            signal = analyse(0, past, sold_per_day, self.rules, with_hour_profile=False)
            if signal.action != "BUY":
                continue
            future_end = s.hours[i] + self.horizon_h * HOUR
            future = [m for h, m in zip(s.hours[i + 1 :], s.market[i + 1 :], strict=True) if h <= future_end]
            if not future:
                continue
            self.signals += 1
            last_signal_hour = s.hours[i]
            price = s.min_price[i]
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
