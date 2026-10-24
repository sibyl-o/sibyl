"""Kelly sizing of a hunt PASS (``sibyl.research.hunt_sizing``).

The hand-worked cases use the venue fee ``kalshi_fee_cents`` (ceil ONCE on the order
total). At ask 50 the per-contract fee term is 7 * 50 * 50 / 10_000 = 1.75 cents, so
fee(1..4) = 2, 4, 6, 7 cents and fee(n)/n = 2, 2, 2, 1.75: the rounding charges small n
more per contract. At ask 5, fee(4) = ceil(1.33) = 2 and fee(3) = ceil(0.9975) = 1.
"""

from __future__ import annotations

import math
from fractions import Fraction

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from sibyl.exchanges.kalshi.dedup import CorrelatedBetError
from sibyl.learning.alpha_event_ledger import kalshi_fee_cents
from sibyl.research import hunt
from sibyl.research.hunt_sizing import (
    Leg,
    effective_price,
    kelly_fraction,
    lb_net_at,
    size_cluster,
)

BOOT = hunt.BOOTSTRAP_TEST
NHL_STL = "KXNHLGAME-26APR16STLUTA-STL"
NHL_UTA = "KXNHLGAME-26APR16STLUTA-UTA"
NHL_LA = "KXNHLGAME-26APR16LACGY-LA"


def _one(ask: int, *, lb: float, v: int, bankroll: int, ask_size: int = 1000,
         lam: float = 0.25, max_fraction: float = 1.0, buffer: int = 1) -> int:  # fmt: skip
    out = size_cluster(
        "c1", [Leg(NHL_STL, ask, ask_size)], lb_net_c=lb, lb_test=BOOT, validated_size=v,
        bankroll_c=bankroll, buffer_c=buffer, lam=lam, max_fraction=max_fraction,
    )  # fmt: skip
    return out.legs[0].n


def _oracle_f(ask: int, lb: float, v: int, n: int, buffer: int, lam: float,
              max_fraction: float) -> Fraction:  # fmt: skip
    """An independent statement of f(n): the fee recomputed at n, the LB re-priced from v
    to n (downward only), floats read as their decimal."""
    cost = n * ask + kalshi_fee_cents(ask, n) + n * buffer
    saving = Fraction(kalshi_fee_cents(ask, v), v) - Fraction(kalshi_fee_cents(ask, n), n)
    lb_n = Fraction(str(lb)) + (saving if saving < 0 else 0)
    k = Fraction(cost, n)
    if k >= 100:
        return Fraction(0)
    return min(Fraction(str(max_fraction)),
               Fraction(str(lam)) * max(Fraction(0), lb_n) / (100 - k))  # fmt: skip


def _oracle_feasible(ask: int, lb: float, v: int, n: int, bankroll: int, buffer: int,
                     lam: float, max_fraction: float, cap: int | None = None) -> bool:  # fmt: skip
    """A single leg's constraint: whole cost in integer cents within its own Kelly at n
    AND within the one-leg cluster budget B * f(cap), cap = v unless given."""
    cost = n * ask + kalshi_fee_cents(ask, n) + n * buffer
    f_cap = _oracle_f(ask, lb, v, v if cap is None else cap, buffer, lam, max_fraction)
    f_n = _oracle_f(ask, lb, v, n, buffer, lam, max_fraction)
    return cost <= f_n * bankroll and cost <= f_cap * bankroll


# ── the pieces ─────────────────────────────────────────────────────────────────


def test_effective_price_recomputes_the_fee_at_n() -> None:
    assert effective_price(50, 1, 1) == Fraction(53)
    assert effective_price(50, 3, 1) == Fraction(53)
    assert effective_price(50, 4, 1) == Fraction(211, 4)  # 52.75
    assert effective_price(5, 3, 2) == Fraction(5) + Fraction(1, 3) + 2


def test_lb_reprice_is_more_conservative_at_small_n() -> None:
    # LB_net(n) = LB_net(v) + fee(v)/v - fee(n)/n (the buffer cancels).
    assert lb_net_at(5.0, ask_c=50, validated_size=4, n=4) == Fraction(5)
    assert lb_net_at(5.0, ask_c=50, validated_size=4, n=1) == Fraction(19, 4)
    assert lb_net_at(5.0, ask_c=50, validated_size=4, n=1) < Fraction(5)


def test_a_fee_saving_at_n_is_not_credited() -> None:
    # At ask 1 the fee term is 0.0693 per contract: fee(9) = 1, fee(15) = 2, so
    # fee(9)/9 = 1/9 < fee(15)/15 = 2/15. The literal re-price would RAISE the bound by
    # 2/15 - 1/9 = 1/45 at n=9; the validated bound is the ceiling instead.
    assert (kalshi_fee_cents(1, 9), kalshi_fee_cents(1, 15)) == (1, 2)
    assert lb_net_at(0.0, ask_c=1, validated_size=15, n=9) == 0
    assert lb_net_at(3.0, ask_c=1, validated_size=15, n=9) == 3
    # LB 0 at v=15 sizes nothing at any n (hypothesis found n=9 under the literal form).
    assert _one(1, lb=0.0, v=15, bankroll=44500, ask_size=9, lam=1.0) == 0


@pytest.mark.parametrize("lb", [0.0, -0.0, -1e-9, -3.0, -50.0])
@pytest.mark.parametrize("n", [1, 2, 4])
def test_f_is_zero_when_lb_is_not_positive(lb: float, n: int) -> None:
    # n = 4 = v: no re-pricing, so a non-positive LB itself must clip to 0.
    f = kelly_fraction(lb, ask_c=50, validated_size=4, n=n, buffer_c=1, lam=0.25,
                       max_fraction=1.0)  # fmt: skip
    assert f == 0


def test_f_scales_with_lambda_and_clips_at_max_fraction() -> None:
    def kf(lam: float, mx: float) -> Fraction:
        return kelly_fraction(5.0, ask_c=50, validated_size=4, n=4, buffer_c=1, lam=lam,
                              max_fraction=mx)  # fmt: skip

    # f = lam * 5 / (100 - 52.75)
    assert kf(0.25, 1.0) == Fraction(1, 4) * 5 / Fraction(189, 4)
    assert kf(0.5, 1.0) == 2 * kf(0.25, 1.0)
    assert kf(1.0, 0.05) == Fraction(1, 20)
    assert kf(0.25, 0.05) == kf(0.25, 1.0)  # under the clip: unchanged


def test_default_lambda_is_quarter_kelly() -> None:
    # Quarter Kelly at v=4 affords 4 at B=7976 (test_boundary_ask_50); half Kelly would
    # afford 4 at half that bankroll.
    out = size_cluster("c", [Leg(NHL_STL, 50, 100)], lb_net_c=5.0, lb_test=BOOT,
                       validated_size=4, bankroll_c=7975, buffer_c=1,
                       max_fraction=1.0)  # fmt: skip
    assert out.legs[0].n == 3
    assert out.legs[0].f == Fraction(1, 4) * Fraction(19, 4) / 47


def test_effective_price_at_or_above_100_means_no_bet() -> None:
    # ask 98 + fee(1)=1 + buffer 1 = 100: nothing left to win.
    assert kelly_fraction(10.0, ask_c=98, validated_size=1, n=1, buffer_c=1, lam=1.0,
                          max_fraction=1.0) == 0  # fmt: skip
    assert _one(98, lb=10.0, v=1, bankroll=10**9, lam=1.0) == 0


# ── n: the largest affordable size, at the boundary ────────────────────────────


def test_boundary_exact_equality_n_passes_and_n_plus_1_fails() -> None:
    # ask 5, v 4, LB 2, buffer 1: k(4) = 6.5, f(4) = (1/4)*2/93.5 = 1/187, cost(4) = 26 =
    # f(4) * 4862 EXACTLY. One cent less of bankroll and 4 is unaffordable.
    assert _one(5, lb=2.0, v=4, bankroll=4862) == 4
    assert _one(5, lb=2.0, v=4, bankroll=4861) == 3


def test_boundary_ask_50() -> None:
    # n=4: 211 <= (5/189) B iff B >= 39879/5 = 7975.8;
    # n=3: 159 <= (19/752) B iff B >= 119568/19 = 6293.05.
    assert _one(50, lb=5.0, v=4, bankroll=7976) == 4
    assert _one(50, lb=5.0, v=4, bankroll=7975) == 3
    assert _one(50, lb=5.0, v=4, bankroll=6294) == 3
    assert _one(50, lb=5.0, v=4, bankroll=6293) == 2


def test_fee_round_up_at_n_makes_it_unaffordable() -> None:
    # Charging fee(v)/v = 1.75 at every n (no recompute) would afford n=3 at B=6000
    # (3 * 52.75 = 158.25 <= (5/189) * 6000 = 158.7). At n=3 the real fee is 6, not 5.25:
    # cost 159 against (19/752) * 6000 = 151.6 -> unaffordable, so n = 2.
    assert _one(50, lb=5.0, v=4, bankroll=6000) == 2
    leg = size_cluster("c", [Leg(NHL_STL, 50, 100)], lb_net_c=5.0, lb_test=BOOT,
                       validated_size=4, bankroll_c=6000, buffer_c=1, lam=0.25,
                       max_fraction=1.0).legs[0]  # fmt: skip
    assert (leg.fee_c, leg.cost_c) == (4, 106)
    assert leg.k == Fraction(53)
    assert leg.lb_net == Fraction(19, 4)


def test_circular_case_largest_n_is_not_the_first_affordable_from_below() -> None:
    # ask 10, v 3, LB 1, buffer 1: fee(1..3) = 1, 2, 2 (ceil of 0.63, 1.26, 1.89), so
    # fee(v)/v = 2/3 and both k and f move with n:
    #   n=1: k 12,   LB_net 2/3, f 1/528,  cost 12 <= 12372/528  = 23.4  affordable
    #   n=2: k 12,   LB_net 2/3, f 1/528,  cost 24 >  23.4               NOT affordable
    #   n=3: k 35/3, LB_net 1,   f 3/1060, cost 35 <= 37116/1060 = 35.01 affordable
    # Affordability is not monotone in n: an upward scan stopping at the first miss
    # answers 1; the definition (the LARGEST affordable n) answers 3.
    b = 12372
    feas = [n for n in range(1, 4) if _oracle_feasible(10, 1.0, 3, n, b, 1, 0.25, 1.0)]
    assert feas == [1, 3]
    assert _one(10, lb=1.0, v=3, bankroll=b) == 3


# ── caps ───────────────────────────────────────────────────────────────────────


def test_n_never_exceeds_validated_size_or_ask_size() -> None:
    assert _one(50, lb=20.0, v=2, bankroll=10**9, ask_size=1000) == 2
    assert _one(50, lb=20.0, v=40, bankroll=10**9, ask_size=3) == 3
    assert _one(50, lb=20.0, v=40, bankroll=10**9, ask_size=0) == 0


def test_lb_not_positive_sizes_zero() -> None:
    assert _one(50, lb=0.0, v=4, bankroll=10**9) == 0
    assert _one(50, lb=-2.0, v=4, bankroll=10**9) == 0


# ── one budget per cluster; double-sided is unrepresentable ────────────────────


def test_two_legs_in_one_cluster_share_one_budget() -> None:
    alone = size_cluster("g", [Leg(NHL_STL, 50, 100)], lb_net_c=5.0, lb_test=BOOT,
                         validated_size=4, bankroll_c=7976, buffer_c=1, lam=0.25,
                         max_fraction=1.0)  # fmt: skip
    assert alone.legs[0].n == 4 and alone.cost_c == 211
    both = size_cluster("g", [Leg(NHL_STL, 50, 100), Leg(NHL_LA, 50, 100)], lb_net_c=5.0,
                        lb_test=BOOT, validated_size=4, bankroll_c=7976, buffer_c=1,
                        lam=0.25, max_fraction=1.0)  # fmt: skip
    assert [x.n for x in both.legs] == [4, 0]
    assert both.cost_c == 211
    # The cluster's whole outlay never exceeds the Kelly budget.
    assert both.cost_c <= both.legs[0].f * 7976


def test_shared_budget_splits_when_there_is_room() -> None:
    both = size_cluster("g", [Leg(NHL_STL, 50, 100), Leg(NHL_LA, 50, 100)], lb_net_c=5.0,
                        lb_test=BOOT, validated_size=2, bankroll_c=7976, buffer_c=1,
                        lam=0.25, max_fraction=1.0)  # fmt: skip
    # v=2: k=53, lb_net=5, f = (5/4)/47 = 5/188; budget = 212.1. Two legs of 2 cost 212.
    assert [x.n for x in both.legs] == [2, 2]
    assert both.cost_c == 212


def test_double_sided_binary_pair_is_refused() -> None:
    with pytest.raises(CorrelatedBetError):
        size_cluster("g", [Leg(NHL_STL, 40, 100), Leg(NHL_UTA, 55, 100)], lb_net_c=5.0,
                     lb_test=BOOT, validated_size=4, bankroll_c=10**6, buffer_c=1,
                     lam=0.25, max_fraction=1.0)  # fmt: skip


def test_same_contract_twice_is_refused_in_both_kinds() -> None:
    for kind in ("binary", "bracket"):
        with pytest.raises((CorrelatedBetError, ValueError)):
            size_cluster("g", [Leg(NHL_STL, 40, 100), Leg(NHL_STL, 40, 100)], lb_net_c=5.0,
                         lb_test=BOOT, validated_size=4, bankroll_c=10**6, buffer_c=1,
                         lam=0.25, max_fraction=1.0, kind=kind)  # fmt: skip


@pytest.mark.parametrize("legs", [
    [Leg(NHL_STL, 40, 100), Leg(NHL_UTA, 55, 100)],  # the 2026-04-16 doubling trap
    [Leg(NHL_STL, 40, 100)],  # one side alone: still a binary game, not a bracket
    [Leg("kxnbagame-26OCT23BOSNYK-BOS", 40, 100)],  # the pattern ignores case
])  # fmt: skip
def test_kind_bracket_is_refused_for_a_binary_game_ticker(legs: list[Leg]) -> None:
    """The caller's ``kind`` label is checked against the ticker: a contract whose id
    alone encodes a binary game cannot be sized as a bracket leg, so the two sides of
    one game cannot ride the BracketExposure path as two legal partition legs."""
    with pytest.raises(CorrelatedBetError):
        size_cluster("g", legs, lb_net_c=5.0, lb_test=BOOT, validated_size=4,
                     bankroll_c=10**6, buffer_c=1, max_fraction=1.0,
                     kind="bracket")  # fmt: skip


def test_bracket_legs_of_one_event_are_one_exposure_with_one_budget() -> None:
    a, b = "KXHIGHCHI-26OCT23-B75.5", "KXHIGHCHI-26OCT23-B77.5"
    out = size_cluster("day", [Leg(a, 50, 100), Leg(b, 50, 100)], lb_net_c=5.0,
                       lb_test=BOOT, validated_size=2, bankroll_c=7976, buffer_c=1,
                       lam=0.25, max_fraction=1.0, kind="bracket")  # fmt: skip
    assert [x.n for x in out.legs] == [2, 2] and out.cost_c == 212
    with pytest.raises(CorrelatedBetError):  # the same legs as a BINARY event: refused
        size_cluster("day", [Leg(a, 50, 100), Leg(b, 50, 100)], lb_net_c=5.0, lb_test=BOOT,
                     validated_size=2, bankroll_c=7976, buffer_c=1, lam=0.25,
                     max_fraction=1.0)  # fmt: skip


# ── refusals ───────────────────────────────────────────────────────────────────


def test_exact_test_lb_is_per_cluster_and_refused() -> None:
    with pytest.raises(ValueError, match="per contract"):
        size_cluster("g", [Leg(NHL_STL, 50, 100)], lb_net_c=5.0, lb_test=hunt.EXACT_TEST,
                     validated_size=4, bankroll_c=10**6, buffer_c=1, lam=0.25,
                     max_fraction=1.0)  # fmt: skip


@pytest.mark.parametrize(
    "kw",
    [
        {"lb_net_c": math.nan}, {"lb_net_c": math.inf}, {"validated_size": 0},
        {"bankroll_c": -1}, {"bankroll_c": 10.0}, {"buffer_c": -1}, {"lam": 0.0},
        {"lam": 1.5}, {"max_fraction": 0.0}, {"max_fraction": 1.5}, {"kind": "scalar"},
    ],
)  # fmt: skip
def test_bad_inputs_are_refused(kw: dict[str, object]) -> None:
    args: dict[str, object] = {
        "lb_net_c": 5.0, "lb_test": BOOT, "validated_size": 4, "bankroll_c": 10**6,
        "buffer_c": 1, "lam": 0.25, "max_fraction": 1.0,
    }  # fmt: skip
    args.update(kw)
    with pytest.raises(ValueError):
        size_cluster("g", [Leg(NHL_STL, 50, 100)], **args)  # type: ignore[arg-type]


@pytest.mark.parametrize("leg", [Leg(NHL_STL, 0, 10), Leg(NHL_STL, 100, 10),
                                 Leg(NHL_STL, 50, -1)])  # fmt: skip
def test_bad_legs_are_refused(leg: Leg) -> None:
    with pytest.raises(ValueError):
        size_cluster("g", [leg], lb_net_c=5.0, lb_test=BOOT, validated_size=4,
                     bankroll_c=10**6, buffer_c=1, lam=0.25, max_fraction=1.0)  # fmt: skip


# ── properties ─────────────────────────────────────────────────────────────────

_ASK = st.integers(1, 99)
_V = st.integers(1, 30)
_SIZE = st.integers(0, 40)
_B = st.integers(0, 2_000_000)
_LB = st.floats(-20.0, 40.0, allow_nan=False)
_LAM = st.sampled_from([0.1, 0.25, 0.5, 1.0])
_MX = st.sampled_from([0.01, 0.05, 0.2, 1.0])


@settings(max_examples=300, deadline=None)
@given(_ASK, _V, _SIZE, _B, _LB, _LAM, _MX, st.integers(0, 3))
def test_property_n_is_the_largest_feasible_within_caps(
    ask: int, v: int, size: int, b: int, lb: float, lam: float, mx: float, buf: int
) -> None:
    n = _one(ask, lb=lb, v=v, bankroll=b, ask_size=size, lam=lam, max_fraction=mx,
             buffer=buf)  # fmt: skip
    cap = min(v, size)
    assert 0 <= n <= cap
    if n:
        assert _oracle_feasible(ask, lb, v, n, b, buf, lam, mx, cap=cap)
    for m in range(n + 1, cap + 1):
        assert not _oracle_feasible(ask, lb, v, m, b, buf, lam, mx, cap=cap)
    if lb <= 0:
        assert n == 0


@settings(max_examples=300, deadline=None)
@given(_ASK, _V, _SIZE, _B, _LB, _LB, _LAM, _MX)
def test_property_n_is_monotone_in_lb(
    ask: int, v: int, size: int, b: int, lb1: float, lb2: float, lam: float, mx: float
) -> None:
    lo, hi = sorted((lb1, lb2))
    assert _one(ask, lb=lo, v=v, bankroll=b, ask_size=size, lam=lam, max_fraction=mx) <= _one(
        ask, lb=hi, v=v, bankroll=b, ask_size=size, lam=lam, max_fraction=mx
    )


# ── rulings 2-4 (tau, 2026-10-23) ──────────────────────────────────────────────
#
# Ruling 2 (as amended 19:05): ONE budget per cluster, B_c = B * min_i f_i(cap_i),
# cap_i = min(ask_size_i, validated_size). Legs are allocated in SORTED contract_id
# order; each takes its largest n with BOTH (a) n * k_i(n) <= f_i(n) * B (its own
# Kelly) and (b) the cluster's cumulative integer cost <= B_c.

WX_A = "KXHIGHCHI-26OCT23-B75.5"
WX_B = "KXHIGHCHI-26OCT23-B77.5"
WX_C = "KXHIGHNY-26OCT23-B60.5"
WX_D = "KXHIGHNY-26OCT23-B62.5"


def _sized(out: object) -> dict[str, int]:
    return {x.contract_id: x.n for x in out.legs}  # type: ignore[attr-defined]


def test_cluster_allocates_in_sorted_contract_id_order_not_input_order() -> None:
    # NHL_LA sorts before NHL_STL; one budget (B_c = 7976 * 5/189 = 211.0) affords ONE
    # leg of 4, and it goes to the sorted-first leg whatever order the caller used.
    kw = dict(lb_net_c=5.0, lb_test=BOOT, validated_size=4, bankroll_c=7976, buffer_c=1,
              lam=0.25, max_fraction=1.0)  # fmt: skip
    assert NHL_LA < NHL_STL
    for order in ([Leg(NHL_STL, 50, 100), Leg(NHL_LA, 50, 100)],
                  [Leg(NHL_LA, 50, 100), Leg(NHL_STL, 50, 100)]):  # fmt: skip
        out = size_cluster("g", order, **kw)  # type: ignore[arg-type]
        assert _sized(out) == {NHL_LA: 4, NHL_STL: 0}
        assert [x.contract_id for x in out.legs] == [NHL_LA, NHL_STL]


def test_cluster_budget_is_bankroll_times_the_min_fraction_at_each_cap() -> None:
    # ask 50, cap 4: f = (1/4) * 5 / 47.25 = 5/189. ask 30, cap 4: fee(30, 4) =
    # ceil(5.88) = 6, k = 32.5, f = (1/4) * 5 / 67.5 = 1/54 < 5/189. B_c = B / 54.
    assert kalshi_fee_cents(30, 4) == 6
    b = 10**6
    out = size_cluster("day", [Leg(WX_A, 50, 100), Leg(WX_B, 30, 100)], lb_net_c=5.0,
                       lb_test=BOOT, validated_size=4, bankroll_c=b, buffer_c=1, lam=0.25,
                       max_fraction=1.0, kind="bracket")  # fmt: skip
    assert out.budget == Fraction(b, 54)
    assert out.cost_c <= out.budget


def test_cluster_budget_is_at_the_cap_not_the_min_over_n() -> None:
    # The 1-lot fee: at ask 50, fee(1)/1 = 2 > fee(4)/4 = 1.75, so LB_net(1) = 0.25 - 0.25
    # = 0 <= 0 < LB_net(4) = 0.25. A min over n in [1, cap] would make B_c = 0; at the cap
    # f(4) = 0.25 / 47.25 = 1/189 and cost(4) = 211 = B_c at B = 211 * 189 = 39879.
    assert lb_net_at(0.25, ask_c=50, validated_size=4, n=1) == 0
    assert lb_net_at(0.25, ask_c=50, validated_size=4, n=4) == Fraction(1, 4)
    out = size_cluster("g", [Leg(NHL_STL, 50, 100)], lb_net_c=0.25, lb_test=BOOT,
                       validated_size=4, bankroll_c=39879, buffer_c=1, lam=1.0,
                       max_fraction=1.0)  # fmt: skip
    assert out.budget == Fraction(39879, 189) == 211
    assert out.legs[0].n == 4 and out.cost_c == 211


def test_each_leg_stays_within_its_own_kelly_at_n() -> None:
    # ask 10, v 3, LB 1 (the circular case) at B = 12000: B_c = 12000 * 3/1060 = 33.96.
    #   n=3: cost 35 > 33.96                          fails both
    #   n=2: cost 24 <= B_c, but f(2) * B = 22.73 < 24  fails its own Kelly
    #   n=1: cost 12 <= 22.73 and <= B_c               n = 1
    out = size_cluster("g", [Leg(NHL_STL, 10, 100)], lb_net_c=1.0, lb_test=BOOT,
                       validated_size=3, bankroll_c=12000, buffer_c=1, lam=0.25,
                       max_fraction=1.0)  # fmt: skip
    assert out.budget == Fraction(12000 * 3, 1060)
    assert out.legs[0].n == 1


def test_cumulative_cluster_cost_is_bounded_by_the_one_budget() -> None:
    # Each leg alone fits B_c (4 contracts, 211 cents); both together (422) do not.
    out = size_cluster("g", [Leg(NHL_STL, 50, 100), Leg(NHL_LA, 50, 100)], lb_net_c=5.0,
                       lb_test=BOOT, validated_size=4, bankroll_c=7976, buffer_c=1,
                       lam=0.25, max_fraction=1.0)  # fmt: skip
    assert out.cost_c == 211 <= out.budget < 2 * 211


@settings(max_examples=200, deadline=None)
@given(st.lists(st.tuples(_ASK, _SIZE), min_size=1, max_size=4), _V, _B, _LB, st.data())
def test_property_cluster_sizing_is_permutation_invariant(
    legs: list[tuple[int, int]], v: int, b: int, lb: float, data: st.DataObject
) -> None:
    ids = [WX_A, WX_B, WX_C, WX_D][: len(legs)]
    given_legs = [Leg(c, a, s) for c, (a, s) in zip(ids, legs, strict=True)]
    shuffled = data.draw(st.permutations(given_legs))
    kw = dict(lb_net_c=lb, lb_test=BOOT, validated_size=v, bankroll_c=b, buffer_c=1,
              lam=0.25, max_fraction=1.0, kind="bracket")  # fmt: skip
    one = size_cluster("day", given_legs, **kw)  # type: ignore[arg-type]
    two = size_cluster("day", shuffled, **kw)  # type: ignore[arg-type]
    assert _sized(one) == _sized(two)
    assert one.cost_c == two.cost_c


@settings(max_examples=200, deadline=None)
@given(st.lists(st.tuples(_ASK, _SIZE), min_size=1, max_size=4), _V, _B, _LB)
def test_property_cluster_total_within_budget_and_each_leg_within_its_f(
    legs: list[tuple[int, int]], v: int, b: int, lb: float
) -> None:
    ids = [WX_A, WX_B, WX_C, WX_D][: len(legs)]
    out = size_cluster("day", [Leg(c, a, s) for c, (a, s) in zip(ids, legs, strict=True)],
                       lb_net_c=lb, lb_test=BOOT, validated_size=v, bankroll_c=b,
                       buffer_c=1, lam=0.25, max_fraction=1.0, kind="bracket")  # fmt: skip
    caps = [(a, min(s, v)) for a, s in legs]
    fs = [kelly_fraction(lb, ask_c=a, validated_size=v, n=c, buffer_c=1, lam=0.25,
                         max_fraction=1.0) for a, c in caps if c > 0]  # fmt: skip
    assert out.budget == (b * min(fs) if fs else 0)
    assert out.cost_c == sum(x.cost_c for x in out.legs) <= out.budget
    for x in out.legs:
        assert x.cost_c <= x.f * b


# ── ruling 3: the float boundary ───────────────────────────────────────────────


def test_float_max_fraction_boundary_is_exact() -> None:
    # cost(1) at ask 1 = 1 + fee(1, 1) = 1 + 1 + buffer 1 = 3 <= 0.3 * 10 = 3. The float
    # 0.3 is 0.29999999999999998889..., which would make the budget 2.999... < 3.
    assert kalshi_fee_cents(1, 1) == 1
    out = size_cluster("c", [Leg("KX-E-A", 1, 1)], lb_net_c=1000.0, lb_test=BOOT,
                       validated_size=1, bankroll_c=10, buffer_c=1, max_fraction=0.3,
                       lam=1.0)  # fmt: skip
    assert out.legs[0].n == 1 and out.cost_c == 3
    assert out.legs[0].f == Fraction(3, 10)


def test_float_lambda_and_lb_are_read_as_their_decimal() -> None:
    # lam 0.1 and lb 0.1 enter as 1/10 exactly, not as the binary float.
    f = kelly_fraction(0.1, ask_c=50, validated_size=4, n=4, buffer_c=1, lam=0.1,
                       max_fraction=1.0)  # fmt: skip
    assert f == Fraction(1, 10) * Fraction(1, 10) / Fraction(189, 4)
    assert lb_net_at(0.1, ask_c=50, validated_size=4, n=4) == Fraction(1, 10)


# ── ruling 4: a two-event bracket cluster ──────────────────────────────────────


def test_two_event_bracket_cluster_keys_each_leg_on_its_own_event() -> None:
    out = size_cluster("day", [Leg(WX_C, 50, 100), Leg(WX_A, 50, 100)], lb_net_c=5.0,
                       lb_test=BOOT, validated_size=2, bankroll_c=7976, buffer_c=1,
                       lam=0.25, max_fraction=1.0, kind="bracket")  # fmt: skip
    assert {x.contract_id: str(x.event) for x in out.legs} == {
        WX_A: "KXHIGHCHI-26OCT23", WX_C: "KXHIGHNY-26OCT23"}  # fmt: skip
    assert _sized(out) == {WX_A: 2, WX_C: 2} and out.cost_c == 212
