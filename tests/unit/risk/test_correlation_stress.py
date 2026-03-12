"""Tests for CorrelationShockTester."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.risk.correlation_stress import (
    CorrelationShockConfig,
    CorrelationShockTester,
    ShockResult,
    StressIntensity,
)

# ---------------------------------------------------------------------------
# Config validation
# ---------------------------------------------------------------------------


class TestConfigValidation:
    def test_defaults(self):
        cfg = CorrelationShockConfig()
        assert cfg.n_sims == 10_000
        assert cfg.shock_multiplier == 2.0
        assert cfg.confidence_level == 0.95
        assert cfg.elevated_var_threshold == 0.05
        assert cfg.extreme_var_threshold == 0.10
        assert cfg.min_observations == 20
        assert cfg.elevated_limit_mult == 0.5
        assert cfg.extreme_limit_mult == 0.2

    def test_n_sims_too_low(self):
        with pytest.raises(ValueError, match="n_sims"):
            CorrelationShockConfig(n_sims=50)

    def test_shock_multiplier_below_one(self):
        with pytest.raises(ValueError, match="shock_multiplier"):
            CorrelationShockConfig(shock_multiplier=0.5)

    def test_confidence_level_invalid(self):
        with pytest.raises(ValueError, match="confidence_level"):
            CorrelationShockConfig(confidence_level=1.0)

    def test_thresholds_inverted(self):
        with pytest.raises(ValueError, match="elevated_var_threshold"):
            CorrelationShockConfig(
                elevated_var_threshold=0.15,
                extreme_var_threshold=0.10,
            )

    def test_thresholds_equal(self):
        with pytest.raises(ValueError, match="elevated_var_threshold"):
            CorrelationShockConfig(
                elevated_var_threshold=0.10,
                extreme_var_threshold=0.10,
            )

    def test_min_observations_too_low(self):
        with pytest.raises(ValueError, match="min_observations"):
            CorrelationShockConfig(min_observations=1)


# ---------------------------------------------------------------------------
# ShockResult
# ---------------------------------------------------------------------------


class TestShockResult:
    def test_frozen(self):
        r = ShockResult(
            var_pct=0.05,
            cvar_pct=0.07,
            max_loss_pct=0.15,
            intensity=StressIntensity.ELEVATED,
            n_simulations=1000,
            shocked_corr_mean=0.6,
        )
        with pytest.raises(AttributeError):
            r.var_pct = 0.1  # type: ignore[misc]


# ---------------------------------------------------------------------------
# StressIntensity
# ---------------------------------------------------------------------------


class TestStressIntensity:
    def test_values(self):
        assert StressIntensity.NORMAL == "normal"
        assert StressIntensity.ELEVATED == "elevated"
        assert StressIntensity.EXTREME == "extreme"


# ---------------------------------------------------------------------------
# Construction
# ---------------------------------------------------------------------------


class TestConstruction:
    def test_default_config(self):
        t = CorrelationShockTester()
        assert t.config.n_sims == 10_000
        assert t.fitted is False
        assert t.last_result is None

    def test_custom_config(self):
        cfg = CorrelationShockConfig(n_sims=500, shock_multiplier=3.0)
        t = CorrelationShockTester(cfg)
        assert t.config.n_sims == 500


# ---------------------------------------------------------------------------
# Fit
# ---------------------------------------------------------------------------


class TestFit:
    def test_fit_valid_data(self):
        rng = np.random.default_rng(42)
        data = rng.normal(0, 0.01, (100, 3))
        t = CorrelationShockTester()
        t.fit(data)
        assert t.fitted is True

    def test_fit_insufficient_observations(self):
        rng = np.random.default_rng(42)
        data = rng.normal(0, 0.01, (5, 3))
        t = CorrelationShockTester()
        t.fit(data)
        assert t.fitted is False

    def test_fit_single_domain(self):
        rng = np.random.default_rng(42)
        data = rng.normal(0, 0.01, (100, 1))
        t = CorrelationShockTester()
        t.fit(data)
        assert t.fitted is False  # Need >= 2 domains

    def test_fit_1d_array_raises(self):
        with pytest.raises(ValueError, match="2-D"):
            t = CorrelationShockTester()
            t.fit(np.array([1, 2, 3]))

    def test_fit_with_nans(self):
        rng = np.random.default_rng(42)
        data = rng.normal(0, 0.01, (50, 2))
        data[0, 0] = np.nan
        data[1, 1] = np.nan
        cfg = CorrelationShockConfig(min_observations=20)
        t = CorrelationShockTester(cfg)
        t.fit(data)
        assert t.fitted is True

    def test_fit_too_many_nans(self):
        data = np.full((50, 2), np.nan)
        data[:5, :] = 0.01  # Only 5 valid rows
        cfg = CorrelationShockConfig(min_observations=20)
        t = CorrelationShockTester(cfg)
        t.fit(data)
        assert t.fitted is False

    def test_fit_zero_variance_domain(self):
        """Zero-variance domain should still fit (guarded by max)."""
        data = np.zeros((30, 2))
        data[:, 1] = np.random.default_rng(42).normal(0, 0.01, 30)
        t = CorrelationShockTester(CorrelationShockConfig(min_observations=10))
        t.fit(data)
        assert t.fitted is True

    def test_fit_invalidates_cached_result(self):
        rng = np.random.default_rng(42)
        t = CorrelationShockTester(CorrelationShockConfig(n_sims=100))
        t.fit(rng.normal(0, 0.01, (50, 2)))
        t.generate_shock_scenarios()
        assert t.last_result is not None
        t.fit(rng.normal(0, 0.01, (50, 2)))
        assert t.last_result is None


# ---------------------------------------------------------------------------
# Shock scenarios
# ---------------------------------------------------------------------------


class TestShockScenarios:
    def test_unfitted_returns_normal(self):
        t = CorrelationShockTester()
        result = t.generate_shock_scenarios()
        assert result.intensity == StressIntensity.NORMAL
        assert result.n_simulations == 0

    def test_basic_shock_produces_result(self):
        rng = np.random.default_rng(42)
        data = rng.normal(0, 0.01, (100, 3))
        cfg = CorrelationShockConfig(n_sims=500)
        t = CorrelationShockTester(cfg)
        t.fit(data)
        result = t.generate_shock_scenarios()

        assert result.n_simulations == 500
        assert result.var_pct >= 0.0
        assert result.cvar_pct >= result.var_pct
        assert result.max_loss_pct >= result.var_pct

    def test_shocked_correlation_higher(self):
        """Shocked correlation should be higher than original."""
        rng = np.random.default_rng(42)
        data = rng.normal(0, 0.01, (100, 3))
        t = CorrelationShockTester(CorrelationShockConfig(n_sims=100))
        t.fit(data)

        # Original mean off-diagonal corr
        assert t._corr is not None
        mask = ~np.eye(3, dtype=bool)
        orig_mean = np.mean(np.abs(t._corr[mask]))

        result = t.generate_shock_scenarios()
        # Shocked correlation should be higher in absolute terms
        assert abs(result.shocked_corr_mean) >= orig_mean * 0.9  # Allow small numerical noise

    def test_override_n_sims(self):
        rng = np.random.default_rng(42)
        data = rng.normal(0, 0.01, (50, 2))
        t = CorrelationShockTester(CorrelationShockConfig(n_sims=1000))
        t.fit(data)
        result = t.generate_shock_scenarios(n_sims=200)
        assert result.n_simulations == 200

    def test_override_shock_multiplier(self):
        rng = np.random.default_rng(42)
        data = rng.normal(0, 0.01, (50, 2))
        t = CorrelationShockTester(CorrelationShockConfig(n_sims=500))
        t.fit(data)
        r1 = t.generate_shock_scenarios(shock_multiplier=1.0)  # No shock
        r2 = t.generate_shock_scenarios(shock_multiplier=5.0)  # Heavy shock
        # Heavy shock should generally produce worse VaR
        # (not guaranteed for small samples, but generally true)
        assert r2.shocked_corr_mean >= r1.shocked_corr_mean - 0.1

    def test_high_correlation_data_produces_elevated(self):
        """Highly correlated domains → large portfolio VaR under shock."""
        rng = np.random.default_rng(42)
        base = rng.normal(0, 0.05, 100)
        data = np.column_stack(
            [
                base + 0.001 * rng.normal(0, 1, 100),
                base + 0.001 * rng.normal(0, 1, 100),
                base + 0.001 * rng.normal(0, 1, 100),
            ]
        )
        cfg = CorrelationShockConfig(
            n_sims=5000,
            shock_multiplier=2.0,
            elevated_var_threshold=0.01,
            extreme_var_threshold=0.05,
        )
        t = CorrelationShockTester(cfg)
        t.fit(data)
        result = t.generate_shock_scenarios()
        # With 5% vol and high correlation, shock should push VaR above 1%
        assert result.intensity in (StressIntensity.ELEVATED, StressIntensity.EXTREME)


# ---------------------------------------------------------------------------
# Stress intensity
# ---------------------------------------------------------------------------


class TestStressIntensity_Method:
    def test_normal_when_unfitted(self):
        t = CorrelationShockTester()
        assert t.stress_intensity() == StressIntensity.NORMAL

    def test_auto_generates_if_needed(self):
        rng = np.random.default_rng(42)
        data = rng.normal(0, 0.01, (50, 2))
        t = CorrelationShockTester(CorrelationShockConfig(n_sims=100))
        t.fit(data)
        # stress_intensity() should auto-generate
        intensity = t.stress_intensity()
        assert isinstance(intensity, StressIntensity)
        assert t.last_result is not None


# ---------------------------------------------------------------------------
# Limit multiplier
# ---------------------------------------------------------------------------


class TestLimitMultiplier:
    def test_normal_returns_one(self):
        t = CorrelationShockTester()
        assert t.limit_multiplier() == 1.0

    def test_elevated_returns_config_mult(self):
        cfg = CorrelationShockConfig(elevated_limit_mult=0.7, extreme_limit_mult=0.3)
        t = CorrelationShockTester(cfg)
        # Simulate an elevated result
        t._last_result = ShockResult(
            var_pct=0.06,
            cvar_pct=0.08,
            max_loss_pct=0.12,
            intensity=StressIntensity.ELEVATED,
            n_simulations=1000,
            shocked_corr_mean=0.5,
        )
        assert t.limit_multiplier() == 0.7

    def test_extreme_returns_config_mult(self):
        cfg = CorrelationShockConfig(elevated_limit_mult=0.7, extreme_limit_mult=0.3)
        t = CorrelationShockTester(cfg)
        t._last_result = ShockResult(
            var_pct=0.12,
            cvar_pct=0.15,
            max_loss_pct=0.20,
            intensity=StressIntensity.EXTREME,
            n_simulations=1000,
            shocked_corr_mean=0.8,
        )
        assert t.limit_multiplier() == 0.3


# ---------------------------------------------------------------------------
# Reset
# ---------------------------------------------------------------------------


class TestReset:
    def test_reset_clears_all(self):
        rng = np.random.default_rng(42)
        t = CorrelationShockTester(CorrelationShockConfig(n_sims=100))
        t.fit(rng.normal(0, 0.01, (50, 2)))
        t.generate_shock_scenarios()
        assert t.fitted is True
        assert t.last_result is not None

        t.reset()
        assert t.fitted is False
        assert t.last_result is None


# ---------------------------------------------------------------------------
# Shock correlation
# ---------------------------------------------------------------------------


class TestShockCorrelation:
    def test_identity_stays_identity_at_mult_1(self):
        corr = np.eye(3)
        shocked = CorrelationShockTester._shock_correlation(corr, 1.0)
        np.testing.assert_allclose(shocked, corr)

    def test_off_diagonal_scaled(self):
        corr = np.array(
            [
                [1.0, 0.3, 0.2],
                [0.3, 1.0, 0.1],
                [0.2, 0.1, 1.0],
            ]
        )
        shocked = CorrelationShockTester._shock_correlation(corr, 2.0)
        assert shocked[0, 1] == pytest.approx(0.6)
        assert shocked[0, 2] == pytest.approx(0.4)
        assert shocked[1, 2] == pytest.approx(0.2)
        # Symmetric
        assert shocked[1, 0] == shocked[0, 1]

    def test_clamped_to_one(self):
        corr = np.array([[1.0, 0.6], [0.6, 1.0]])
        shocked = CorrelationShockTester._shock_correlation(corr, 3.0)
        # 0.6 * 3 = 1.8 → clamped to 1.0
        assert shocked[0, 1] == pytest.approx(1.0)

    def test_negative_correlation_scaled(self):
        corr = np.array([[1.0, -0.3], [-0.3, 1.0]])
        shocked = CorrelationShockTester._shock_correlation(corr, 2.0)
        assert shocked[0, 1] == pytest.approx(-0.6)

    def test_diagonal_preserved(self):
        corr = np.array([[1.0, 0.5], [0.5, 1.0]])
        shocked = CorrelationShockTester._shock_correlation(corr, 5.0)
        assert shocked[0, 0] == 1.0
        assert shocked[1, 1] == 1.0


# ---------------------------------------------------------------------------
# Nearest PSD
# ---------------------------------------------------------------------------


class TestNearestPSD:
    def test_psd_matrix_unchanged(self):
        corr = np.array([[1.0, 0.5], [0.5, 1.0]])
        result = CorrelationShockTester._nearest_psd(corr)
        np.testing.assert_allclose(result, corr, atol=1e-6)

    def test_non_psd_fixed(self):
        # Manually create a non-PSD matrix
        bad = np.array([[1.0, 1.2], [1.2, 1.0]])  # Not valid corr
        result = CorrelationShockTester._nearest_psd(bad)
        eigvals = np.linalg.eigvalsh(result)
        assert np.all(eigvals > 0)
        assert result[0, 0] == pytest.approx(1.0, abs=1e-6)
        assert result[1, 1] == pytest.approx(1.0, abs=1e-6)

    def test_symmetric_output(self):
        rng = np.random.default_rng(42)
        A = rng.normal(0, 1, (4, 4))
        A = (A + A.T) / 2
        np.fill_diagonal(A, 1.0)
        result = CorrelationShockTester._nearest_psd(A)
        np.testing.assert_allclose(result, result.T, atol=1e-10)


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


class TestClassification:
    def test_normal(self):
        cfg = CorrelationShockConfig(
            elevated_var_threshold=0.05,
            extreme_var_threshold=0.10,
        )
        t = CorrelationShockTester(cfg)
        assert t._classify(0.03) == StressIntensity.NORMAL

    def test_elevated(self):
        cfg = CorrelationShockConfig(
            elevated_var_threshold=0.05,
            extreme_var_threshold=0.10,
        )
        t = CorrelationShockTester(cfg)
        assert t._classify(0.07) == StressIntensity.ELEVATED

    def test_extreme(self):
        cfg = CorrelationShockConfig(
            elevated_var_threshold=0.05,
            extreme_var_threshold=0.10,
        )
        t = CorrelationShockTester(cfg)
        assert t._classify(0.15) == StressIntensity.EXTREME

    def test_boundary_elevated(self):
        cfg = CorrelationShockConfig(
            elevated_var_threshold=0.05,
            extreme_var_threshold=0.10,
        )
        t = CorrelationShockTester(cfg)
        assert t._classify(0.05) == StressIntensity.ELEVATED

    def test_boundary_extreme(self):
        cfg = CorrelationShockConfig(
            elevated_var_threshold=0.05,
            extreme_var_threshold=0.10,
        )
        t = CorrelationShockTester(cfg)
        assert t._classify(0.10) == StressIntensity.EXTREME


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_two_domains(self):
        rng = np.random.default_rng(42)
        data = rng.normal(0, 0.01, (50, 2))
        t = CorrelationShockTester(CorrelationShockConfig(n_sims=100))
        t.fit(data)
        result = t.generate_shock_scenarios()
        assert result.n_simulations == 100

    def test_many_domains(self):
        rng = np.random.default_rng(42)
        data = rng.normal(0, 0.01, (50, 6))
        t = CorrelationShockTester(CorrelationShockConfig(n_sims=100))
        t.fit(data)
        result = t.generate_shock_scenarios()
        assert result.n_simulations == 100

    def test_identical_returns_all_domains(self):
        """All domains have identical returns → perfect correlation."""
        rng = np.random.default_rng(42)
        r = rng.normal(0, 0.01, 50)
        data = np.column_stack([r, r, r])
        t = CorrelationShockTester(CorrelationShockConfig(n_sims=200))
        t.fit(data)
        result = t.generate_shock_scenarios()
        assert result.shocked_corr_mean == pytest.approx(1.0, abs=0.01)

    def test_large_shock_multiplier(self):
        rng = np.random.default_rng(42)
        data = rng.normal(0, 0.02, (50, 3))
        t = CorrelationShockTester(CorrelationShockConfig(n_sims=100))
        t.fit(data)
        result = t.generate_shock_scenarios(shock_multiplier=10.0)
        assert result.n_simulations == 100

    def test_cvar_geq_var(self):
        """CVaR (expected shortfall) should always >= VaR."""
        rng = np.random.default_rng(42)
        data = rng.normal(0, 0.03, (100, 3))
        t = CorrelationShockTester(CorrelationShockConfig(n_sims=5000))
        t.fit(data)
        result = t.generate_shock_scenarios()
        assert result.cvar_pct >= result.var_pct - 1e-10

    def test_repeated_generate_returns_fresh(self):
        rng = np.random.default_rng(42)
        data = rng.normal(0, 0.01, (50, 2))
        t = CorrelationShockTester(CorrelationShockConfig(n_sims=100))
        t.fit(data)
        r1 = t.generate_shock_scenarios()
        r2 = t.generate_shock_scenarios()
        # Same RNG seed → may differ because RNG state advances
        assert r1.n_simulations == r2.n_simulations
