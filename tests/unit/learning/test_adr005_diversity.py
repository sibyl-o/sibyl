"""v1.2 — ADR-005 §5 diversity precondition (fail-closed prediction-decorrelation)."""

from __future__ import annotations

from sibyl.learning.adr005_gate import evaluate_adr005_preconditions


def _ok_count():
    return 5


def _ok_settlement():
    return (200, 5)


def test_correlated_cohort_fails_diversity():
    """5 experts but near-identical predictions → §5 HOLDS (the masquerade)."""
    res = evaluate_adr005_preconditions(
        dl_expert_count_fn=_ok_count,
        settlement_stats_fn=_ok_settlement,
        diversity_fn=lambda: (False, 0.987, 5),
    )
    assert res.passed is False
    assert res.reason == "insufficient_diversity"
    assert res.detail["diversity_mean_corr"] == 0.987
    assert res.detail["diversity_experts"] == 5


def test_diverse_cohort_passes():
    res = evaluate_adr005_preconditions(
        dl_expert_count_fn=_ok_count,
        settlement_stats_fn=_ok_settlement,
        diversity_fn=lambda: (True, 0.42, 5),
    )
    assert res.passed is True
    assert res.reason is None


def test_insufficient_diversity_data_fail_closed():
    """Insufficient overlap (mean None) → treated as NOT diverse → gate holds."""
    res = evaluate_adr005_preconditions(
        dl_expert_count_fn=_ok_count,
        settlement_stats_fn=_ok_settlement,
        diversity_fn=lambda: (False, None, 2),
    )
    assert res.passed is False
    assert res.reason == "insufficient_diversity"


def test_count_fails_before_diversity_is_evaluated():
    called = {"div": False}

    def _div():
        called["div"] = True
        return (True, 0.4, 5)

    res = evaluate_adr005_preconditions(
        dl_expert_count_fn=lambda: 3,  # < 5
        settlement_stats_fn=_ok_settlement,
        diversity_fn=_div,
    )
    assert res.reason == "insufficient_dl_experts"
    assert called["div"] is False  # diversity not evaluated when count fails (lazy)


def test_diversity_checked_before_settlement():
    """A non-diverse cohort fails on diversity even if settlement is also short
    (diversity precedes the settlement check)."""
    res = evaluate_adr005_preconditions(
        dl_expert_count_fn=_ok_count,
        settlement_stats_fn=lambda: (0, 0),  # settlement also insufficient
        diversity_fn=lambda: (False, 0.99, 5),
    )
    assert res.reason == "insufficient_diversity"


def test_default_diversity_fn_fail_closed_without_data():
    """No diversity_fn injected → default cohort_diversity_ok runs; with no
    dl_expert models / no validator_outcomes it fail-closes → §5 HOLDS."""
    res = evaluate_adr005_preconditions(
        dl_expert_count_fn=_ok_count,
        settlement_stats_fn=_ok_settlement,
    )
    assert res.passed is False
    assert res.reason == "insufficient_diversity"
