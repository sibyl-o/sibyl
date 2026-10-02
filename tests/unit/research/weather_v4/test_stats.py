"""The falsifier's statistics, against hand-computed values (FALSIFIER_PREREG rev 3 §3-§6)."""

from __future__ import annotations

import math

import pytest

from sibyl.research.weather_v4 import stats as st

E = [70.5, 72.5, 74.5, 76.5, 78.5]
Q = [0.05, 0.10, 0.30, 0.35, 0.15, 0.05]


def _row(
    day="2026-05-05",
    w=3,
    a=0.0,
    n=0.0,
    floor=None,
    tenths=True,
    excluded=None,
    bids=None,
    asks=None,
):
    legs = [
        {
            "result": "yes" if i == w else "no",
            "bid": (bids or [None] * 6)[i],
            "ask": (asks or [None] * 6)[i],
        }
        for i in range(6)
    ]
    return {"event": f"EV-{day}-{w}-{a}", "day": day, "legs": legs, "q": Q, "edges": E, "A": a,
            "N": n, "floor_f": floor, "floor_tenths": tenths, "excluded": excluded}  # fmt: skip


def test_mu_and_the_date_cluster_se_by_hand() -> None:
    # Two dates: gains (0.02, 0.04) and (0.0,): N=3, mu=0.02; S=(0.06, 0.0), n=(2, 1).
    mu, se = st.mu_se([0.06, 0.0], [2, 1])
    assert mu == pytest.approx(0.02)
    # SE^2 = 2/1 * ((0.06 - 0.04)^2 + (0 - 0.02)^2) / 9 = 2 * 0.0008 / 9
    assert se == pytest.approx(math.sqrt(2 * 0.0008 / 9))


def test_the_seed_is_the_first_eight_bytes_big_endian() -> None:
    assert st.seed_from_sha256("0102030405060708" + "ff" * 24) == 0x0102030405060708


def test_the_bootstrap_is_deterministic_for_a_seed_and_moves_with_it() -> None:
    # Non-periodic gains: a periodic fixture lets two seeds land on the same tied quantile.
    g = st.Gains(
        {f"2026-08-{d:02d}": [0.01 * math.sin(d), 0.005 * math.cos(3 * d)] for d in range(1, 21)}
    )
    a = st.bootstrap_lb(g, seed=42, reps=500)
    assert a == st.bootstrap_lb(g, seed=42, reps=500)
    assert a["lb"] != st.bootstrap_lb(g, seed=43, reps=500)["lb"]
    assert (a["dates"], a["events"]) == (20, 40) and a["lb"] < a["mu"]


@pytest.mark.parametrize(
    ("p", "bid", "ask", "y", "pnl"),
    [
        # P&L in integer CENTICENTS. fee(20) = ceil(7*20*80/100) = 112 cc = 1.12c
        (0.30, 10, 20, 1, 10_000 - 2_000 - 112),  # 30 - 20 - 1.12 = 8.88 >= 1: buy YES; wins
        (0.30, 10, 20, 0, -2_000 - 112),  # the same trade, losing
        # NO at 70: fee(70) = ceil(7*70*30/100) = 147 cc; 30 - 5 - 1.47 = 23.53 >= 1; wins
        (0.05, 30, 40, 0, 10_000 - 7_000 - 147),
        (0.30, None, 20, 1, 7_888),  # no bid: YES still trades
        (0.30, 25, None, 1, None),  # no ask, and NO does not qualify (25 - 30 < 1)
        (0.30, 30, 30, 1, None),  # locked: skipped
        (0.30, 25, 28, 1, None),  # fee(28) = 142 cc: 30 - 28 - 1.42 = 0.58 < 1: no trade
    ],
)
def test_the_cost_check_trade_rule(p, bid, ask, y, pnl) -> None:
    got = st.trade_pnl(p, bid, ask, y)
    assert got == pnl and (got is None or isinstance(got, int))


@pytest.mark.parametrize(
    ("price", "centicents"),
    [(7, 46), (50, 175), (1, 7), (99, 7), (93, 46), (20, 112), (0, 0), (100, 0)],
)
def test_the_fee_rounds_up_to_a_centicent(price, centicents) -> None:
    """Kalshi Fee Schedule (July 7, 2026): round up(0.07 x C x P x (1-P)) "such that the fee +
    positionCost is rounded to a centicent" ($0.0001), NOT to the next cent."""
    assert st.fee_centicents(price) == centicents


def test_the_cheap_tail_fee_is_not_a_whole_cent() -> None:
    # 0.46c at 7c: a 7c YES at p = 0.085 nets 8.5 - 7 - 0.46 = 1.04 >= 1 (a whole cent would
    # make it 0.5 and block it); at p = 0.08 it nets 0.54 and does not trade.
    assert st.trade_pnl(0.085, None, 7, 0) == -746
    assert st.trade_pnl(0.08, None, 7, 0) is None


def test_member_verdicts_and_the_sample_floor() -> None:
    ok = {"passes": True}
    bad = {"passes": False}
    assert (
        st.member_verdict({"lb": 0.001, "mu": 0.010, "dates": 59, "events": 1100}, ok) == "GO-BUILD"
    )
    assert (
        st.member_verdict({"lb": 0.001, "mu": 0.0099, "dates": 59, "events": 1100}, ok)
        == "GO-MEASURE"
    )
    assert (
        st.member_verdict({"lb": 0.001, "mu": 0.02, "dates": 59, "events": 1100}, bad)
        == "GO-MEASURE"
    )
    assert st.member_verdict({"lb": 0.0, "mu": 0.02, "dates": 59, "events": 1100}, ok) == "NO-GO"
    assert st.decision({"M1": "NO-GO", "M2": "GO-BUILD"}, 59, 1100) == "GO-BUILD"
    assert st.decision({"M1": "GO-MEASURE", "M2": "NO-GO"}, 59, 1100) == "GO-MEASURE"
    assert (
        st.decision({"M1": "GO-BUILD", "M2": "GO-BUILD"}, 29, 1100) == "NO-GO (insufficient sample)"
    )
    assert (
        st.decision({"M1": "GO-BUILD", "M2": "GO-BUILD"}, 59, 299) == "NO-GO (insufficient sample)"
    )


def test_the_era_boundary() -> None:
    assert st.era_of("2026-08-13") == "N" and st.era_of("2026-08-14") == "T"


def test_labels_must_be_unique() -> None:
    two = _row()
    two["legs"][0]["result"] = "yes"
    assert st.winner(two) is None and st.winner(_row(w=2)) == 2


def test_a_fit_with_no_signal_ties_to_zero() -> None:
    rows = [_row(day=f"2026-05-{d:02d}", w=d % 6) for d in range(5, 15)]  # A = N = 0
    beta, brier = st.fit_beta(rows)
    assert beta == (0.0, 0.0)


def test_a_warm_anomaly_that_predicts_a_warmer_outcome_fits_a_positive_beta() -> None:
    rows = [_row(day=f"2026-05-{d:02d}", w=4, a=2.0, n=0.0) for d in range(5, 15)]
    beta, _ = st.fit_beta(rows)
    assert beta[0] > 0 and beta[1] == 0.0  # N carries nothing: its smallest |beta| wins


def test_m2_has_no_forecast_when_no_mass_survives() -> None:
    """§3: M2 applies M1's truncation; nothing surviving means excluded and counted, never M1."""
    r = _row(a=1.0, floor=100.0)  # every cell but the top tail dead
    assert st.m2(r, (-1.5, 0.0)) is not None  # s = -1.5 leaves the top tail some mass
    assert st.m2({**r, "A": 10.0}, (-1.5, 0.0)) is None  # s = -15 empties it
    assert st.m1(r) is not None  # M1 is unaffected


def _empty_at_cold_shifts() -> dict:
    # A = 10 with the top tail alone alive: s = 10*b1 <= -3 (b1 <= -0.3) empties it.
    return {**_row(day="2026-05-20", w=5, a=10.0, floor=100.0), "event": "EV-EMPTY"}


def test_the_fit_objective_excludes_zero_mass_events_per_beta_and_counts_them() -> None:
    normal = [_row(day=f"2026-05-{d:02d}", w=3) for d in range(5, 10)]
    data = st._labelled([*normal, _empty_at_cold_shifts()])
    mean, excluded = st.mean_brier(data, (-1.5, 0.0))
    assert excluded == 1
    assert mean == pytest.approx(st.mean_brier(st._labelled(normal), (-1.5, 0.0))[0])
    assert st.mean_brier(data, (0.0, 0.0))[1] == 0  # at s = 0 it survives
    ge = st.grid_exclusions([*normal, _empty_at_cold_shifts()])
    assert ge["events"] == ["EV-EMPTY"] and ge["betas"] == 25 * 61  # b1 in -1.5..-0.3


def test_the_fit_compares_the_unrounded_brier(monkeypatch) -> None:
    """A 1e-15 difference decides; the tie order applies only on exact equality."""

    def fake(rows, beta):
        if beta == (0.0, 0.0):
            return 0.1 + 1e-15, 0
        if beta == (0.05, 0.0):
            return 0.1, 0
        return 1.0, 0

    monkeypatch.setattr(st, "mean_brier", fake)
    assert st.fit_beta([_row()])[0] == (0.05, 0.0)  # rounding to 12 places would pick (0, 0)


def test_m2s_gains_and_cost_check_exclude_and_count_zero_mass_events_and_m1_keeps_them() -> None:
    rows = [_row(day="2026-05-21", w=3), _empty_at_cold_shifts()]
    g2 = st.gains(rows, "M2", (-1.5, 0.0))
    g1 = st.gains(rows, "M1", (-1.5, 0.0))
    assert (g2.n, g2.excluded) == (1, 1) and (g1.n, g1.excluded) == (2, 0)
    assert st.cost_check(rows, "M2", (-1.5, 0.0))["events"] == 1
    assert st.cost_check(rows, "M1", (-1.5, 0.0))["events"] == 2


def test_an_exact_break_even_fails_the_cost_check(monkeypatch) -> None:
    """-92.52 + 97.86 - 5.34 is +3.55e-15 in float cents; in centicents it is exactly 0."""
    pnls = iter([-9252, 9786, -534])
    monkeypatch.setattr(st, "trade_pnl", lambda p, bid, ask, y: next(pnls, None))
    out = st.cost_check([_row(day="2026-08-01", w=0)], "M1", (0.0, 0.0))
    assert (
        out["trades"] == 3 and out["pnl_centicents"] == 0 and isinstance(out["pnl_centicents"], int)
    )
    assert out["passes"] is False
    assert -92.52 + 97.86 - 5.34 > 0  # the float residue the integer path avoids


def test_an_empty_sample_has_no_statistic_and_a_clean_verdict() -> None:
    assert st.bootstrap_lb(st.Gains({}), seed=1, reps=10) is None
    assert st.member_verdict(None, {"passes": False}) == "NO-GO"
    assert st.member_reason(None, {"passes": False}) == "insufficient sample (no eligible events)"


def test_member_reasons_follow_section_6() -> None:
    ok, bad = {"passes": True}, {"passes": False}
    assert (
        st.member_reason({"lb": 0.0, "mu": 0.02, "dates": 59, "events": 1100}, ok)
        == "gain criterion unmet (LB <= 0)"
    )
    assert (
        st.member_reason({"lb": 0.001, "mu": 0.005, "dates": 59, "events": 1100}, ok)
        == "gain criterion unmet (mu < Delta_min)"
    )
    assert (
        st.member_reason({"lb": 0.001, "mu": 0.02, "dates": 59, "events": 1100}, bad)
        == "cost check failed"
    )
    assert st.member_reason({"lb": 0.001, "mu": 0.02, "dates": 59, "events": 1100}, ok) is None


def test_the_sample_floor_is_per_member() -> None:
    ok = {"passes": True}
    small = {"lb": 0.01, "mu": 0.02, "dates": 29, "events": 1100}
    few = {"lb": 0.01, "mu": 0.02, "dates": 59, "events": 299}
    assert st.member_verdict(small, ok) == "NO-GO" and st.member_verdict(few, ok) == "NO-GO"
    assert st.member_reason(small, ok) == "insufficient sample (29 dates, 1100 events)"
    assert st.member_reason(few, ok) == "insufficient sample (59 dates, 299 events)"
    assert st.member_verdict({**small, "dates": 30, "events": 300}, ok) == "GO-BUILD"
