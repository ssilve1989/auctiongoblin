import math

from auctiongoblin.hold import (
    DAY,
    MIN_MARKET,
    analyse_hold,
    interleave,
    load_items,
    market_moves,
    net_return,
    pick,
    picks_by_day,
    position,
    state_at,
    validate,
)

D0 = 1_800_000_000 - 1_800_000_000 % DAY


def rows(item_id: int, prices: list[int], quantity: float = 50, complete: int = 1, start: int = 0):
    return [(item_id, D0 + (start + d) * DAY, p, p, p, quantity, complete) for d, p in enumerate(prices) if p]


def wobble(n: int, base: int = 100_000, amplitude: float = 0.02, phase: float = 0.0) -> list[int]:
    return [int(base * (1 + amplitude * math.sin(i * 1.7 + phase))) for i in range(n)]


def test_partial_days_are_ignored():
    items = load_items(rows(7, [100_000] * 5, complete=0) + rows(8, [100_000] * 5))

    assert set(items) == {8}


def test_a_sharp_drop_in_a_steady_item_is_a_dip():
    prices = wobble(20)
    prices[-1] = 80_000
    it = load_items(rows(7, prices))[7]

    state = state_at(it, len(it.days) - 1)

    assert state is not None
    assert pick(state) == ("dip", -state.z)


def test_a_steady_climb_is_momentum():
    prices = [int(100_000 * 1.03**d) for d in range(20)]
    it = load_items(rows(7, prices))[7]

    state = state_at(it, len(it.days) - 1)

    assert state is not None
    assert state.trend > 2
    assert pick(state)[0] == "momentum"


def test_cheap_thin_or_patchy_items_are_not_judged():
    cheap = load_items(rows(1, [MIN_MARKET - 1] * 20))[1]
    thin = load_items(rows(2, wobble(20), quantity=1))[2]
    patchy_prices = wobble(20)
    for d in range(6, 19, 2):
        patchy_prices[d] = 0  # not listed every other day
    patchy = load_items(rows(3, patchy_prices))[3]

    assert state_at(cheap, 19) is None
    assert state_at(thin, 19) is None
    assert state_at(patchy, len(patchy.days) - 1) is None


def test_the_state_uses_only_the_past():
    prices = wobble(30)
    prices[19] = 80_000
    before = load_items(rows(7, prices[:20]))[7]
    after = load_items(rows(7, prices))[7]

    assert state_at(before, 19) == state_at(after, 19)


def test_net_return_takes_the_cut_and_selling_costs():
    assert net_return(0.0, 0.05) < -0.05
    assert net_return(10.0, 0.05) == 1.0  # capped: one odd listing can't dominate


def recovering_market(n_items: int, days: int, recovers: bool) -> list[tuple]:
    """Each item dips once, on a staggered day; afterwards it either recovers or keeps
    sliding from the dipped price."""
    out = []
    for item in range(n_items):
        prices = wobble(days, phase=item)
        d = 15 + item % (days - 19)
        prices[d] = int(prices[d] * 0.8)
        if not recovers:
            for k in range(d + 1, days):
                prices[k] = int(prices[d] * 0.985 ** (k - d))
        out += rows(100 + item, prices)
    return out


def test_dips_that_recover_validate_and_dips_that_keep_falling_do_not():
    good = analyse_hold(recovering_market(30, 40, recovers=True), 111, cut=0.05)
    bad = analyse_hold(recovering_market(30, 40, recovers=False), 111, cut=0.05)

    assert good.validations[3]["dip"].validated
    assert good.validations[3]["dip"].mean_net_pct > 0
    assert not bad.validations[3]["dip"].validated
    assert bad.validations[3]["dip"].mean_net_pct < 0


def test_too_little_history_never_validates():
    analysis = analyse_hold(recovering_market(30, 20, recovers=True), 111, cut=0.05)

    for per_strategy in analysis.validations.values():
        for v in per_strategy.values():
            assert not v.validated


def test_validation_counts_picks_with_no_exit_price():
    prices = wobble(25)
    prices[20] = 80_000
    prices[23] = 0  # gone three days later
    items = load_items(rows(7, prices))
    states = {7: {i: s for i in range(len(items[7].days)) if (s := state_at(items[7], i))}}

    v = validate(
        items, picks_by_day(items, states)["dip"], market_moves(items, states, 3), "dip", 3, cut=0.05
    )

    assert v.no_exit_rate == 1.0
    assert v.picks == 0


def test_candidates_come_from_the_latest_day():
    data = rows(7, wobble(20)[:-1] + [80_000]) + rows(8, wobble(20))
    analysis = analyse_hold(data, 111, cut=0.05)

    assert [c.item_id for c in analysis.candidates] == [7]
    assert analysis.candidates[0].upside_pct > 0


def test_position_caps_units_at_a_share_of_sales():
    pos = position(entry_price=10_000, sold_per_day=8, horizon=3, expected_net_pct=10.0)

    assert pos is not None
    assert pos.units == 6  # a quarter of 24 units sold over 3 days
    assert pos.capital == 60_000
    assert pos.expected_profit == 6_000
    assert position(10_000, 0, 3, 10.0) is None
    assert position(10_000, 8, 3, None).expected_profit is None


def test_sales_lookups_are_shared_between_strategies():
    from auctiongoblin.hold import Candidate

    def cand(item_id: int, strategy: str, score: float) -> Candidate:
        return Candidate(item_id, strategy, score, 0, 1, 1, 1, 1, 0, 0, 0, 1, 50, 0, None, {})

    ranked = [cand(1, "momentum", 12), cand(2, "momentum", 9), cand(3, "dip", 3), cand(4, "dip", 2)]

    assert [c.item_id for c in interleave(ranked)] == [3, 1, 4, 2]
