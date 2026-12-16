"""Multi-day ("hold") analysis on daily price history.

Two simple, fixed rules pick candidates each day from items' daily market values:

  dip       well under its own 14-day normal (robust z <= -1.5 and >= 10% under) and not
            sliding (trend above -3%/day): bet on recovery
  momentum  rising (>= +2%/day over 7 days) but not yet stretched (0 to +25% over normal)
            and supply not flooding in: bet on the move continuing

The rules are then validated as the policy a person would follow: on every past day,
buy the top TOP_K picks at that day's market value and sell `horizon` days later at the
market value then, after the AH cut, a small undercut and a relist allowance. Returns are
also compared with the whole house's median move over the same days, because in a
rising market almost anything "works". Thresholds are fixed in advance, not fitted to
the data, so there is nothing to overfit and every past day is a fair test.

Uncertainty comes from a moving-block bootstrap over decision days (blocks as long as
the horizon), since items on the same day move together and overlapping holds share
days: the real sample is a handful of market periods, not thousands of item-days. A
strategy only counts as validated when the lower end of its 90% interval is above zero,
it beat the market, and at least half its picks made money (an average carried by a few
lucky picks is not something to bet on). Items under 50s, thinly listed or swinging
wildly day to day are left out: their "dips" are single odd listings, not markets.

Only complete days are used: a day observed for just a few hours would be biased
towards those hours.
"""

from __future__ import annotations

import math
import random
import statistics
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Literal

from .analytics import DAY, robust_scale, since, trend_pct_per_day

LOOKBACK_DAYS = 14  # "normal" = median market value over the previous 14 days
TREND_DAYS = 7
RANGE_DAYS = 30
MIN_PRESENT = 10  # listed on at least this many of the last 14 days
MIN_QUANTITY = 3.0  # average units listed that day: thinner items are mostly noise
MIN_MARKET = 5000  # 50s: cheaper items swing wildly on single listings and pay little
MAX_VOLATILITY = 0.25  # day-to-day swings above 25% before the decision: noise, not a market
HORIZONS = (3, 7)
EXPERIMENTAL_HORIZONS = frozenset({7})  # too few independent periods in ~35 days of data
TOP_K = 20
UNDERCUT = 0.02  # selling means listing a little under the cheapest
RELIST_COST = 0.01  # deposits lost on listings that expire, roughly
POSITION_SHARE = 0.25  # buy at most this share of what sells over the holding period
MIN_SOLD_PER_DAY = 1.0  # slower sellers tie up gold for too long to hold
MIN_VALIDATION_DAYS = 8
BOOTSTRAP_SAMPLES = 2000
RETURN_FLOOR, RETURN_CAP = -0.95, 1.0  # winsorise: one silly listing can't dominate
MIN_HIT_RATE = 0.5  # the typical pick must make money, not just a few lucky ones

Strategy = Literal["dip", "momentum"]
STRATEGIES: tuple[Strategy, ...] = ("dip", "momentum")


@dataclass
class ItemDays:
    """Complete days only, oldest first."""

    days: list[int] = field(default_factory=list)
    market: list[int] = field(default_factory=list)
    min_price: list[int] = field(default_factory=list)
    quantity: list[float] = field(default_factory=list)
    index: dict[int, int] = field(default_factory=dict)  # day -> position


def load_items(rows: Iterable[tuple[int, int, int, int, int, float, int]]) -> dict[int, ItemDays]:
    """From Store.daily_history rows (ordered by item, day)."""
    items: dict[int, ItemDays] = {}
    for item_id, day, min_price, market, _median, quantity, complete in rows:
        if not complete or market <= 0:
            continue
        it = items.setdefault(item_id, ItemDays())
        it.index[day] = len(it.days)
        it.days.append(day)
        it.market.append(market)
        it.min_price.append(min_price)
        it.quantity.append(quantity)
    return items


@dataclass(frozen=True)
class DayState:
    market: int
    fair: int
    gap: float  # market / fair - 1
    z: float
    trend: float  # %/day
    supply: float  # units listed vs the 14-day median
    range_pct: float  # where the price sits in its 30-day range, 0-100


def state_at(it: ItemDays, i: int) -> DayState | None:
    """The item's state on its i-th day, from that day and the days before only."""
    day = it.days[i]
    if it.quantity[i] < MIN_QUANTITY or it.market[i] < MIN_MARKET:
        return None
    lo = since(it.days, day - LOOKBACK_DAYS * DAY)
    prior = it.market[lo:i]
    present = i - since(it.days, day - (LOOKBACK_DAYS - 1) * DAY) + 1
    if present < MIN_PRESENT or len(prior) < MIN_PRESENT - 1:
        return None
    changes = [
        abs(math.log(it.market[k] / it.market[k - 1]))
        for k in range(lo + 1, i)
        if it.days[k] - it.days[k - 1] == DAY
    ]
    if changes and statistics.median(changes) > MAX_VOLATILITY:
        return None
    market = it.market[i]
    fair = statistics.median(prior)
    scale = robust_scale(prior, fair)
    t0 = since(it.days, day - (TREND_DAYS - 1) * DAY)
    trend = trend_pct_per_day(it.days[t0 : i + 1], it.market[t0 : i + 1])
    qty_median = statistics.median(it.quantity[lo:i]) or 1.0
    r0 = since(it.days, day - (RANGE_DAYS - 1) * DAY)
    window = it.market[r0 : i + 1]
    return DayState(
        market=market,
        fair=int(fair),
        gap=market / fair - 1,
        z=(market - fair) / scale,
        trend=trend,
        supply=it.quantity[i] / qty_median,
        range_pct=100 * sum(1 for v in window if v < market) / len(window),
    )


def pick(state: DayState) -> tuple[Strategy, float] | None:
    """(strategy, score); higher scores first."""
    if state.z <= -1.5 and state.gap <= -0.10 and state.trend > -3.0:
        return "dip", -state.z
    if state.trend >= 2.0 and 0.0 <= state.gap <= 0.25 and state.supply <= 1.2:
        return "momentum", state.trend
    return None


def gross_return(it: ItemDays, i: int, horizon: int) -> float | None:
    """Market value `horizon` days later vs on day i; None if not listed that day."""
    j = it.index.get(it.days[i] + horizon * DAY)
    if j is None:
        return None
    return it.market[j] / it.market[i] - 1


def net_return(gross: float, cut: float) -> float:
    return _clamp((1 + gross) * (1 - cut) * (1 - UNDERCUT) * (1 - RELIST_COST) - 1)


def _clamp(value: float) -> float:
    return min(RETURN_CAP, max(RETURN_FLOOR, value))


@dataclass(frozen=True)
class Validation:
    strategy: Strategy
    horizon: int
    days: int  # decision days with at least one pick whose outcome is known
    periods: float  # independent holding periods those days span
    picks: int
    mean_net_pct: float  # average of daily average net returns
    ci_low_pct: float  # 90% interval of that average
    ci_high_pct: float
    excess_pct: float  # average daily gross return of picks minus the house median
    hit_rate: float  # share of picks that made money after costs
    p10_pct: float  # worst-10% pick outcome
    no_exit_rate: float  # picks with no price at the horizon (not listed: no sale data)
    validated: bool


PicksByDay = dict[int, list[tuple[float, int, int]]]  # day -> (score, item, day index)


def picks_by_day(
    items: dict[int, ItemDays], states: dict[int, dict[int, DayState]]
) -> dict[Strategy, PicksByDay]:
    """Every past pick of each strategy, worked out once for all validations."""
    out: dict[Strategy, PicksByDay] = {strategy: {} for strategy in STRATEGIES}
    for item_id, per_item in states.items():
        it = items[item_id]
        for i, state in per_item.items():
            chosen = pick(state)
            if chosen:
                out[chosen[0]].setdefault(it.days[i], []).append((chosen[1], item_id, i))
    return out


def market_moves(
    items: dict[int, ItemDays], states: dict[int, dict[int, DayState]], horizon: int
) -> dict[int, float]:
    """Per day, the median gross move of every tradeable item over `horizon` days."""
    moves: dict[int, list[float]] = {}
    for item_id, per_item in states.items():
        it = items[item_id]
        for i in per_item:
            gross = gross_return(it, i, horizon)
            if gross is not None:
                moves.setdefault(it.days[i], []).append(_clamp(gross))
    return {day: statistics.median(values) for day, values in moves.items()}


def validate(
    items: dict[int, ItemDays],
    by_day: PicksByDay,
    moves: dict[int, float],
    strategy: Strategy,
    horizon: int,
    cut: float,
    seed: int = 7,
) -> Validation:
    last_day = max((it.days[-1] for it in items.values() if it.days), default=0)
    daily_net: list[float] = []
    daily_excess: list[float] = []
    pick_nets: list[float] = []
    no_exit = 0
    for day in sorted(d for d in by_day if d + horizon * DAY <= last_day):
        index = moves.get(day)
        nets, excess = [], []
        for _score, item_id, i in sorted(by_day[day], reverse=True)[:TOP_K]:
            gross = gross_return(items[item_id], i, horizon)
            if gross is None:
                no_exit += 1
                continue
            nets.append(net_return(gross, cut))
            if index is not None:
                excess.append(_clamp(gross) - index)
        if nets:
            daily_net.append(statistics.fmean(nets))
            pick_nets.extend(nets)
            if excess:
                daily_excess.append(statistics.fmean(excess))

    n = len(daily_net)
    mean_net = statistics.fmean(daily_net) if daily_net else 0.0
    low, high = _block_bootstrap(daily_net, horizon, seed) if n >= 2 else (mean_net, mean_net)
    excess = statistics.fmean(daily_excess) if daily_excess else 0.0
    total = len(pick_nets) + no_exit
    hit_rate = sum(1 for r in pick_nets if r > 0) / len(pick_nets) if pick_nets else 0.0
    return Validation(
        strategy=strategy,
        horizon=horizon,
        days=n,
        periods=round(n / horizon, 1),
        picks=len(pick_nets),
        mean_net_pct=round(mean_net * 100, 1),
        ci_low_pct=round(low * 100, 1),
        ci_high_pct=round(high * 100, 1),
        excess_pct=round(excess * 100, 1),
        hit_rate=round(hit_rate, 3),
        p10_pct=round(quantile(pick_nets, 0.1) * 100, 1) if pick_nets else 0.0,
        no_exit_rate=round(no_exit / total, 3) if total else 0.0,
        validated=n >= MIN_VALIDATION_DAYS and low > 0 and excess > 0 and hit_rate >= MIN_HIT_RATE,
    )


def _block_bootstrap(values: list[float], block: int, seed: int) -> tuple[float, float]:
    """90% interval of the mean, resampling runs of `block` consecutive days."""
    rng = random.Random(seed)
    n = len(values)
    block = max(1, min(block, n))
    starts = n - block + 1
    means = []
    for _ in range(BOOTSTRAP_SAMPLES):
        sample: list[float] = []
        while len(sample) < n:
            s = rng.randrange(starts)
            sample.extend(values[s : s + block])
        means.append(sum(sample[:n]) / n)
    means.sort()
    return quantile(means, 0.05), quantile(means, 0.95)


def quantile(values: list[float], q: float) -> float:
    """Linearly interpolated quantile; 0.0 for no values."""
    ordered = sorted(values)
    if not ordered:
        return 0.0
    pos = q * (len(ordered) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


@dataclass(frozen=True)
class Outcome:
    """An item's own past results for a holding period, after costs."""

    p10_pct: float
    median_pct: float
    count: int


@dataclass(frozen=True)
class Candidate:
    item_id: int
    strategy: Strategy
    score: float
    day: int
    market: int
    min_price: int
    quantity: float
    fair: int
    gap_pct: float
    z: float
    trend_pct_day: float
    supply_ratio: float
    range_pct: float
    volatility_pct: float  # standard deviation of day-to-day changes over 30 days
    upside_pct: float | None  # dip: back to normal, after costs
    own: dict[int, Outcome | None]  # horizon -> the item's own history


def own_outcomes(it: ItemDays, horizon: int, cut: float) -> Outcome | None:
    nets = [
        net_return(g, cut) for i in range(len(it.days)) if (g := gross_return(it, i, horizon)) is not None
    ]
    if len(nets) < 5:
        return None
    return Outcome(round(quantile(nets, 0.1) * 100, 1), round(statistics.median(nets) * 100, 1), len(nets))


def volatility(it: ItemDays) -> float:
    """Day-to-day volatility over the last 30 days, %."""
    start = since(it.days, it.days[-1] - (RANGE_DAYS - 1) * DAY)
    changes = [
        math.log(it.market[i] / it.market[i - 1])
        for i in range(start + 1, len(it.days))
        if it.days[i] - it.days[i - 1] == DAY
    ]
    return round(statistics.pstdev(changes) * 100, 1) if len(changes) >= 2 else 0.0


@dataclass(frozen=True)
class HoldAnalysis:
    house_id: int
    version: int
    computed_at: int
    first_day: int | None
    last_day: int | None  # latest complete day
    items: int  # items with enough complete history to judge
    validations: dict[int, dict[Strategy, Validation]]
    candidates: list[Candidate]


def analyse_hold(
    rows: Iterable[tuple[int, int, int, int, int, float, int]],
    house_id: int,
    cut: float,
    version: int = 0,
) -> HoldAnalysis:
    items = load_items(rows)
    states: dict[int, dict[int, DayState]] = {}
    for item_id, it in items.items():
        per_item = {i: s for i in range(len(it.days)) if (s := state_at(it, i)) is not None}
        if per_item:
            states[item_id] = per_item

    all_days = [d for it in items.values() for d in (it.days[0], it.days[-1])]
    last_day = max(all_days, default=None)
    picks = picks_by_day(items, states)
    validations = {}
    for h in HORIZONS:
        moves = market_moves(items, states, h)
        validations[h] = {s: validate(items, picks[s], moves, s, h, cut) for s in STRATEGIES}

    candidates: list[Candidate] = []
    for item_id, per_item in states.items():
        it = items[item_id]
        i = len(it.days) - 1
        if it.days[i] != last_day or i not in per_item:
            continue
        state = per_item[i]
        chosen = pick(state)
        if chosen is None:
            continue
        upside = net_return(state.fair / state.market - 1, cut) if chosen[0] == "dip" else None
        candidates.append(
            Candidate(
                item_id=item_id,
                strategy=chosen[0],
                score=round(chosen[1], 2),
                day=it.days[i],
                market=state.market,
                min_price=it.min_price[i],
                quantity=round(it.quantity[i], 1),
                fair=state.fair,
                gap_pct=round(state.gap * 100, 1),
                z=round(state.z, 2),
                trend_pct_day=round(state.trend, 2),
                supply_ratio=round(state.supply, 2),
                range_pct=round(state.range_pct, 1),
                volatility_pct=volatility(it),
                upside_pct=round(upside * 100, 1) if upside is not None else None,
                own={h: own_outcomes(it, h, cut) for h in HORIZONS},
            )
        )
    candidates.sort(key=lambda c: c.score, reverse=True)
    return HoldAnalysis(
        house_id=house_id,
        version=version,
        computed_at=int(time.time()),
        first_day=min(all_days, default=None),
        last_day=last_day,
        items=len(states),
        validations=validations,
        candidates=candidates,
    )


@dataclass(frozen=True)
class Position:
    units: int
    capital: int  # copper
    days_to_sell: float
    expected_profit: int | None  # copper; None unless the strategy is validated


def position(
    entry_price: int, sold_per_day: float, horizon: int, expected_net_pct: float | None
) -> Position | None:
    """A realistic buy: at most POSITION_SHARE of what sells over the holding period."""
    if sold_per_day <= 0 or entry_price <= 0:
        return None
    units = max(1, math.floor(POSITION_SHARE * sold_per_day * horizon))
    capital = units * entry_price
    profit = int(capital * expected_net_pct / 100) if expected_net_pct is not None else None
    return Position(units, capital, round(units / sold_per_day, 1), profit)


def interleave(candidates: list[Candidate]) -> list[Candidate]:
    """Strongest of each strategy in turn: dip 1, momentum 1, dip 2, ... Scores aren't
    comparable across strategies (a deviation vs a trend), so neither crowds out the other."""
    lists = [[c for c in candidates if c.strategy == s] for s in STRATEGIES]
    out = []
    for rank in range(max((len(x) for x in lists), default=0)):
        out.extend(x[rank] for x in lists if rank < len(x))
    return out


@dataclass(frozen=True)
class HoldPick:
    candidate: Candidate
    validated: bool
    sold_per_day: float
    sales_source: str
    entry: int  # current cheapest when known, else the day's market value
    position: Position | None


@dataclass(frozen=True)
class HoldSelection:
    picks: list[HoldPick]
    unknown_sales: int
    illiquid: int


SalesLookup = Callable[[int], tuple[float | None, str | None]]  # item -> (per day, source)


def select(
    analysis: HoldAnalysis, horizon: int, sales: SalesLookup, live_prices: dict[int, int]
) -> HoldSelection:
    """The candidates worth showing for a holding period: known to sell at least once a
    day, sized to a realistic position, with an expected profit if the strategy holds up."""
    picks: list[HoldPick] = []
    unknown = illiquid = 0
    for c in interleave(analysis.candidates):
        spd, source = sales(c.item_id)
        if spd is None or source is None:
            unknown += 1
            continue
        if spd < MIN_SOLD_PER_DAY:
            illiquid += 1
            continue
        validation = analysis.validations[horizon][c.strategy]
        expected = validation.mean_net_pct if validation.validated else None
        entry = live_prices.get(c.item_id) or c.market
        picks.append(
            HoldPick(c, validation.validated, spd, source, entry, position(entry, spd, horizon, expected))
        )
    return HoldSelection(picks, unknown, illiquid)
