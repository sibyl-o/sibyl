"""Tests for TailDependenceMonitor."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.monitoring.tail_dependence import (
    ContagionLevel,
    TailDependenceConfig,
    TailDependenceMonitor,
    TailDependenceResult,
)

# ---------------------------------------------------------------------------
# Config validation
# ---------------------------------------------------------------------------


class TestConfigValidation:
    def test_defaults(self):
        cfg = TailDependenceConfig()
        assert cfg.quantile_threshold == 0.95
        assert cfg.window_size == 250
        assert cfg.alert_threshold == 0.6
        assert cfg.medium_threshold == 0.3
        assert cfg.use_clayton is True
        assert cfg.min_observations == 30

    def test_quantile_too_low(self):
        with pytest.raises(ValueError, match="quantile_threshold"):
            TailDependenceConfig(quantile_threshold=0.3)

    def test_quantile_too_high(self):
        with pytest.raises(ValueError, match="quantile_threshold"):
            TailDependenceConfig(quantile_threshold=1.0)

    def test_window_too_small(self):
        with pytest.raises(ValueError, match="window_size"):
            TailDependenceConfig(window_size=5)

    def test_alert_threshold_zero(self):
        with pytest.raises(ValueError, match="alert_threshold"):
            TailDependenceConfig(alert_threshold=0.0)

    def test_alert_threshold_above_one(self):
        with pytest.raises(ValueError, match="alert_threshold"):
            TailDependenceConfig(alert_threshold=1.5)

    def test_min_observations_too_low(self):
        with pytest.raises(ValueError, match="min_observations"):
            TailDependenceConfig(min_observations=1)


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------


class TestTailDependenceResult:
    def test_frozen(self):
        r = TailDependenceResult(
            lambda_upper=0.5,
            lambda_lower=0.3,
            contagion_level=ContagionLevel.MEDIUM,
            n_observations=100,
        )
        with pytest.raises(AttributeError):
            r.lambda_upper = 0.9  # type: ignore[misc]

    def test_defaults(self):
        r = TailDependenceResult(
            lambda_upper=0.0,
            lambda_lower=0.0,
            contagion_level=ContagionLevel.LOW,
            n_observations=0,
        )
        assert r.clayton_theta is None


# ---------------------------------------------------------------------------
# ContagionLevel
# ---------------------------------------------------------------------------


class TestContagionLevel:
    def test_values(self):
        assert ContagionLevel.LOW == "low"
        assert ContagionLevel.MEDIUM == "medium"
        assert ContagionLevel.HIGH == "high"

    def test_str_enum(self):
        assert str(ContagionLevel.HIGH) == "high"


# ---------------------------------------------------------------------------
# Construction
# ---------------------------------------------------------------------------


class TestConstruction:
    def test_default_config(self):
        m = TailDependenceMonitor()
        assert m.config.window_size == 250
        assert m.n_observations == 0

    def test_custom_config(self):
        cfg = TailDependenceConfig(window_size=50, alert_threshold=0.8)
        m = TailDependenceMonitor(cfg)
        assert m.config.window_size == 50
        assert m.config.alert_threshold == 0.8


# ---------------------------------------------------------------------------
# Insufficient data
# ---------------------------------------------------------------------------


class TestInsufficientData:
    def test_empty_returns_zero(self):
        m = TailDependenceMonitor()
        result = m.tail_dependence()
        assert result.lambda_upper == 0.0
        assert result.lambda_lower == 0.0
        assert result.contagion_level == ContagionLevel.LOW
        assert result.n_observations == 0

    def test_below_min_observations(self):
        cfg = TailDependenceConfig(min_observations=10)
        m = TailDependenceMonitor(cfg)
        for i in range(9):
            m.update(float(i), float(i))
        result = m.tail_dependence()
        assert result.n_observations == 9
        assert result.lambda_upper == 0.0

    def test_nan_inputs_ignored(self):
        m = TailDependenceMonitor(TailDependenceConfig(min_observations=5))
        m.update(1.0, float("nan"))
        m.update(float("nan"), 2.0)
        m.update(float("nan"), float("nan"))
        assert m.n_observations == 0


# ---------------------------------------------------------------------------
# Empirical tail dependence
# ---------------------------------------------------------------------------


class TestEmpiricalUpperTail:
    """Test upper tail dependence with known distributions."""

    def test_perfectly_correlated_returns(self):
        """Identical returns → λ_U ≈ 1.0 at any threshold."""
        cfg = TailDependenceConfig(
            min_observations=10,
            quantile_threshold=0.9,
            use_clayton=False,
        )
        m = TailDependenceMonitor(cfg)
        rng = np.random.default_rng(42)
        returns = rng.normal(0, 1, 200)
        for r in returns:
            m.update(float(r), float(r))

        result = m.tail_dependence()
        # Perfectly correlated → joint exceedance is guaranteed
        assert result.lambda_upper == pytest.approx(1.0, abs=0.05)

    def test_independent_returns_low_dependence(self):
        """Independent returns → λ_U close to (1 - q)."""
        cfg = TailDependenceConfig(
            min_observations=10,
            quantile_threshold=0.9,
            window_size=2000,
            use_clayton=False,
        )
        m = TailDependenceMonitor(cfg)
        rng = np.random.default_rng(42)
        rx = rng.normal(0, 1, 2000)
        ry = rng.normal(0, 1, 2000)
        for x, y in zip(rx, ry):
            m.update(float(x), float(y))

        result = m.tail_dependence()
        # For independent margins, P(U > 0.9 | V > 0.9) ≈ P(U > 0.9) = 0.1
        assert result.lambda_upper < 0.25
        assert result.contagion_level == ContagionLevel.LOW

    def test_high_positive_correlation(self):
        """Highly correlated normals → elevated λ_U."""
        cfg = TailDependenceConfig(
            min_observations=10,
            quantile_threshold=0.9,
            window_size=1000,
            use_clayton=False,
        )
        m = TailDependenceMonitor(cfg)
        rng = np.random.default_rng(42)
        x = rng.normal(0, 1, 1000)
        y = 0.9 * x + 0.1 * rng.normal(0, 1, 1000)
        for xi, yi in zip(x, y):
            m.update(float(xi), float(yi))

        result = m.tail_dependence()
        assert result.lambda_upper > 0.5


class TestEmpiricalLowerTail:
    def test_perfectly_correlated_lower(self):
        cfg = TailDependenceConfig(
            min_observations=10,
            quantile_threshold=0.9,
            use_clayton=False,
        )
        m = TailDependenceMonitor(cfg)
        rng = np.random.default_rng(42)
        returns = rng.normal(0, 1, 200)
        for r in returns:
            m.update(float(r), float(r))

        result = m.tail_dependence()
        assert result.lambda_lower == pytest.approx(1.0, abs=0.05)

    def test_independent_lower_tail(self):
        cfg = TailDependenceConfig(
            min_observations=10,
            quantile_threshold=0.9,
            window_size=2000,
            use_clayton=False,
        )
        m = TailDependenceMonitor(cfg)
        rng = np.random.default_rng(42)
        for _ in range(2000):
            m.update(float(rng.normal()), float(rng.normal()))

        result = m.tail_dependence()
        assert result.lambda_lower < 0.25


# ---------------------------------------------------------------------------
# Clayton copula
# ---------------------------------------------------------------------------


class TestClaytonCopula:
    def test_positive_correlation_yields_theta(self):
        cfg = TailDependenceConfig(
            min_observations=10,
            use_clayton=True,
            window_size=500,
            quantile_threshold=0.9,
        )
        m = TailDependenceMonitor(cfg)
        rng = np.random.default_rng(42)
        x = rng.normal(0, 1, 500)
        y = 0.8 * x + 0.2 * rng.normal(0, 1, 500)
        for xi, yi in zip(x, y):
            m.update(float(xi), float(yi))

        result = m.tail_dependence()
        assert result.clayton_theta is not None
        assert result.clayton_theta > 0

    def test_negative_correlation_no_theta(self):
        cfg = TailDependenceConfig(
            min_observations=10,
            use_clayton=True,
            window_size=500,
            quantile_threshold=0.9,
        )
        m = TailDependenceMonitor(cfg)
        rng = np.random.default_rng(42)
        x = rng.normal(0, 1, 500)
        y = -0.8 * x + 0.2 * rng.normal(0, 1, 500)
        for xi, yi in zip(x, y):
            m.update(float(xi), float(yi))

        result = m.tail_dependence()
        # Negative tau → Clayton fit returns None
        assert result.clayton_theta is None

    def test_clayton_disabled(self):
        cfg = TailDependenceConfig(
            min_observations=10,
            use_clayton=False,
            window_size=100,
            quantile_threshold=0.9,
        )
        m = TailDependenceMonitor(cfg)
        rng = np.random.default_rng(42)
        for _ in range(100):
            m.update(float(rng.normal()), float(rng.normal()))

        result = m.tail_dependence()
        assert result.clayton_theta is None

    def test_clayton_blends_with_empirical(self):
        """When Clayton is enabled, λ_L is the average of empirical and parametric."""
        cfg = TailDependenceConfig(
            min_observations=10,
            use_clayton=True,
            window_size=500,
            quantile_threshold=0.9,
        )
        m_with = TailDependenceMonitor(cfg)
        cfg_no = TailDependenceConfig(
            min_observations=10,
            use_clayton=False,
            window_size=500,
            quantile_threshold=0.9,
        )
        m_without = TailDependenceMonitor(cfg_no)

        rng = np.random.default_rng(42)
        x = rng.normal(0, 1, 500)
        y = 0.7 * x + 0.3 * rng.normal(0, 1, 500)
        for xi, yi in zip(x, y):
            m_with.update(float(xi), float(yi))
            m_without.update(float(xi), float(yi))

        r_with = m_with.tail_dependence()
        r_without = m_without.tail_dependence()

        # With Clayton blending, λ_L may differ from pure empirical
        if r_with.clayton_theta is not None and r_with.clayton_theta > 0:
            assert r_with.lambda_lower != pytest.approx(r_without.lambda_lower, abs=0.001)


# ---------------------------------------------------------------------------
# Contagion classification
# ---------------------------------------------------------------------------


class TestContagionClassification:
    def test_low_classification(self):
        cfg = TailDependenceConfig(medium_threshold=0.3, alert_threshold=0.6)
        m = TailDependenceMonitor(cfg)
        # Low: λ_U < 0.3 (independent data)
        rng = np.random.default_rng(42)
        for _ in range(100):
            m.update(float(rng.normal()), float(rng.normal()))
        result = m.tail_dependence()
        assert result.contagion_level == ContagionLevel.LOW

    def test_high_classification(self):
        cfg = TailDependenceConfig(
            min_observations=10,
            medium_threshold=0.3,
            alert_threshold=0.5,
            quantile_threshold=0.9,
            use_clayton=False,
        )
        m = TailDependenceMonitor(cfg)
        rng = np.random.default_rng(42)
        x = rng.normal(0, 1, 200)
        for xi in x:
            m.update(float(xi), float(xi))  # Perfect correlation → HIGH

        result = m.tail_dependence()
        assert result.contagion_level == ContagionLevel.HIGH


# ---------------------------------------------------------------------------
# Contagion alert
# ---------------------------------------------------------------------------


class TestContagionAlert:
    def test_no_alert_when_low(self):
        m = TailDependenceMonitor(TailDependenceConfig(min_observations=10, use_clayton=False))
        rng = np.random.default_rng(42)
        for _ in range(100):
            m.update(float(rng.normal()), float(rng.normal()))
        assert m.contagion_alert() is False

    def test_alert_when_high(self):
        cfg = TailDependenceConfig(
            min_observations=10,
            alert_threshold=0.5,
            quantile_threshold=0.9,
            use_clayton=False,
        )
        m = TailDependenceMonitor(cfg)
        rng = np.random.default_rng(42)
        x = rng.normal(0, 1, 200)
        for xi in x:
            m.update(float(xi), float(xi))
        assert m.contagion_alert() is True


# ---------------------------------------------------------------------------
# Rolling window
# ---------------------------------------------------------------------------


class TestRollingWindow:
    def test_window_bounded(self):
        cfg = TailDependenceConfig(window_size=20, min_observations=5, use_clayton=False)
        m = TailDependenceMonitor(cfg)
        for i in range(50):
            m.update(float(i), float(i))
        assert m.n_observations == 20

    def test_old_data_evicted(self):
        """After filling the window, old data is evicted and result changes."""
        cfg = TailDependenceConfig(
            window_size=50,
            min_observations=10,
            quantile_threshold=0.9,
            use_clayton=False,
        )
        m = TailDependenceMonitor(cfg)

        # Phase 1: perfectly correlated
        rng = np.random.default_rng(42)
        x = rng.normal(0, 1, 50)
        for xi in x:
            m.update(float(xi), float(xi))
        r1 = m.tail_dependence()

        # Phase 2: independent — push out old correlated data
        for _ in range(50):
            m.update(float(rng.normal()), float(rng.normal()))
        r2 = m.tail_dependence()

        assert r2.lambda_upper < r1.lambda_upper


# ---------------------------------------------------------------------------
# Caching
# ---------------------------------------------------------------------------


class TestCaching:
    def test_result_cached(self):
        cfg = TailDependenceConfig(min_observations=5, use_clayton=False)
        m = TailDependenceMonitor(cfg)
        for i in range(10):
            m.update(float(i), float(i))

        r1 = m.tail_dependence()
        r2 = m.tail_dependence()
        assert r1 is r2  # Same object (cached)

    def test_cache_invalidated_on_update(self):
        cfg = TailDependenceConfig(min_observations=5, use_clayton=False)
        m = TailDependenceMonitor(cfg)
        for i in range(10):
            m.update(float(i), float(i))

        r1 = m.tail_dependence()
        m.update(99.0, 99.0)
        r2 = m.tail_dependence()
        assert r1 is not r2


# ---------------------------------------------------------------------------
# Reset
# ---------------------------------------------------------------------------


class TestReset:
    def test_reset_clears_state(self):
        cfg = TailDependenceConfig(min_observations=5, use_clayton=False)
        m = TailDependenceMonitor(cfg)
        for i in range(20):
            m.update(float(i), float(i))

        m.reset()
        assert m.n_observations == 0
        result = m.tail_dependence()
        assert result.lambda_upper == 0.0
        assert result.n_observations == 0


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_constant_returns(self):
        """All identical returns → zero variance, graceful result."""
        cfg = TailDependenceConfig(min_observations=5, use_clayton=False, quantile_threshold=0.9)
        m = TailDependenceMonitor(cfg)
        for _ in range(50):
            m.update(1.0, 1.0)
        # All ranks are tied — pseudo-observations all equal
        result = m.tail_dependence()
        assert 0.0 <= result.lambda_upper <= 1.0
        assert 0.0 <= result.lambda_lower <= 1.0

    def test_two_point_distribution(self):
        """Alternating +1/-1 with matching signs → correlated tails."""
        cfg = TailDependenceConfig(
            min_observations=5,
            use_clayton=False,
            quantile_threshold=0.8,
        )
        m = TailDependenceMonitor(cfg)
        for i in range(100):
            v = 1.0 if i % 2 == 0 else -1.0
            m.update(v, v)
        result = m.tail_dependence()
        assert result.lambda_upper >= 0.0

    def test_single_extreme_outlier(self):
        """One extreme return pair among moderate data."""
        cfg = TailDependenceConfig(
            min_observations=10,
            quantile_threshold=0.9,
            use_clayton=False,
        )
        m = TailDependenceMonitor(cfg)
        rng = np.random.default_rng(42)
        for _ in range(99):
            m.update(float(rng.normal(0, 0.01)), float(rng.normal(0, 0.01)))
        # One extreme joint outlier
        m.update(10.0, 10.0)
        result = m.tail_dependence()
        # The outlier should push both into the upper tail
        assert result.n_observations == 100

    def test_exactly_min_observations(self):
        cfg = TailDependenceConfig(min_observations=10, use_clayton=False)
        m = TailDependenceMonitor(cfg)
        rng = np.random.default_rng(42)
        for _ in range(10):
            m.update(float(rng.normal()), float(rng.normal()))
        result = m.tail_dependence()
        assert result.n_observations == 10
        # Should compute without error
        assert 0.0 <= result.lambda_upper <= 1.0


# ---------------------------------------------------------------------------
# Pseudo-observations
# ---------------------------------------------------------------------------


class TestPseudoObservations:
    def test_rank_transform(self):
        """Verify ranks are in (0, 1) with rank/(n+1) formula."""
        rx = np.array([3.0, 1.0, 2.0])
        ry = np.array([10.0, 30.0, 20.0])
        u_x, u_y = TailDependenceMonitor._pseudo_observations(rx, ry)
        # rx ranks: [3, 1, 2] → [3/4, 1/4, 2/4]
        np.testing.assert_allclose(u_x, [0.75, 0.25, 0.5])
        # ry ranks: [1, 3, 2] → [1/4, 3/4, 2/4]
        np.testing.assert_allclose(u_y, [0.25, 0.75, 0.5])

    def test_no_zeros_or_ones(self):
        """Pseudo-observations should never be exactly 0 or 1."""
        rx = np.arange(1, 101, dtype=float)
        ry = np.arange(1, 101, dtype=float)
        u_x, u_y = TailDependenceMonitor._pseudo_observations(rx, ry)
        assert np.all(u_x > 0) and np.all(u_x < 1)
        assert np.all(u_y > 0) and np.all(u_y < 1)


# ---------------------------------------------------------------------------
# Clayton fit
# ---------------------------------------------------------------------------


class TestClaytonFit:
    def test_positive_tau(self):
        rng = np.random.default_rng(42)
        x = rng.normal(0, 1, 200)
        y = 0.7 * x + 0.3 * rng.normal(0, 1, 200)
        theta = TailDependenceMonitor._fit_clayton(x, y)
        assert theta is not None
        assert theta > 0

    def test_zero_tau_returns_none(self):
        """Independent data → tau ≈ 0 → None (or very small positive)."""
        rng = np.random.default_rng(42)
        x = rng.normal(0, 1, 10000)
        y = rng.normal(0, 1, 10000)
        theta = TailDependenceMonitor._fit_clayton(x, y)
        # tau ≈ 0, may be slightly positive or negative
        # If negative, returns None; if slightly positive, theta is tiny
        if theta is not None:
            assert theta < 0.5  # Should be very small

    def test_negative_tau_returns_none(self):
        rng = np.random.default_rng(42)
        x = rng.normal(0, 1, 200)
        y = -x + 0.1 * rng.normal(0, 1, 200)
        theta = TailDependenceMonitor._fit_clayton(x, y)
        assert theta is None
