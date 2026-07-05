"""Statistical core of the equities backtest promotion gate (ADR-021 flywheel).

Pins the C1-correct significance (block-bootstrap lower bound on the Δ-IC series, not
a permutation that cancels the incumbent), the overlapping-fold effective-sample
accounting (short equities history forces overlap), and campaign-wide BH-FDR.
"""

from __future__ import annotations

import pandas as pd

from sibyl.research.backtest_gate import (
    DEFAULT_BRIER_DELTA_MARGIN,
    DEFAULT_IC_DELTA_MARGIN,
    benjamini_hochberg,
    effective_n_folds,
    evaluate_delta_brier,
    evaluate_delta_ic,
    select_overlapping_folds,
)


def test_folds_anchor_and_step_back():
    folds = select_overlapping_folds(
        as_of_end="2026-07-01", n_folds=6, horizon_days=252, step_days=63
    )
    assert len(folds) == 6
    # latest fold = as_of_end - (horizon + 7) so the forward return is realized
    assert folds[0] == (pd.Timestamp("2026-07-01") - pd.Timedelta(days=259)).date().isoformat()
    # strictly decreasing, stepping back 63d
    gaps = [
        (pd.Timestamp(folds[i]) - pd.Timestamp(folds[i + 1])).days for i in range(len(folds) - 1)
    ]
    assert all(g == 63 for g in gaps)


def test_effective_folds_penalizes_overlap():
    # non-overlapping (step == horizon): each fold is an independent observation
    assert effective_n_folds(6, step_days=252, horizon_days=252) == 6.0
    # heavy overlap (step << horizon): far fewer independent observations than 6
    n_eff = effective_n_folds(6, step_days=63, horizon_days=252)
    assert 1.0 < n_eff < 3.0  # 1 + 5*(63/252) = 2.25
    # a single fold is 1 (or 0) independent obs, never inflated
    assert effective_n_folds(1, step_days=63, horizon_days=252) == 1.0


def test_strong_consistent_delta_passes():
    # every fold beats the incumbent by ~0.05 (> 0.02 margin) with low variance
    verdict = evaluate_delta_ic([0.05, 0.048, 0.052, 0.049, 0.051, 0.05], step_days=63)
    assert verdict.point_pass is True
    assert verdict.ci_low is not None and verdict.ci_low > DEFAULT_IC_DELTA_MARGIN
    assert verdict.p_value is not None and verdict.p_value < 0.05


def test_zero_delta_is_held():
    # challenger ties the incumbent → must NOT promote
    verdict = evaluate_delta_ic([0.0, 0.01, -0.01, 0.005, -0.005, 0.0], step_days=63)
    assert verdict.point_pass is False
    assert verdict.ci_low is not None and verdict.ci_low <= DEFAULT_IC_DELTA_MARGIN
    assert verdict.p_value is not None and verdict.p_value > 0.1


def test_high_variance_mean_above_margin_is_still_rejected():
    """The decisive case: the MEAN Δ-IC clears the 0.02 margin, but the per-fold
    dispersion is so large that the lower confidence bound does not — a lucky-looking
    challenger that is not reliably better must be HELD, not promoted. This is exactly
    what a bare `mean_delta_ic > 0.02` point check (the naive gate) gets wrong."""
    noisy = [0.30, -0.24, 0.28, -0.22, 0.26, -0.20]  # mean ≈ +0.03 > margin, huge spread
    verdict = evaluate_delta_ic(noisy, step_days=63)
    assert verdict.mean_delta_ic is not None and verdict.mean_delta_ic > DEFAULT_IC_DELTA_MARGIN
    assert verdict.point_pass is False  # CI lower bound is far below the margin
    assert verdict.ci_low is not None and verdict.ci_low < DEFAULT_IC_DELTA_MARGIN


def test_insufficient_folds_fails_closed():
    verdict = evaluate_delta_ic([0.05, 0.05], step_days=63, min_folds=4)
    assert verdict.point_pass is False
    assert "insufficient_folds" in verdict.reason
    assert verdict.ci_low is None


def test_none_folds_are_dropped_not_counted():
    # failed folds (None) must not count toward n_folds nor the mean
    verdict = evaluate_delta_ic([0.05, None, 0.05, None, 0.05, 0.05, None], step_days=63)
    assert verdict.n_folds == 4  # only the 4 non-None folds


def test_benjamini_hochberg_controls_family():
    # one clearly-significant challenger + several nulls; BH must not pass the nulls
    pvals = {"real": 0.001, "n1": 0.40, "n2": 0.55, "n3": 0.70, "n4": 0.90}
    significant, qvals = benjamini_hochberg(pvals, q=0.10)
    assert significant == {"real"}
    assert qvals["real"] <= 0.10
    assert all(qvals[n] > 0.10 for n in ("n1", "n2", "n3", "n4"))


def test_benjamini_hochberg_all_null_promotes_none():
    pvals = {f"c{i}": 0.2 + 0.1 * i for i in range(6)}  # all weak
    significant, _ = benjamini_hochberg(pvals, q=0.10)
    assert significant == set()


def test_delta_brier_passes_when_challenger_beats_naive_by_margin():
    deltas = [0.03, 0.028, 0.031, 0.029, 0.032]
    v = evaluate_delta_brier(deltas, min_folds=4)
    assert v.point_pass is True
    assert v.ci_low > DEFAULT_BRIER_DELTA_MARGIN


def test_delta_brier_blocks_when_challenger_loses_to_naive():
    deltas = [-0.02, -0.015, -0.03, -0.01, -0.025]
    v = evaluate_delta_brier(deltas, min_folds=4)
    assert v.point_pass is False


def test_delta_brier_blocks_below_min_folds():
    v = evaluate_delta_brier([0.05, 0.05, 0.05], min_folds=4)
    assert v.point_pass is False
    assert "fold" in v.reason.lower()
