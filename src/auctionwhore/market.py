"""Run the analysis for a house, cached until new data arrives."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from .analytics import (
    DAY,
    HISTORY_WINDOW_S,
    RANK_WINDOW_S,
    Backtest,
    BacktestResult,
    Rules,
    Series,
    Signal,
    analyse,
    hour_profile,
    iter_series,
    per_day,
    since,
)
from .config import Config
from .store import Store

# Items not seen in the last few hours have no current price to act on.
STALE_AFTER_S = 6 * 3600
SALES_WINDOW_S = 7 * DAY


@dataclass(frozen=True)
class HouseAnalysis:
    house_id: int
    snapshot_id: int  # latest snapshot this analysis covers
    computed_at: int
    first_ts: int
    last_ts: int
    signals: dict[int, Signal]
    backtest: BacktestResult

    @property
    def history_days(self) -> float:
        return (self.last_ts - self.first_ts) / DAY


def rules_for(config: Config, house_id: int) -> Rules:
    return Rules(cut=config.ah_cut(house_id), min_profit=config.min_profit_copper)


def analyse_house(
    store: Store, house_id: int, rules: Rules, snapshot_id: int | None = None
) -> HouseAnalysis | None:
    # Read the snapshot id before the data: if a snapshot lands mid-analysis, this result is
    # labelled with the older id and the cache recomputes next time instead of keeping it.
    if snapshot_id is None:
        snapshot_id = store.latest_snapshot_id(house_id)
    span = store.data_span(house_id)
    if span is None:
        return None
    first_ts, last_ts = span
    sales_since = max(first_ts, last_ts - SALES_WINDOW_S)
    sold = store.units_sold(house_id, sales_since)

    signals: dict[int, Signal] = {}
    backtest = Backtest(rules)
    # Signals look at 14 days; the extra week loaded gives the backtest its lookback.
    for item_id, series in iter_series(store.item_history(house_id, last_ts - HISTORY_WINDOW_S)):
        if last_ts - series.hours[-1] > STALE_AFTER_S:
            continue
        spd = per_day(sold.get(item_id, 0), sales_since, last_ts)
        recent = since(series.hours, series.hours[-1] - RANK_WINDOW_S)
        signals[item_id] = analyse(item_id, _tail(series, recent), spd, rules)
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
    )


@dataclass(frozen=True)
class ItemChart:
    item_id: int
    series: Series
    sales_per_day: list[tuple[int, int]]  # (day start, units)
    hour_profile: dict[int, float] | None


def item_chart(store: Store, house_id: int, item_id: int, days: int = 14) -> ItemChart | None:
    span = store.data_span(house_id)
    if span is None:
        return None
    start = span[1] - days * DAY
    series = next(iter_series(store.single_item_history(house_id, item_id, start)), None)
    if series is None:
        return None
    _, s = series
    return ItemChart(item_id, s, store.daily_sales(house_id, item_id, start), hour_profile(s.hours, s.market))


def _tail(s: Series, start: int) -> Series:
    if start == 0:
        return s
    return Series(s.hours[start:], s.market[start:], s.min_price[start:], s.quantity[start:])


class AnalysisCache:
    """Thread-safe per-house cache, recomputed only when a newer snapshot exists."""

    def __init__(self, config: Config) -> None:
        self._config = config
        self._lock = threading.Lock()
        self._cache: dict[int, HouseAnalysis] = {}

    def get(self, store: Store, house_id: int) -> HouseAnalysis | None:
        latest = store.latest_snapshot_id(house_id)
        with self._lock:
            cached = self._cache.get(house_id)
            if cached and cached.snapshot_id == latest:
                return cached
        analysis = analyse_house(store, house_id, rules_for(self._config, house_id), snapshot_id=latest)
        if analysis is not None:
            with self._lock:
                self._cache[house_id] = analysis
        return analysis
