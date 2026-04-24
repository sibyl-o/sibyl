"""Tests for :class:`sibyl.learning.feature_validator.FeatureValidator`."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.learning.feature_validator import FeatureValidator, ValidationReport


@pytest.fixture
def rng() -> np.random.Generator:
    return np.random.default_rng(42)


# ---------------------------------------------------------------------------
# check_variance
# ---------------------------------------------------------------------------


def test_variance_rejects_constant_series() -> None:
    v = FeatureValidator(min_std=1e-6)
    series = pd.Series([1.0] * 100)
    assert v.check_variance(series) is False


def test_variance_accepts_normal_series(rng: np.random.Generator) -> None:
    v = FeatureValidator(min_std=1e-6)
    series = pd.Series(rng.normal(0, 1, size=200))
    assert v.check_variance(series) is True


# ---------------------------------------------------------------------------
# check_distribution_stability
# ---------------------------------------------------------------------------


def test_stability_passes_for_stationary(rng: np.random.Generator) -> None:
    v = FeatureValidator(max_ks_stat=0.3)
    # Draw from a single distribution — windows should be statistically
    # indistinguishable.
    series = pd.Series(rng.normal(0, 1, size=400))
    assert v.check_distribution_stability(series, window_days=90) is True


def test_stability_rejects_regime_shift(rng: np.random.Generator) -> None:
    v = FeatureValidator(max_ks_stat=0.3)
    # Hard regime shift: first half ~N(0,1), second half ~N(5,1).
    first = rng.normal(0, 1, size=200)
    second = rng.normal(5, 1, size=200)
    series = pd.Series(np.concatenate([first, second]))
    assert v.check_distribution_stability(series, window_days=150) is False


# ---------------------------------------------------------------------------
# check_lookahead
# ---------------------------------------------------------------------------


def test_lookahead_accepts_contemporaneous_feature(rng: np.random.Generator) -> None:
    v = FeatureValidator(lookahead_window=3, lookahead_margin=0.20)
    n = 400
    target = rng.normal(0, 1, size=n)
    # Feature equals target + noise at the same timestep (no leakage).
    feature = target + rng.normal(0, 0.5, size=n)
    df = pd.DataFrame({"target": target, "feat": feature})
    assert v.check_lookahead(df, "target", "feat") is True


def test_lookahead_rejects_future_leakage(rng: np.random.Generator) -> None:
    v = FeatureValidator(lookahead_window=3, lookahead_margin=0.20)
    n = 400
    target = rng.normal(0, 1, size=n)
    # Construct a feature that only correlates with the target AFTER a
    # forward shift. feature[t] = target[t-1] + noise, so feature[t]
    # has weak contemporaneous correlation with target[t], but
    # feature[t+1] = target[t] (+noise) correlates strongly. This is
    # the textbook look-ahead trap: check_lookahead() computes
    # corr(feature.shift(-k), target) and should see k=1 beat k=0.
    shifted = np.concatenate([[rng.normal()], target[:-1]])
    feature = shifted + rng.normal(0, 0.2, size=n)
    df = pd.DataFrame({"target": target, "feat": feature})
    assert v.check_lookahead(df, "target", "feat") is False


def test_lookahead_handles_uncorrelated_feature(rng: np.random.Generator) -> None:
    v = FeatureValidator(lookahead_window=3)
    n = 200
    df = pd.DataFrame(
        {"target": rng.normal(0, 1, size=n), "feat": rng.normal(0, 1, size=n)},
    )
    # Uncorrelated feature: the check abstains (returns True).
    assert v.check_lookahead(df, "target", "feat") is True


# ---------------------------------------------------------------------------
# validate_all
# ---------------------------------------------------------------------------


def test_validate_all_passes_good_feature(rng: np.random.Generator) -> None:
    v = FeatureValidator()
    n = 400
    target = rng.normal(0, 1, size=n)
    feature = target + rng.normal(0, 0.5, size=n)
    df = pd.DataFrame({"target": target, "feat": feature})
    report = v.validate_all(df, "target", "feat")
    assert isinstance(report, ValidationReport)
    assert report.passed is True
    assert report.reasons == []
    assert all(report.checks.values())


def test_validate_all_fails_constant_feature() -> None:
    v = FeatureValidator()
    df = pd.DataFrame({"target": np.arange(100, dtype=float), "feat": [1.0] * 100})
    report = v.validate_all(df, "target", "feat")
    assert report.passed is False
    assert report.checks["variance"] is False
    assert any("variance" in r for r in report.reasons)


def test_validate_all_missing_feature_column_fails() -> None:
    v = FeatureValidator()
    df = pd.DataFrame({"target": np.arange(50, dtype=float)})
    report = v.validate_all(df, "target", "missing_feat")
    assert report.passed is False
    assert any("missing_feat" in r for r in report.reasons)
