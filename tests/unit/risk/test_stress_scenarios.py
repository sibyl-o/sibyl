"""Tests for multi-asset stress scenario generator.

Covers configuration validation, all three generation methods
(historical replay, Gaussian copula, tail), correlation stressing,
portfolio impact calculation, and edge cases.
"""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.risk.stress_scenarios import (
    StressConfig,
    StressScenario,
    StressScenarioGenerator,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def rng() -> np.random.Generator:
    return np.random.default_rng(123)


@pytest.fixture()
def returns_3x5(rng: np.random.Generator) -> np.ndarray:
    """100 days x 3 assets, normal returns with slight negative drift."""
    return rng.normal(-0.001, 0.02, size=(100, 3))


@pytest.fixture()
def returns_single(rng: np.random.Generator) -> np.ndarray:
    """100 days x 1 asset."""
    return rng.normal(-0.001, 0.02, size=(100, 1))


@pytest.fixture()
def gen() -> StressScenarioGenerator:
    return StressScenarioGenerator()


# ---------------------------------------------------------------------------
# StressConfig
# ---------------------------------------------------------------------------


class TestStressConfig:
    def test_defaults(self):
        cfg = StressConfig()
        assert cfg.n_scenarios == 1000
        assert cfg.tail_percentile == 0.01
        assert cfg.correlation_stress == 0.5
        assert cfg.generator == "copula"
        assert "covid" in cfg.historical_events

    def test_custom_values(self):
        cfg = StressConfig(n_scenarios=500, tail_percentile=0.05, generator="tail")
        assert cfg.n_scenarios == 500
        assert cfg.tail_percentile == 0.05
        assert cfg.generator == "tail"

    def test_invalid_n_scenarios(self):
        with pytest.raises(ValueError, match="n_scenarios"):
            StressConfig(n_scenarios=0)

    def test_invalid_tail_percentile_low(self):
        with pytest.raises(ValueError, match="tail_percentile"):
            StressConfig(tail_percentile=0.0)

    def test_invalid_tail_percentile_high(self):
        with pytest.raises(ValueError, match="tail_percentile"):
            StressConfig(tail_percentile=1.0)

    def test_invalid_correlation_stress_negative(self):
        with pytest.raises(ValueError, match="correlation_stress"):
            StressConfig(correlation_stress=-0.1)

    def test_invalid_correlation_stress_above_one(self):
        with pytest.raises(ValueError, match="correlation_stress"):
            StressConfig(correlation_stress=1.5)


# ---------------------------------------------------------------------------
# StressScenario dataclass
# ---------------------------------------------------------------------------


class TestStressScenario:
    def test_severity_clamped_to_01(self):
        sc = StressScenario(
            returns=np.array([0.0]),
            probability=0.5,
            scenario_type="tail",
            severity=1.5,
            label="test",
        )
        assert sc.severity == 1.0

    def test_negative_severity_clamped(self):
        sc = StressScenario(
            returns=np.array([0.0]),
            probability=0.5,
            scenario_type="tail",
            severity=-0.3,
            label="test",
        )
        assert sc.severity == 0.0


# ---------------------------------------------------------------------------
# generate() dispatcher
# ---------------------------------------------------------------------------


class TestGenerate:
    def test_copula_default(self, returns_3x5: np.ndarray):
        gen = StressScenarioGenerator(StressConfig(n_scenarios=50))
        scenarios = gen.generate(returns_3x5, ["A", "B", "C"])
        assert len(scenarios) == 50
        assert all(s.scenario_type == "synthetic" for s in scenarios)

    def test_historical_method(self, returns_3x5: np.ndarray):
        gen = StressScenarioGenerator(StressConfig(generator="historical"))
        scenarios = gen.generate(returns_3x5, ["A", "B", "C"])
        assert len(scenarios) == 3  # covid, gfc, dot_com
        assert all(s.scenario_type == "historical" for s in scenarios)

    def test_tail_method(self, returns_3x5: np.ndarray):
        gen = StressScenarioGenerator(
            StressConfig(generator="tail", tail_percentile=0.05)
        )
        scenarios = gen.generate(returns_3x5, ["A", "B", "C"])
        assert len(scenarios) > 0
        assert all(s.scenario_type == "tail" for s in scenarios)

    def test_empty_returns(self, gen: StressScenarioGenerator):
        result = gen.generate(np.array([]), ["A"])
        assert result == []


# ---------------------------------------------------------------------------
# Scenario shapes & probabilities
# ---------------------------------------------------------------------------


class TestScenarioProperties:
    def test_returns_shape(self, returns_3x5: np.ndarray):
        gen = StressScenarioGenerator(StressConfig(n_scenarios=10))
        scenarios = gen.generate(returns_3x5, ["A", "B", "C"])
        for sc in scenarios:
            assert sc.returns.shape == (3,)

    def test_probabilities_positive(self, returns_3x5: np.ndarray):
        gen = StressScenarioGenerator(StressConfig(n_scenarios=20))
        scenarios = gen.generate(returns_3x5, ["A", "B", "C"])
        for sc in scenarios:
            assert sc.probability > 0

    def test_severity_in_range(self, returns_3x5: np.ndarray):
        gen = StressScenarioGenerator(StressConfig(n_scenarios=20))
        scenarios = gen.generate(returns_3x5, ["A", "B", "C"])
        for sc in scenarios:
            assert 0.0 <= sc.severity <= 1.0


# ---------------------------------------------------------------------------
# historical_replay
# ---------------------------------------------------------------------------


class TestHistoricalReplay:
    def test_returns_scenarios(self, returns_3x5: np.ndarray, gen: StressScenarioGenerator):
        scenarios = gen.historical_replay(returns_3x5)
        assert len(scenarios) == 3
        assert all(s.scenario_type == "historical" for s in scenarios)

    def test_single_event(self, returns_3x5: np.ndarray, gen: StressScenarioGenerator):
        scenarios = gen.historical_replay(returns_3x5, event="covid")
        assert len(scenarios) == 1
        assert scenarios[0].label == "historical_covid"

    def test_unknown_event_uses_default_window(
        self, returns_3x5: np.ndarray, gen: StressScenarioGenerator
    ):
        scenarios = gen.historical_replay(returns_3x5, event="unknown_crisis")
        assert len(scenarios) == 1
        assert "unknown_crisis" in scenarios[0].label

    def test_short_history(self, gen: StressScenarioGenerator):
        """History shorter than window size still works."""
        short = np.random.default_rng(0).normal(-0.01, 0.02, (5, 2))
        scenarios = gen.historical_replay(short, event="gfc")
        assert len(scenarios) == 1

    def test_all_positive_returns_skipped(self, gen: StressScenarioGenerator):
        """All-positive windows are not stress scenarios — skip them."""
        positive = np.abs(np.random.default_rng(0).normal(0.01, 0.005, (10, 2)))
        scenarios = gen.historical_replay(positive, event="covid")
        assert len(scenarios) == 0

    def test_empty_returns(self, gen: StressScenarioGenerator):
        result = gen.historical_replay(np.array([]))
        assert result == []


# ---------------------------------------------------------------------------
# copula_scenarios
# ---------------------------------------------------------------------------


class TestCopulaScenarios:
    def test_correct_count(self, returns_3x5: np.ndarray, gen: StressScenarioGenerator):
        scenarios = gen.copula_scenarios(returns_3x5, n=30)
        assert len(scenarios) == 30

    def test_correlation_preserved(self, gen: StressScenarioGenerator):
        """Generated scenarios should have non-trivial cross-asset correlation."""
        rng = np.random.default_rng(42)
        # Create correlated returns: asset B = asset A + noise
        a = rng.normal(0, 0.02, 200)
        b = a + rng.normal(0, 0.005, 200)
        c = rng.normal(0, 0.02, 200)
        returns = np.column_stack([a, b, c])

        scenarios = gen.copula_scenarios(returns, n=500)
        synth = np.array([s.returns for s in scenarios])
        corr = np.corrcoef(synth, rowvar=False)
        # A-B correlation should be noticeably > A-C
        assert corr[0, 1] > corr[0, 2] + 0.05

    def test_single_asset(self, returns_single: np.ndarray, gen: StressScenarioGenerator):
        scenarios = gen.copula_scenarios(returns_single, n=20)
        assert len(scenarios) == 20
        for sc in scenarios:
            assert sc.returns.shape == (1,)

    def test_1d_input(self, gen: StressScenarioGenerator):
        """1-D array is auto-reshaped to (n, 1)."""
        ret1d = np.random.default_rng(0).normal(0, 0.02, 50)
        scenarios = gen.copula_scenarios(ret1d, n=10)
        assert len(scenarios) == 10
        for sc in scenarios:
            assert sc.returns.shape == (1,)

    def test_empty_returns(self, gen: StressScenarioGenerator):
        result = gen.copula_scenarios(np.array([]), n=10)
        assert result == []


# ---------------------------------------------------------------------------
# tail_scenarios
# ---------------------------------------------------------------------------


class TestTailScenarios:
    def test_scenarios_are_extreme(self, returns_3x5: np.ndarray, gen: StressScenarioGenerator):
        """Tail scenarios should have returns below the percentile threshold."""
        percentile = 0.05
        scenarios = gen.tail_scenarios(returns_3x5, percentile)
        # The original portfolio returns at the threshold
        port = returns_3x5.mean(axis=1)
        threshold = np.percentile(port, percentile * 100)
        for sc in scenarios:
            # Pre-amplification the return was at/below threshold;
            # post-amplification (2x) it should be even more negative
            assert sc.returns.mean() <= threshold * 0.5  # at least as extreme

    def test_tail_count_scales_with_percentile(self, returns_3x5: np.ndarray):
        gen = StressScenarioGenerator()
        narrow = gen.tail_scenarios(returns_3x5, 0.02)
        wide = gen.tail_scenarios(returns_3x5, 0.10)
        assert len(wide) >= len(narrow)

    def test_empty_returns(self, gen: StressScenarioGenerator):
        result = gen.tail_scenarios(np.array([]), 0.05)
        assert result == []

    def test_all_positive_returns(self, gen: StressScenarioGenerator):
        """When all returns are positive, tail scenarios still generated."""
        ret = np.abs(np.random.default_rng(0).normal(0.01, 0.005, (100, 2)))
        scenarios = gen.tail_scenarios(ret, 0.05)
        # Bottom 5% of positive returns still yields scenarios
        assert len(scenarios) > 0


# ---------------------------------------------------------------------------
# _stress_correlation
# ---------------------------------------------------------------------------


class TestStressCorrelation:
    def test_no_stress(self, gen: StressScenarioGenerator):
        corr = np.array([[1.0, 0.3], [0.3, 1.0]])
        result = gen._stress_correlation(corr, 0.0)
        np.testing.assert_array_almost_equal(result, corr)

    def test_full_stress(self, gen: StressScenarioGenerator):
        corr = np.array([[1.0, 0.3], [0.3, 1.0]])
        result = gen._stress_correlation(corr, 1.0)
        expected = np.ones((2, 2))
        np.testing.assert_array_almost_equal(result, expected)

    def test_partial_stress_pushes_toward_one(self, gen: StressScenarioGenerator):
        corr = np.array([[1.0, 0.2], [0.2, 1.0]])
        result = gen._stress_correlation(corr, 0.5)
        assert result[0, 1] > 0.2
        assert result[0, 1] < 1.0
        assert result[0, 1] == pytest.approx(0.6, abs=1e-10)

    def test_diagonal_stays_one(self, gen: StressScenarioGenerator):
        corr = np.array([[1.0, 0.5, 0.1], [0.5, 1.0, 0.3], [0.1, 0.3, 1.0]])
        result = gen._stress_correlation(corr, 0.7)
        np.testing.assert_array_almost_equal(np.diag(result), [1.0, 1.0, 1.0])


# ---------------------------------------------------------------------------
# portfolio_impact
# ---------------------------------------------------------------------------


class TestPortfolioImpact:
    def test_finite_values(self, returns_3x5: np.ndarray, gen: StressScenarioGenerator):
        scenarios = gen.copula_scenarios(returns_3x5, n=100)
        impact = gen.portfolio_impact(
            scenarios, {"A": 0.5, "B": 0.3, "C": 0.2}
        )
        for key in ("worst_case", "expected_shortfall", "var_95", "mean_loss"):
            assert key in impact
            assert np.isfinite(impact[key])

    def test_empty_scenarios(self, gen: StressScenarioGenerator):
        impact = gen.portfolio_impact([], {"A": 1.0})
        assert impact["worst_case"] == 0.0
        assert impact["expected_shortfall"] == 0.0
        assert impact["var_95"] == 0.0
        assert impact["mean_loss"] == 0.0

    def test_worst_case_le_var95(self, returns_3x5: np.ndarray, gen: StressScenarioGenerator):
        scenarios = gen.copula_scenarios(returns_3x5, n=200)
        impact = gen.portfolio_impact(
            scenarios, {"A": 0.4, "B": 0.4, "C": 0.2}
        )
        assert impact["worst_case"] <= impact["var_95"]

    def test_expected_shortfall_le_var95(
        self, returns_3x5: np.ndarray, gen: StressScenarioGenerator
    ):
        scenarios = gen.copula_scenarios(returns_3x5, n=200)
        impact = gen.portfolio_impact(
            scenarios, {"A": 0.4, "B": 0.4, "C": 0.2}
        )
        assert impact["expected_shortfall"] <= impact["var_95"] + 1e-10
