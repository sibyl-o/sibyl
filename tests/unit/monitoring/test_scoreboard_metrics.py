"""Unit tests for the promoted shared scoreboard metric primitives (ADR-021 PR-2).

Covers log-loss, reliability bins, the config-driven bootstrap CIs, the binary
rank IC, and — critically — that the NFL ``CalibrationBenchmark`` still produces
byte-identical results after delegating to these promoted helpers (the "promote,
don't fork" guarantee).
"""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.monitoring.scoreboard_metrics import (
    PARTITION_SUM_TOL,
    bootstrap_brier_ci,
    bootstrap_rank_ic_ci,
    brier_score,
    expected_calibration_error,
    log_loss,
    partition_sum_coherent,
    rank_ic,
    reliability_diagram_data,
)

# ── log_loss ───────────────────────────────────────────────────────────────


def test_log_loss_perfect_and_clip():
    # Confident-and-correct 0/1 → small finite loss (clipped, no inf).
    ll = log_loss(np.array([1.0, 0.0]), np.array([1.0, 0.0]))
    assert np.isfinite(ll)
    assert ll < 1e-5


def test_log_loss_empty_is_zero():
    assert log_loss(np.array([]), np.array([])) == 0.0


def test_log_loss_random_higher_than_good():
    rng = np.random.RandomState(0)
    outcomes = rng.randint(0, 2, size=200).astype(float)
    good = outcomes * 0.9 + (1 - outcomes) * 0.1
    rand = np.full(200, 0.5)
    assert log_loss(outcomes, good) < log_loss(outcomes, rand)


# ── reliability bins ────────────────────────────────────────────────────────


def test_reliability_bins_known():
    preds = np.array([0.05, 0.15, 0.55, 0.95])
    outs = np.array([0.0, 0.0, 1.0, 1.0])
    bins = reliability_diagram_data(outs, preds, n_bins=10)
    assert len(bins) == 4
    assert all(count == 1 for _, _, count in bins)


def test_reliability_last_bin_closed_on_right():
    # A prediction of exactly 1.0 must land in the final bin, not be dropped.
    bins = reliability_diagram_data(np.array([1.0]), np.array([1.0]), n_bins=10)
    assert len(bins) == 1
    assert bins[0][2] == 1


# ── bootstrap CIs ───────────────────────────────────────────────────────────


def test_bootstrap_brier_ci_brackets_point_estimate():
    rng = np.random.RandomState(42)
    outcomes = rng.randint(0, 2, size=300).astype(float)
    preds = rng.uniform(0, 1, size=300)
    point = brier_score(outcomes, preds)
    lo, hi = bootstrap_brier_ci(outcomes, preds, bootstrap_n=2000)
    assert lo <= point <= hi


def test_bootstrap_brier_ci_empty_is_zero_width():
    assert bootstrap_brier_ci(np.array([]), np.array([])) == (0.0, 0.0)


def test_bootstrap_is_seed_reproducible():
    rng = np.random.RandomState(7)
    outcomes = rng.randint(0, 2, size=120).astype(float)
    preds = rng.uniform(0, 1, size=120)
    a = bootstrap_brier_ci(outcomes, preds, bootstrap_n=500, seed=11)
    b = bootstrap_brier_ci(outcomes, preds, bootstrap_n=500, seed=11)
    c = bootstrap_brier_ci(outcomes, preds, bootstrap_n=500, seed=99)
    assert a == b  # deterministic
    assert a != c  # seed actually matters


# ── rank IC (binary signal IC) ──────────────────────────────────────────────


def test_rank_ic_monotone_is_high():
    # Probabilities perfectly rank-order the outcomes → IC close to its max.
    probs = np.array([0.1, 0.2, 0.3, 0.6, 0.7, 0.8])
    outs = np.array([0.0, 0.0, 0.0, 1.0, 1.0, 1.0])
    ic = rank_ic(probs, outs)
    assert ic is not None
    assert ic > 0.8


def test_rank_ic_inverted_is_negative():
    probs = np.array([0.8, 0.7, 0.6, 0.3, 0.2, 0.1])
    outs = np.array([0.0, 0.0, 0.0, 1.0, 1.0, 1.0])
    ic = rank_ic(probs, outs)
    assert ic is not None
    assert ic < -0.8


def test_rank_ic_degenerate_none():
    assert rank_ic(np.array([0.5]), np.array([1.0])) is None  # n<2
    assert rank_ic(np.array([0.5, 0.5]), np.array([1.0, 0.0])) is None  # prob all-tied
    assert rank_ic(np.array([0.3, 0.7]), np.array([1.0, 1.0])) is None  # outcome all-tied


def test_rank_ic_length_mismatch_raises():
    with pytest.raises(ValueError, match="length mismatch"):
        rank_ic(np.array([0.1, 0.2]), np.array([1.0]))


def test_bootstrap_rank_ic_ci_brackets_positive_ic():
    rng = np.random.RandomState(3)
    n = 200
    outs = rng.randint(0, 2, size=n).astype(float)
    # A skillful forecaster: prob correlated with outcome.
    probs = np.clip(outs * 0.6 + rng.uniform(0, 0.4, size=n), 0, 1)
    point = rank_ic(probs, outs)
    lo, hi = bootstrap_rank_ic_ci(probs, outs, bootstrap_n=500)
    assert point is not None
    assert lo is not None and hi is not None
    assert lo <= point <= hi
    assert lo > 0  # a genuinely skillful model's IC CI clears zero


# ── delegation equivalence: CalibrationBenchmark unchanged ──────────────────


def test_calibration_benchmark_delegation_byte_identical():
    """The NFL CalibrationBenchmark must produce identical bootstrap/reliability
    output after delegating to the promoted helpers."""
    from sibyl.domains.nfl.calibration_benchmark import BenchmarkConfig, CalibrationBenchmark

    rng = np.random.RandomState(42)
    outcomes = rng.randint(0, 2, size=200).astype(float)
    preds = rng.uniform(0, 1, size=200)
    bench = CalibrationBenchmark(BenchmarkConfig(bootstrap_n=500))

    # bootstrap_brier(predictions, outcomes) delegates to bootstrap_brier_ci(
    #   outcomes, predictions, seed=42, ...).
    assert bench.bootstrap_brier(preds, outcomes) == bootstrap_brier_ci(
        outcomes, preds, bootstrap_n=500, seed=42, confidence=0.95
    )
    # reliability + log-loss delegate too.
    assert bench.reliability_diagram_data(preds, outcomes) == reliability_diagram_data(
        outcomes, preds, n_bins=10
    )
    assert bench._compute_log_loss(preds, outcomes) == log_loss(outcomes, preds)
    # ECE wrapper still matches the shared metric.
    assert bench._compute_ece(preds, outcomes) == expected_calibration_error(
        outcomes, preds, n_bins=10
    )


# ── partition_sum_coherent (P0b Σp firewall) ─────────────────────────────────


def test_partition_sum_coherent_in_band():
    # A valid partition sums to ~1 (exactly one bracket settles YES).
    assert partition_sum_coherent(np.array([0.2, 0.5, 0.3]))
    # Within tolerance both sides.
    assert partition_sum_coherent(np.array([0.5, 0.5 + PARTITION_SUM_TOL / 2]))
    assert partition_sum_coherent(np.array([0.5, 0.5 - PARTITION_SUM_TOL / 2]))


def test_partition_sum_coherent_rejects_over_and_under():
    # The live crypto defect: an un-normalized partition (Σp=1.55) is NOT coherent
    # — scoring it would renormalize a distribution the model never emitted.
    assert not partition_sum_coherent(np.array([0.85, 0.4, 0.3]))  # Σ=1.55 over
    assert not partition_sum_coherent(np.array([0.05, 0.05, 0.05]))  # Σ=0.15 under


def test_partition_sum_coherent_degenerate():
    assert not partition_sum_coherent(np.array([1.0]))  # <2 brackets, no ordinal info
    assert not partition_sum_coherent(np.array([0.0, 0.0]))  # Σ=0, non-positive
    assert not partition_sum_coherent(np.array([np.nan, 0.5]))  # non-finite
    assert not partition_sum_coherent(np.array([]))  # empty


def test_partition_sum_coherent_tol_is_tight():
    # The pre-registered tolerance is a "valid partition" band, not a loose one:
    # a 10%-off partition must be rejected (it would empty the honest gate today —
    # that empty result is the signal the crypto model needs normalization).
    assert PARTITION_SUM_TOL <= 0.01
    assert not partition_sum_coherent(np.array([0.6, 0.5]))  # Σ=1.10, 10% off
