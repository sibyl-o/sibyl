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
    return {"day": day, "legs": legs, "q": Q, "edges": E, "A": a, "N": n, "floor_f": floor,
            "floor_tenths": tenths, "excluded": excluded}  # fmt: skip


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
        # fee(20) = ceil(7*20*80/100) = 112 centicents = 1.12c
        (0.30, 10, 20, 1, 100 - 20 - 1.12),  # 30 - 20 - 1.12 = 8.88 >= 1: buy YES at 20; wins
        (0.30, 10, 20, 0, -20 - 1.12),  # the same trade, losing
        # NO at 70: fee(70) = ceil(7*70*30/100) = 147 cc; 30 - 5 - 1.47 = 23.53 >= 1; wins
        (0.05, 30, 40, 0, 100 - 70 - 1.47),
        (0.30, None, 20, 1, 78.88),  # no bid: YES still trades
        (0.30, 25, None, 1, None),  # no ask, and NO does not qualify (25 - 30 < 1)
        (0.30, 30, 30, 1, None),  # locked: skipped
        (0.30, 25, 28, 1, None),  # fee(28) = 142 cc: 30 - 28 - 1.42 = 0.58 < 1: no trade
    ],
)
def test_the_cost_check_trade_rule(p, bid, ask, y, pnl) -> None:
    got = st.trade_pnl(p, bid, ask, y)
    assert got == (None if pnl is None else pytest.approx(pnl))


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
    assert st.trade_pnl(0.085, None, 7, 0) == pytest.approx(-7.46)
    assert st.trade_pnl(0.08, None, 7, 0) is None


def test_member_verdicts_and_the_sample_floor() -> None:
    ok = {"passes": True}
    bad = {"passes": False}
    assert st.member_verdict({"lb": 0.001, "mu": 0.010}, ok) == "GO-BUILD"
    assert st.member_verdict({"lb": 0.001, "mu": 0.0099}, ok) == "GO-MEASURE"
    assert st.member_verdict({"lb": 0.001, "mu": 0.02}, bad) == "GO-MEASURE"
    assert st.member_verdict({"lb": 0.0, "mu": 0.02}, ok) == "NO-GO"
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


def test_m2_falls_back_to_m1_when_no_mass_survives() -> None:
    r = _row(a=1.0, floor=100.0)  # every cell but the top tail dead; a big cold shift empties it
    p, fell_back = st.m2(r, (-1.5, 0.0))
    assert p is not None
    p, fell_back = st.m2({**r, "A": 10.0}, (-1.5, 0.0))
    assert fell_back is True and p == st.m1(r)
