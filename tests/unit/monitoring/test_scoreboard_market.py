"""Unit tests for the quoted-grid market-vs-model comparator.

The safety contract under test, property by property:

- ``raw_cumulative_rps`` AGREES EXACTLY with the normalized scorer on their common
  domain (Sigma p == 1). This is a claim the module docstring makes to justify keeping
  the (M-1) denominator; an unverified claim in a comment is how a reviewer gets
  misled, so it is pinned here.
- It does NOT renormalize, and the k=M-1 term IS included — the two properties that
  make it different from ``ranked_probability_score``. Both are tested by constructing
  a vector where the normalizing version would give a different answer.
- The mass gate reads MARKET mass, never MODEL mass (eligibility must not be a
  function of the thing under test).
- Every rejected ladder is COUNTED under a reason. Silence is never an outcome.
- The CI clusters on event, so snapshots of one event cannot inflate the sample.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime

import numpy as np
import pytest

from sibyl.monitoring.scoreboard_market import (
    DROP_BAD_MODEL_PROBS,
    DROP_MARKET_MASS_LOW,
    DROP_NO_UNIQUE_WINNER,
    DROP_NOT_CONTIGUOUS,
    DROP_OUTCOME_OUTSIDE_WINDOW,
    DROP_TOO_FEW_QUOTES,
    MARKET_METRIC_KIND,
    QuotedLadder,
    build_quoted_ladders,
    compare_to_market,
    conditional_rps,
    coverage_brier,
    raw_cumulative_rps,
)
from sibyl.monitoring.scoreboard_metrics import ranked_probability_score

TS = datetime(2026, 8, 3, 12, 0, tzinfo=UTC)


# ── raw_cumulative_rps ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "probs",
    [
        [0.1, 0.2, 0.4, 0.2, 0.1],
        [0.25, 0.25, 0.25, 0.25],
        [0.8, 0.1, 0.1],
        [0.0, 1.0, 0.0],
    ],
)
@pytest.mark.parametrize("idx", [0, 1, 2])
def test_agrees_with_normalized_scorer_when_mass_is_one(probs, idx):
    """THE COMPATIBILITY CLAIM. The module keeps the (M-1) denominator specifically so
    that a window summing to 1 scores identically to the standard normalized RPS —
    which is what makes it safe to read the two side by side. If this ever diverges,
    the docstring is lying and cross-reading the scoreboards is unsound."""
    assert abs(sum(probs) - 1.0) < 1e-12  # precondition of the claim
    raw = raw_cumulative_rps(probs, idx)
    norm = ranked_probability_score(np.asarray(probs), idx)
    assert raw is not None and norm is not None
    assert raw == pytest.approx(norm, abs=1e-12)


def test_perfect_forecast_scores_zero():
    assert raw_cumulative_rps([0.0, 1.0, 0.0], 1) == pytest.approx(0.0)


def test_does_not_renormalize_a_leaking_forecast():
    """A window holding only 60% of its mass must score WORSE than the same shape
    holding 100%. The normalizing scorer cannot see the difference — it rescales both
    to the identical vector — which is precisely the defect this module avoids."""
    leaky = [0.06, 0.48, 0.06]  # same shape, 60% of the mass
    full = [0.10, 0.80, 0.10]
    raw_leaky = raw_cumulative_rps(leaky, 1)
    raw_full = raw_cumulative_rps(full, 1)

    # PIN THE VALUES, do not merely assert an inequality. A bare `raw_leaky >
    # raw_full` survives a renormalizing mutation: normalizing [0.06,0.48,0.06] by
    # 0.6 lands on 0.0999999999999999… rather than exactly 0.1, so the two scores
    # differ by ~1e-17 of floating-point dust and the inequality holds for a reason
    # that has nothing to do with the property. Caught by mutation testing.
    #   leaky: cdf=[.06,.54,.60] vs obs=[0,1,1] -> (.0036+.2116+.16)/2 = 0.1876
    #   full:  cdf=[.10,.90,1.0] vs obs=[0,1,1] -> (.01+.01+0)/2      = 0.0100
    assert raw_leaky == pytest.approx(0.1876)
    assert raw_full == pytest.approx(0.0100)
    assert raw_leaky > raw_full * 10, "leaking mass must be penalised substantially"

    # And confirm the normalized scorer really is blind to it, so this test is
    # guarding a REAL difference rather than restating the same computation.
    n_leaky = ranked_probability_score(np.asarray(leaky), 1)
    n_full = ranked_probability_score(np.asarray(full), 1)
    assert n_leaky == pytest.approx(n_full), "precondition: normalized scorer is blind"


def test_final_term_is_included():
    """The k=M-1 term prices mass leakage. Recompute the score WITHOUT it and assert
    the two differ — if they agreed, the term would be doing nothing and the module's
    central claim would be false."""
    probs = [0.2, 0.3, 0.2]  # sums to 0.7 — leaks 0.3
    idx = 1
    with_final = raw_cumulative_rps(probs, idx)

    p = np.asarray(probs, dtype=float)
    cdf_pred, m = np.cumsum(p), p.size
    cdf_obs = (np.arange(m) >= idx).astype(float)
    without_final = float(np.sum((cdf_pred[:-1] - cdf_obs[:-1]) ** 2) / (m - 1))

    assert with_final is not None
    assert with_final != pytest.approx(without_final)
    assert with_final > without_final


def test_excess_mass_from_vig_is_also_penalised():
    """228 of 722 live ladders carry market mass > 1.0 from bid/ask vig. That is a
    real deviation and must cost something, in the same direction as a shortfall."""
    over = [0.10, 0.85, 0.15]  # sums to 1.10
    exact = [0.10, 0.80, 0.10]
    r_over, r_exact = raw_cumulative_rps(over, 1), raw_cumulative_rps(exact, 1)
    assert r_over is not None and r_exact is not None
    assert r_over > r_exact


@pytest.mark.parametrize(
    ("probs", "idx"),
    [([0.5], 0), ([0.5, 0.5], -1), ([0.5, 0.5], 2), ([float("nan"), 0.5], 0)],
)
def test_degenerate_inputs_return_none_never_a_number(probs, idx):
    assert raw_cumulative_rps(probs, idx) is None


# ── ladder construction ─────────────────────────────────────────────────────────


def _row(cid, *, floor, prob, bid=None, ask=None, outcome=False, strike_type="between", **kw):
    r = {
        "event_ticker": kw.get("event_ticker", "KXBTC-26AUG0312"),
        "model_id": kw.get("model_id", "crypto_v16b"),
        "model_version": kw.get("model_version", 0),
        "predicted_at": kw.get("predicted_at", TS),
        "contract_id": cid,
        "floor_strike": floor,
        "cap_strike": None if floor is None else floor + 100,
        "strike_type": strike_type,
        "predicted_prob": prob,
        "quote_bid_cents": bid,
        "quote_ask_cents": ask,
        "outcome": outcome,
    }
    r.update({k: v for k, v in kw.items() if k in r})
    return r


def _five_bracket_ladder():
    """5 brackets; middle 3 quoted and contiguous; winner is the middle one.

    Returns fresh dicts every call — the tests mutate them in place to construct
    each rejection case, so sharing state between them would couple the tests.
    """
    return [
        _row("B1", floor=None, prob=0.05, strike_type="less"),
        _row("B2", floor=100, prob=0.15, bid=14, ask=16),
        _row("B3", floor=200, prob=0.55, bid=54, ask=56, outcome=True),
        _row("B4", floor=300, prob=0.20, bid=19, ask=21),
        _row("B5", floor=400, prob=0.05, strike_type="greater"),
    ]


def test_builds_a_ladder_and_cuts_the_quoted_window():
    ladders, drops = build_quoted_ladders(_five_bracket_ladder())
    assert drops == Counter()
    assert len(ladders) == 1
    lad = ladders[0]
    assert lad.contract_ids == ("B2", "B3", "B4")
    assert lad.model_probs == pytest.approx((0.15, 0.55, 0.20))
    assert lad.market_probs == pytest.approx((0.15, 0.55, 0.20))
    assert lad.realized_idx == 1  # winner is index 1 WITHIN the window, not 2
    assert lad.n_full_brackets == 5


def test_ordering_puts_less_tail_first_and_greater_tail_last():
    """A permuted input must produce the same window. If the sort disagreed with the
    ordering that located the winner, realized_idx would point at the wrong bracket
    and every score would be silently wrong."""
    rows = _five_bracket_ladder()
    shuffled = [rows[3], rows[0], rows[4], rows[2], rows[1]]
    ladders, _ = build_quoted_ladders(shuffled)
    assert ladders[0].contract_ids == ("B2", "B3", "B4")
    assert ladders[0].realized_idx == 1


def test_non_contiguous_quotes_are_dropped_and_counted():
    rows = _five_bracket_ladder()
    rows[3]["quote_bid_cents"] = rows[3]["quote_ask_cents"] = None  # hole at B4
    rows[4] = _row("B5", floor=400, prob=0.05, bid=4, ask=6, strike_type="greater")
    ladders, drops = build_quoted_ladders(rows)
    assert ladders == []
    assert drops[DROP_NOT_CONTIGUOUS] == 1


def test_too_few_quotes_dropped_and_counted():
    rows = _five_bracket_ladder()
    rows[1]["quote_bid_cents"] = rows[1]["quote_ask_cents"] = None
    ladders, drops = build_quoted_ladders(rows)
    assert ladders == []
    assert drops[DROP_TOO_FEW_QUOTES] == 1


def test_mass_gate_reads_MARKET_mass_not_model_mass():
    """Load-bearing: gating on model mass would let a model move its own probabilities
    to enter or leave the sample. A thin market with a confident model must DROP; a
    fat market with a thin model must SURVIVE."""
    thin_market = _five_bracket_ladder()
    for r, (b, a) in zip(thin_market[1:4], [(4, 6), (9, 11), (4, 6)], strict=True):
        r["quote_bid_cents"], r["quote_ask_cents"] = b, a  # market mass 0.20
    ladders, drops = build_quoted_ladders(thin_market)
    assert ladders == [] and drops[DROP_MARKET_MASS_LOW] == 1

    thin_model = _five_bracket_ladder()
    for r in thin_model[1:4]:
        r["predicted_prob"] = 0.01  # model mass 0.03, market untouched at 0.90
    ladders, drops = build_quoted_ladders(thin_model)
    assert len(ladders) == 1, "model mass must NOT affect eligibility"
    assert ladders[0].model_mass == pytest.approx(0.03)


def test_outcome_outside_the_window_is_RETAINED_for_coverage():
    """THE SELECTION-BIAS FIX. An outside-window outcome is an OBSERVATION, not a
    rejection: it is exactly the case where the market failed to quote the winning
    region. Dropping it (the pre-2026-08-05 behaviour) deleted the model's wins
    whenever the model correctly moved mass to an unquoted tail, while keeping every
    case where the model is penalised for lower window mass — biasing the delta toward
    the market. It must be kept, with realized_idx=None, and scored in COVERAGE."""
    rows = _five_bracket_ladder()
    rows[2]["outcome"] = False
    rows[4]["outcome"] = True  # winner is the greater-tail, outside the quoted window
    ladders, drops = build_quoted_ladders(rows)

    assert len(ladders) == 1, "outside-window ladders must be RETAINED"
    lad = ladders[0]
    assert lad.realized_idx is None
    assert lad.outcome_in_window is False
    # Still counted, so the conditioning rate stays visible.
    assert drops[DROP_OUTCOME_OUTSIDE_WINDOW] == 1
    # SHAPE is undefined here; COVERAGE is defined and is the whole point.
    assert lad.model_shape_rps is None and lad.shape_delta is None
    assert lad.model_coverage_brier is not None
    assert lad.market_coverage_brier is not None


def test_market_is_penalised_when_it_failed_to_quote_the_winner():
    """The market claims 0.90 of mass in a window the outcome missed, so it eats a
    0.81 Brier. A model that claimed less in that window is CORRECT and must win the
    coverage term — the exact case the old drop erased."""
    rows = _five_bracket_ladder()
    rows[2]["outcome"] = False
    rows[4]["outcome"] = True  # outcome outside the quoted window
    for r in rows[1:4]:
        r["predicted_prob"] = 0.10  # model says only 0.30 in-window: it hedged, rightly
    lad = build_quoted_ladders(rows)[0][0]

    assert lad.market_mass == pytest.approx(0.90)
    assert lad.model_mass == pytest.approx(0.30)
    assert lad.market_coverage_brier == pytest.approx(0.81)  # (0.90 - 0)^2
    assert lad.model_coverage_brier == pytest.approx(0.09)  # (0.30 - 0)^2
    assert lad.coverage_delta is not None and lad.coverage_delta > 0, (
        "model correctly hedged an unquoted tail -> must WIN coverage"
    )


def test_coverage_brier_rewards_confidence_when_the_outcome_IS_in_window():
    """The mirror case, so the coverage term is not just anti-confidence: claiming
    0.99 in a window the outcome hits must beat claiming 0.30."""
    assert coverage_brier(0.99, True) == pytest.approx(0.0001)
    assert coverage_brier(0.30, True) == pytest.approx(0.49)
    assert coverage_brier(0.99, False) == pytest.approx(0.9801)
    assert coverage_brier(0.30, False) == pytest.approx(0.09)


def test_conditional_rps_normalizes_so_shape_is_scale_free():
    """SHAPE must judge only the distribution's shape. Two windows with identical
    shape but different totals must score identically — the mass difference is the
    COVERAGE term's business, and double-counting it here is what made the old
    single-number metric improper."""
    same_shape_thin = [0.06, 0.48, 0.06]
    same_shape_full = [0.10, 0.80, 0.10]
    a = conditional_rps(same_shape_thin, 1)
    b = conditional_rps(same_shape_full, 1)
    assert a is not None and b is not None
    assert a == pytest.approx(b)


@pytest.mark.parametrize("n_winners", [0, 2])
def test_ladder_without_exactly_one_winner_is_dropped(n_winners):
    rows = _five_bracket_ladder()
    rows[2]["outcome"] = n_winners > 0
    if n_winners == 2:
        rows[3]["outcome"] = True
    ladders, drops = build_quoted_ladders(rows)
    assert ladders == []
    assert drops[DROP_NO_UNIQUE_WINNER] == 1


def test_two_models_on_one_event_are_two_ladders_not_one_merged():
    """THE BUG THAT STARTED THIS. Grouping by event_ticker ALONE merges every model's
    rows for an event into one pseudo-ladder — which then shows TWO winners on a
    partition where exactly one bracket can settle. That is what produced the
    winners-per-event mode of 5 and the refuted '22% winner-quoted' statistic. The key
    must include model identity."""
    rows = _five_bracket_ladder()
    for r in _five_bracket_ladder():
        r["model_id"] = "crypto_20260704_1900"
        rows.append(r)
    ladders, drops = build_quoted_ladders(rows)
    assert drops == Counter(), f"nothing should be dropped, got {drops}"
    assert len(ladders) == 2
    assert {lad.model_id for lad in ladders} == {"crypto_v16b", "crypto_20260704_1900"}
    for lad in ladders:
        assert lad.realized_idx == 1


def test_two_snapshots_of_one_event_are_two_ladders():
    """Same model, same event, different tick — 2.4 of these per event live. They are
    separate forecasts and must be separate ladders (the CI clustering, not the
    grouping, is what stops them being counted as independent evidence)."""
    later = datetime(2026, 8, 3, 12, 30, tzinfo=UTC)
    rows = _five_bracket_ladder()
    for r in _five_bracket_ladder():
        r["predicted_at"] = later
        rows.append(r)
    ladders, drops = build_quoted_ladders(rows)
    assert drops == Counter()
    assert len(ladders) == 2
    assert {lad.predicted_at for lad in ladders} == {TS, later}
    assert len({lad.event_ticker for lad in ladders}) == 1


def test_dead_quote_with_zero_ask_is_not_a_quote():
    """A 0/0 row has the columns populated but no tradable market. Counting it as
    'the market says 0%' would let dead brackets vote in the mass gate."""
    rows = _five_bracket_ladder()
    rows[1]["quote_bid_cents"], rows[1]["quote_ask_cents"] = 0, 0
    ladders, drops = build_quoted_ladders(rows)
    assert ladders == []
    assert drops[DROP_TOO_FEW_QUOTES] == 1


def test_non_finite_model_prob_is_dropped_not_scored():
    rows = _five_bracket_ladder()
    rows[2]["predicted_prob"] = float("nan")
    ladders, drops = build_quoted_ladders(rows)
    assert ladders == []
    assert drops[DROP_BAD_MODEL_PROBS] == 1


# ── aggregation ─────────────────────────────────────────────────────────────────


def _ladder(event, *, model=(0.1, 0.8, 0.1), market=(0.2, 0.6, 0.2), idx=1, at=TS):
    return QuotedLadder(
        event_ticker=event,
        model_id="crypto_v16b",
        model_version=0,
        predicted_at=at,
        contract_ids=("A", "B", "C"),
        model_probs=model,
        market_probs=market,
        realized_idx=idx,
        n_full_brackets=128,
    )


def test_positive_delta_means_the_model_beat_the_market():
    lad = _ladder("E1")  # model concentrates on the winner harder than the market
    assert lad.model_shape_rps is not None and lad.market_shape_rps is not None
    assert lad.model_shape_rps < lad.market_shape_rps
    assert lad.shape_delta is not None and lad.shape_delta > 0

    res = compare_to_market(
        [lad], Counter(), model_id="crypto_v16b", model_version=0, min_events=1, min_days=1
    )
    assert res.metric_kind == MARKET_METRIC_KIND
    assert res.higher_is_better is True
    assert res.shape_delta is not None and res.shape_delta > 0


def test_effective_sample_size_is_events_not_ladders():
    """THE CLUSTERING CONSTRAINT. Live data has ~2.4 snapshots per event, all sharing
    one outcome. n_events must reflect distinct events; counting ladders would
    overstate power by the snapshot multiple."""
    ladders = [_ladder("E1"), _ladder("E1"), _ladder("E1"), _ladder("E2")]
    res = compare_to_market(
        ladders, Counter(), model_id="crypto_v16b", model_version=0, min_events=1
    )
    assert res.n_ladders == 4
    assert res.n_events == 2


def test_verdict_is_insufficient_below_the_event_floor():
    res = compare_to_market(
        [_ladder("E1"), _ladder("E2")],
        Counter(),
        model_id="crypto_v16b",
        model_version=0,
        min_events=100,
    )
    assert res.sufficient is False
    assert res.low_sample is True


def test_plenty_of_events_inside_one_short_regime_is_STILL_insufficient():
    """THE CONJUNCTIVE GATE. The first live cohort had 148 events — over any
    event-count floor — but they sat inside FOUR DAYS, sharing one volatility regime,
    one liquidity regime and one direction. An event-only floor stamps sufficient=True
    on that, which is a verdict the data cannot support. Days must gate independently.
    Unanimous panel finding 2026-08-05."""
    one_regime = [_ladder(f"E{i}", at=TS) for i in range(200)]
    res = compare_to_market(
        one_regime, Counter(), model_id="m", model_version=0, min_events=100, min_days=14
    )
    assert res.n_events == 200 >= res.min_events, "event floor is cleared"
    assert res.n_days == 1
    assert res.sufficient is False, "…but one day of regime coverage is not a verdict"
    assert res.low_sample is True


def test_sufficient_requires_both_floors_cleared():
    spread = [
        _ladder(f"E{i}", at=datetime(2026, 8, 1 + (i % 20), 12, tzinfo=UTC)) for i in range(200)
    ]
    res = compare_to_market(
        spread, Counter(), model_id="m", model_version=0, min_events=100, min_days=14
    )
    assert res.n_events == 200 and res.n_days == 20
    assert res.sufficient is True


def test_clustered_ci_is_wider_than_pretending_snapshots_are_independent():
    """The whole point of clustering: 20 snapshots of 2 events must NOT produce the
    tight interval that 20 independent events would. Same deltas, different grouping."""
    alternating = [0.02, 0.30]
    clustered = [
        _ladder(f"E{i % 2}", model=(0.1, 0.8, 0.1), market=(0.1, 0.8 - alternating[i % 2], 0.1))
        for i in range(20)
    ]
    independent = [
        _ladder(f"E{i}", model=(0.1, 0.8, 0.1), market=(0.1, 0.8 - alternating[i % 2], 0.1))
        for i in range(20)
    ]
    c = compare_to_market(
        clustered, Counter(), model_id="m", model_version=0, min_events=1, min_days=1
    )
    i = compare_to_market(
        independent, Counter(), model_id="m", model_version=0, min_events=1, min_days=1
    )
    assert c.n_events == 2 and i.n_events == 20
    assert c.shape_delta == pytest.approx(i.shape_delta)  # identical point estimate
    c_width = (c.shape_ci_high or 0) - (c.shape_ci_low or 0)
    i_width = (i.shape_ci_high or 0) - (i.shape_ci_low or 0)
    assert c_width > i_width, "clustering must widen the interval, not narrow it"


def test_loader_passes_since_and_min_quoted_and_reads_full_ladders():
    """The loader must bind BOTH parameters and must NOT filter dead quotes in the
    OUTER read — the outer query has to return every bracket so the strike ordering
    and the winner's absolute position survive. Filtering outside the CTE would
    renumber the ladder and misplace realized_idx, which is silent and total."""

    class _FakeDB:
        def __init__(self):
            self.calls = []

        def fetch_all_dicts(self, query, params=None):
            self.calls.append((query, params))
            return []

    from sibyl.monitoring.scoreboard_market import load_quoted_rows

    db = _FakeDB()
    since = datetime(2026, 8, 2, tzinfo=UTC)
    load_quoted_rows(db, since=since, min_quoted=5)

    (query, params) = db.calls[0]
    assert params == (since, 5)
    # The liveness predicate belongs to the CTE that selects LADDERS, and must not
    # appear in the outer SELECT that re-reads their brackets.
    cte, outer = query.split("SELECT l.event_ticker", 1)
    assert "quote_ask_cents > 0" in cte
    assert "quote_ask_cents > 0" not in outer
    assert "floor_strike NULLS FIRST" in outer, "ordering must be explicit in SQL"


def test_empty_input_reports_insufficient_with_reason_never_a_number():
    res = compare_to_market([], Counter({DROP_TOO_FEW_QUOTES: 7}), model_id="m", model_version=0)
    assert res.coverage_delta is None
    assert res.shape_delta is None
    assert res.sufficient is False
    assert res.drops == {DROP_TOO_FEW_QUOTES: 7}
    assert res.notes["reason"] == "no scoreable ladders"
