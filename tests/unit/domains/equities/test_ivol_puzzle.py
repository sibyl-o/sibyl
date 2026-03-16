"""Tests for idiosyncratic volatility puzzle calculator."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.domains.equities.ivol_puzzle import IVOLCalculator, IVOLConfig, IVOLSignal


# ---------------------------------------------------------------------------
# TestConfig
# ---------------------------------------------------------------------------
class TestConfig:
    def test_defaults(self):
        cfg = IVOLConfig()
        assert cfg.lookback_days == 252
        assert cfg.min_observations == 60
        assert cfg.annualization_factor == 252.0
        assert cfg.risk_free_rate == 0.0

    def test_custom_values(self):
        cfg = IVOLConfig(
            lookback_days=126,
            min_observations=30,
            annualization_factor=252.0,
            risk_free_rate=0.0002,
        )
        assert cfg.lookback_days == 126
        assert cfg.min_observations == 30
        assert cfg.risk_free_rate == pytest.approx(0.0002)

    def test_frozen(self):
        cfg = IVOLConfig()
        with pytest.raises(AttributeError):
            cfg.lookback_days = 100


# ---------------------------------------------------------------------------
# TestSignal
# ---------------------------------------------------------------------------
class TestSignal:
    def test_creation(self):
        sig = IVOLSignal(
            ivol=0.25,
            ivol_rank=0.8,
            capm_alpha=0.0001,
            capm_beta=1.2,
            r_squared=0.45,
            residual_std=0.015,
            ivol_z=1.5,
        )
        assert sig.ivol == 0.25
        assert sig.capm_beta == 1.2

    def test_mutable(self):
        sig = IVOLSignal(
            ivol=0.25,
            ivol_rank=0.8,
            capm_alpha=0.0,
            capm_beta=1.0,
            r_squared=0.5,
            residual_std=0.01,
            ivol_z=0.0,
        )
        sig.ivol_rank = 0.3
        assert sig.ivol_rank == 0.3


# ---------------------------------------------------------------------------
# TestCompute
# ---------------------------------------------------------------------------
class TestCompute:
    def test_basic_regression(self):
        """Stock with beta~1 should produce a valid IVOL."""
        rng = np.random.default_rng(42)
        n = 252
        mkt = rng.normal(0.0005, 0.01, n)
        stock = 1.0 * mkt + rng.normal(0, 0.005, n)

        calc = IVOLCalculator()
        sig = calc.compute(stock, mkt)

        assert np.isfinite(sig.ivol)
        assert sig.ivol > 0
        assert sig.capm_beta == pytest.approx(1.0, abs=0.15)
        assert 0.0 <= sig.r_squared <= 1.0
        assert np.isnan(sig.ivol_rank)  # no cross-section
        assert sig.ivol_z == 0.0  # no history

    def test_known_beta(self):
        """Perfect linear relationship: beta should be exact, IVOL near zero."""
        rng = np.random.default_rng(7)
        n = 100
        mkt = rng.normal(0.001, 0.01, n)
        stock = 0.0005 + 1.5 * mkt  # alpha=0.0005, beta=1.5, no noise

        calc = IVOLCalculator(IVOLConfig(min_observations=10))
        sig = calc.compute(stock, mkt)

        assert sig.capm_beta == pytest.approx(1.5, abs=0.01)
        assert sig.r_squared == pytest.approx(1.0, abs=0.01)
        assert sig.ivol < 0.01  # near-zero idiosyncratic vol

    def test_known_alpha(self):
        """Stock with known positive alpha."""
        rng = np.random.default_rng(99)
        n = 200
        mkt = rng.normal(0.0, 0.01, n)
        alpha_daily = 0.001
        stock = alpha_daily + 1.0 * mkt + rng.normal(0, 0.002, n)

        calc = IVOLCalculator(IVOLConfig(min_observations=10))
        sig = calc.compute(stock, mkt)

        assert sig.capm_alpha == pytest.approx(alpha_daily, abs=0.0005)

    def test_high_ivol(self):
        """Stock with large idiosyncratic noise has high IVOL."""
        rng = np.random.default_rng(11)
        n = 252
        mkt = rng.normal(0.0005, 0.01, n)
        stock = 1.0 * mkt + rng.normal(0, 0.05, n)  # 5x noise vs market

        calc = IVOLCalculator()
        sig = calc.compute(stock, mkt)

        assert sig.ivol > 0.5  # annualized ~79%

    def test_low_ivol(self):
        """Stock that closely tracks market has low IVOL."""
        rng = np.random.default_rng(22)
        n = 252
        mkt = rng.normal(0.0005, 0.01, n)
        stock = 1.0 * mkt + rng.normal(0, 0.0005, n)  # tiny noise

        calc = IVOLCalculator()
        sig = calc.compute(stock, mkt)

        assert sig.ivol < 0.05

    def test_minimum_observations(self):
        """Exactly min_observations should work; fewer should return NaN."""
        rng = np.random.default_rng(33)
        cfg = IVOLConfig(min_observations=60, lookback_days=252)

        mkt_60 = rng.normal(0, 0.01, 60)
        stock_60 = mkt_60 + rng.normal(0, 0.005, 60)
        calc = IVOLCalculator(cfg)
        sig = calc.compute(stock_60, mkt_60)
        assert np.isfinite(sig.ivol)

        mkt_59 = rng.normal(0, 0.01, 59)
        stock_59 = mkt_59 + rng.normal(0, 0.005, 59)
        sig_short = calc.compute(stock_59, mkt_59)
        assert np.isnan(sig_short.ivol)


# ---------------------------------------------------------------------------
# TestOLSRegression
# ---------------------------------------------------------------------------
class TestOLSRegression:
    def test_perfect_fit_r2_one(self):
        """Deterministic relationship: R^2 should be ~1.0."""
        x = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
        y = 0.5 + 2.0 * x  # perfect linear

        calc = IVOLCalculator(IVOLConfig(min_observations=2))
        alpha, beta, residuals, r2 = calc._ols_regression(y, x)

        assert beta == pytest.approx(2.0, abs=1e-10)
        assert alpha == pytest.approx(0.5, abs=1e-10)
        assert r2 == pytest.approx(1.0, abs=1e-10)
        assert np.allclose(residuals, 0.0, atol=1e-10)

    def test_random_data_r2_bounded(self):
        """Random data should give 0 <= R^2 <= 1."""
        rng = np.random.default_rng(55)
        x = rng.normal(0, 1, 100)
        y = rng.normal(0, 1, 100)

        calc = IVOLCalculator()
        _, _, _, r2 = calc._ols_regression(y, x)

        assert 0.0 <= r2 <= 1.0

    def test_constant_x_returns_zero_beta(self):
        """Constant market returns -> beta=0."""
        x = np.ones(100) * 0.001
        y = np.random.default_rng(77).normal(0.002, 0.01, 100)

        calc = IVOLCalculator()
        alpha, beta, _, r2 = calc._ols_regression(y, x)

        assert beta == 0.0
        assert r2 == 0.0


# ---------------------------------------------------------------------------
# TestCrossSection
# ---------------------------------------------------------------------------
class TestCrossSection:
    def test_multiple_stocks_ranked(self):
        """Multiple stocks should receive valid ranks in [0, 1]."""
        rng = np.random.default_rng(44)
        n = 100
        mkt = rng.normal(0, 0.01, n)

        returns_dict = {
            "LOW_VOL": mkt + rng.normal(0, 0.001, n),
            "MID_VOL": mkt + rng.normal(0, 0.01, n),
            "HIGH_VOL": mkt + rng.normal(0, 0.05, n),
        }

        calc = IVOLCalculator(IVOLConfig(min_observations=10))
        signals = calc.compute_cross_section(returns_dict, mkt)

        assert len(signals) == 3
        assert signals["LOW_VOL"].ivol_rank < signals["HIGH_VOL"].ivol_rank
        for sig in signals.values():
            assert 0.0 <= sig.ivol_rank <= 1.0

    def test_single_stock_rank_half(self):
        """Single valid stock gets rank 0.5."""
        rng = np.random.default_rng(66)
        n = 100
        mkt = rng.normal(0, 0.01, n)
        stock = mkt + rng.normal(0, 0.005, n)

        calc = IVOLCalculator(IVOLConfig(min_observations=10))
        signals = calc.compute_cross_section({"AAPL": stock}, mkt)

        assert signals["AAPL"].ivol_rank == 0.5

    def test_rank_ordering(self):
        """Rank 0 = lowest IVOL, rank 1 = highest IVOL."""
        rng = np.random.default_rng(88)
        n = 200
        mkt = rng.normal(0, 0.01, n)

        returns_dict = {f"S{i}": mkt + rng.normal(0, 0.002 * (i + 1), n) for i in range(5)}

        calc = IVOLCalculator(IVOLConfig(min_observations=10))
        signals = calc.compute_cross_section(returns_dict, mkt)

        ranks = [signals[f"S{i}"].ivol_rank for i in range(5)]
        # Ranks should be monotonically increasing (more noise = higher rank)
        for i in range(len(ranks) - 1):
            assert ranks[i] < ranks[i + 1]


# ---------------------------------------------------------------------------
# TestExtractFeatures
# ---------------------------------------------------------------------------
class TestExtractFeatures:
    def test_correct_keys(self):
        """Feature dict should have all expected keys."""
        rng = np.random.default_rng(10)
        n = 100
        mkt = rng.normal(0, 0.01, n)
        stock = mkt + rng.normal(0, 0.005, n)

        calc = IVOLCalculator(IVOLConfig(min_observations=10))
        feats = calc.extract_features(stock, mkt)

        expected_keys = {
            "ivol",
            "ivol_rank",
            "capm_alpha",
            "capm_beta",
            "r_squared",
            "residual_std",
            "ivol_z",
        }
        assert set(feats.keys()) == expected_keys

    def test_z_score_with_history(self):
        """Historical IVOLs should produce a non-zero z-score."""
        rng = np.random.default_rng(20)
        n = 100
        mkt = rng.normal(0, 0.01, n)
        stock = mkt + rng.normal(0, 0.02, n)

        # Simulate historical IVOLs lower than current -> positive z
        historical = np.array([0.10, 0.12, 0.11, 0.13, 0.09, 0.10])

        calc = IVOLCalculator(IVOLConfig(min_observations=10))
        feats = calc.extract_features(stock, mkt, historical_ivols=historical)

        assert feats["ivol_z"] != 0.0
        assert np.isfinite(feats["ivol_z"])

    def test_no_history_z_zero(self):
        """Without historical IVOLs, z-score should be 0."""
        rng = np.random.default_rng(30)
        n = 100
        mkt = rng.normal(0, 0.01, n)
        stock = mkt + rng.normal(0, 0.005, n)

        calc = IVOLCalculator(IVOLConfig(min_observations=10))
        feats = calc.extract_features(stock, mkt)

        assert feats["ivol_z"] == 0.0


# ---------------------------------------------------------------------------
# TestEdgeCases
# ---------------------------------------------------------------------------
class TestEdgeCases:
    def test_too_few_observations(self):
        """Fewer than min_observations returns all-NaN signal."""
        mkt = np.array([0.01, 0.02, 0.03])
        stock = np.array([0.02, 0.01, 0.04])

        calc = IVOLCalculator(IVOLConfig(min_observations=60))
        sig = calc.compute(stock, mkt)

        assert np.isnan(sig.ivol)
        assert np.isnan(sig.capm_beta)
        assert np.isnan(sig.r_squared)

    def test_constant_stock_returns(self):
        """Constant stock returns -> zero IVOL, zero alpha."""
        n = 100
        mkt = np.random.default_rng(50).normal(0, 0.01, n)
        stock = np.zeros(n)

        calc = IVOLCalculator(IVOLConfig(min_observations=10))
        sig = calc.compute(stock, mkt)

        assert np.isfinite(sig.ivol)
        assert sig.r_squared >= 0.0

    def test_mismatched_arrays(self):
        """Different length arrays return NaN signal."""
        mkt = np.random.default_rng(60).normal(0, 0.01, 100)
        stock = np.random.default_rng(61).normal(0, 0.01, 80)

        calc = IVOLCalculator(IVOLConfig(min_observations=10))
        sig = calc.compute(stock, mkt)

        assert np.isnan(sig.ivol)
        assert np.isnan(sig.capm_beta)

    def test_empty_arrays(self):
        """Empty inputs return NaN signal."""
        calc = IVOLCalculator()
        sig = calc.compute(np.array([]), np.array([]))
        assert np.isnan(sig.ivol)

    def test_single_observation(self):
        """Single observation is below min -> NaN."""
        calc = IVOLCalculator()
        sig = calc.compute(np.array([0.01]), np.array([0.02]))
        assert np.isnan(sig.ivol)
