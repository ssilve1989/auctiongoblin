"""Run the analysis for a house, cached until new data arrives."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from .analytics import (
    DAY,
    HISTORY_WINDOW_S,
    RANK_WINDOW_S,
    Backtest,
    BacktestResult,
    DailyPrices,
    Rules,
    Series,
    Signal,
    analyse,
    hour_profile,
    iter_series,
    since,
)
from .config import Config
from .history_sources import FlowCache
from .hold import HoldAnalysis, SalesLookup, analyse_hold, quantile
from .pricing import net_profit_per_unit
from .store import ObservedDays, Store

# Items not seen in the last few hours have no current price to act on.
STALE_AFTER_S = 6 * 3600
SALES_WINDOW_S = 7 * DAY
HOLD_HISTORY_S = 50 * DAY  # daily history loaded for the hold analysis
OWN_DOWNSIDE_H = 72
FLIP_DAYS_OF_SALES = 2  # a flip buys at most two days' worth of sales


@dataclass(frozen=True)
class HouseAnalysis:
    house_id: int
    snapshot_id: int  # latest snapshot this analysis covers
    computed_at: int
    first_ts: int
    last_ts: int
    signals: dict[int, Signal]
    backtest: BacktestResult
    observed: ObservedDays  # watched time behind the sales figures
    daily_version: int = 0  # of the daily history the signals used

    @property
    def sales_trusted(self) -> bool:
        """Own sales figures rest on at least a day of watched time for every kind."""
        return self.observed.least >= 1.0

    @property
    def history_days(self) -> float:
        return (self.last_ts - self.first_ts) / DAY


def rules_for(config: Config, house_id: int) -> Rules:
    return Rules(cut=config.ah_cut(house_id), min_profit=config.min_profit_copper)


def daily_prices(store: Store, house_id: int, since: int) -> dict[int, DailyPrices]:
    """Complete days of market price per item since `since`."""
    out: dict[int, DailyPrices] = {}
    for item_id, day, _min, market, _median, _quantity, complete in store.daily_history(house_id, since):
        if complete and market > 0:
            d = out.setdefault(item_id, DailyPrices())
            d.days.append(day)
            d.market.append(market)
    return out


def analyse_house(
    store: Store,
    house_id: int,
    rules: Rules,
    snapshot_id: int | None = None,
    daily_version: int | None = None,
) -> HouseAnalysis | None:
    # Read the versions before the data: if a snapshot or backfill lands mid-analysis, this
    # result is labelled with the older one and the cache recomputes next time.
    if snapshot_id is None:
        snapshot_id = store.latest_snapshot_id(house_id)
    if daily_version is None:
        daily_version = store.daily_version(house_id)
    span = store.data_span(house_id)
    if span is None:
        return None
    first_ts, last_ts = span
    sales_since = max(first_ts, last_ts - SALES_WINDOW_S)
    sold = store.units_sold(house_id, sales_since)
    # Sales are only inferred between close snapshots of the same kind: divide by the
    # time that covers.
    observed = store.observed_days(house_id, sales_since)
    # Items whose own history is still short borrow normal price and trend from daily rows.
    daily = daily_prices(store, house_id, last_ts - RANK_WINDOW_S)

    signals: dict[int, Signal] = {}
    backtest = Backtest(rules)
    # Signals look at 14 days; the extra week loaded gives the backtest its lookback.
    for item_id, series in iter_series(store.item_history(house_id, last_ts - HISTORY_WINDOW_S)):
        if last_ts - series.hours[-1] > STALE_AFTER_S:
            continue
        spd = sold.get(item_id, 0) / observed.for_item(item_id)
        recent = since(series.hours, series.hours[-1] - RANK_WINDOW_S)
        signals[item_id] = analyse(
            item_id,
            _tail(series, recent),
            spd,
            rules,
            daily=daily.get(item_id),
            sales_known=observed.watched(item_id) >= 1.0,
        )
        if spd >= rules.min_sold_per_day:
            backtest.add(series, spd)

    return HouseAnalysis(
        house_id=house_id,
        snapshot_id=snapshot_id,
        computed_at=int(time.time()),
        first_ts=first_ts,
        last_ts=last_ts,
        signals=signals,
        backtest=backtest.result(),
        observed=observed,
        daily_version=daily_version,
    )


@dataclass(frozen=True)
class ItemChart:
    item_id: int
    series: Series
    sales_per_day: list[tuple[int, int]]  # (day start, units)
    hour_profile: dict[int, float] | None
    daily: list[tuple[int, int, int, float, int]]  # (day, min, market, quantity, complete)
    downside_pct: float | None  # worst-10% 72h outcome buying at the cheapest, after the cut


def flip_downside(s: Series, cut: float, horizon_h: int = OWN_DOWNSIDE_H) -> float | None:
    """The item's own worst-10% result of buying at the cheapest listing and selling at
    the market value `horizon_h` later, after the cut. Needs about 5 days of hours."""
    if len(s.hours) < 2 or s.hours[-1] - s.hours[0] < 5 * DAY:
        return None
    outcomes = []
    for i, t in enumerate(s.hours):
        j = since(s.hours, t + horizon_h * 3600)
        if j >= len(s.hours) or s.hours[j] - t > (horizon_h + 3) * 3600:
            continue
        if s.min_price[i] > 0:
            outcomes.append(s.market[j] * (1 - cut) / s.min_price[i] - 1)
    if len(outcomes) < 24:
        return None
    return round(quantile(outcomes, 0.1) * 100, 1)


@dataclass(frozen=True)
class FlipPosition:
    units: int
    capital: int  # copper
    profit: int  # after the cut, at the normal price
    days_to_sell: float | None


def flip_position(
    book: list[tuple[int, int]], fair: int, sold_per_day: float, cut: float
) -> FlipPosition | None:
    """Buy the listings under the buy limit, cheapest first, up to two days of sales."""
    cap = max(1, round(sold_per_day * FLIP_DAYS_OF_SALES))
    units = cost = profit = 0
    for price, quantity in book:
        take = min(quantity, cap - units)
        if take <= 0:
            break
        units += take
        cost += take * price
        profit += take * net_profit_per_unit(price, fair, cut)
    if units == 0:
        return None
    days = round(units / sold_per_day, 1) if sold_per_day > 0 else None
    return FlipPosition(units, cost, profit, days)


def hold_sales(
    own: HouseAnalysis | None,
    flows: FlowCache,
    key: Callable[[int], tuple[str, int, int, int]],
    max_lookups: int,
    budget_s: float,
) -> SalesLookup:
    """Sales per day for hold candidates: from our own collector once it has watched a
    full day, otherwise from tk.gg, fetching at most `max_lookups` items within
    `budget_s` (cached answers are free)."""
    trusted = own is not None and own.sales_trusted
    deadline = time.monotonic() + budget_s
    lookups = 0

    def lookup(item_id: int) -> tuple[float | None, str | None]:
        nonlocal lookups
        if trusted and own is not None and item_id in own.signals:
            return own.signals[item_id].sold_per_day, "own"
        found, flow = flows.cached(key(item_id))
        if not found and lookups < max_lookups and time.monotonic() < deadline:
            lookups += 1
            flow = flows.get(key(item_id))
        if flow is not None and flow.sold_per_day is not None:
            return flow.sold_per_day, "tk.gg"
        return None, None

    return lookup


def item_chart(
    store: Store, house_id: int, item_id: int, cut: float = 0.05, days: int = 14
) -> ItemChart | None:
    span = store.data_span(house_id)
    daily = store.single_item_daily(house_id, item_id, int(time.time()) - HOLD_HISTORY_S)
    if span is None and not daily:
        return None
    s = Series()
    sales: list[tuple[int, int]] = []
    if span is not None:
        start = span[1] - days * DAY
        found = next(iter_series(store.single_item_history(house_id, item_id, start)), None)
        if found is not None:
            s = found[1]
            sales = store.daily_sales(house_id, item_id, start)
    if not s.hours and not daily:
        return None
    return ItemChart(
        item_id,
        s,
        sales,
        hour_profile(s.hours, s.market) if s.hours else None,
        daily,
        flip_downside(s, cut),
    )


def _tail(s: Series, start: int) -> Series:
    if start == 0:
        return s
    return Series(s.hours[start:], s.market[start:], s.min_price[start:], s.quantity[start:])


class AnalysisCache:
    """Thread-safe per-house cache, recomputed only when a newer snapshot or daily
    history exists."""

    def __init__(self, config: Config) -> None:
        self._config = config
        self._lock = threading.Lock()
        self._cache: dict[int, HouseAnalysis] = {}

    def get(self, store: Store, house_id: int) -> HouseAnalysis | None:
        latest = store.latest_snapshot_id(house_id)
        version = store.daily_version(house_id)
        with self._lock:
            cached = self._cache.get(house_id)
            if cached and cached.snapshot_id == latest and cached.daily_version == version:
                return cached
        analysis = analyse_house(
            store, house_id, rules_for(self._config, house_id), snapshot_id=latest, daily_version=version
        )
        if analysis is not None:
            with self._lock:
                self._cache[house_id] = analysis
        return analysis


class HoldCache:
    """Per-house hold analysis, recomputed when the daily history changes."""

    def __init__(self, config: Config) -> None:
        self._config = config
        self._lock = threading.Lock()
        self._cache: dict[int, HoldAnalysis] = {}

    def cached(self, house_id: int, version: int) -> HoldAnalysis | None:
        with self._lock:
            hit = self._cache.get(house_id)
        return hit if hit and hit.version == version else None

    def compute(
        self, house_id: int, version: int, rows: list[tuple[int, int, int, int, int, float, int]]
    ) -> HoldAnalysis:
        """Analyse rows read under the caller's lock; the analysis itself needs none."""
        analysis = analyse_hold(rows, house_id, self._config.ah_cut(house_id), version)
        with self._lock:
            self._cache[house_id] = analysis
        return analysis
