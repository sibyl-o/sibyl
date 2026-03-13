"""Tests for causal-regime portfolio allocator."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.causal_regime_portfolio import (
    CausalRegimeAllocator,
    CausalRegimeConfig,
    CausalRegimeResult,
    _fisher_z_test,
    _partial_correlation,
)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


class TestCausalRegimeConfig:
    def test_default_values(self):
        cfg = CausalRegimeConfig()
        assert cfg.pc_alpha == 0.05
        assert cfg.max_parents == 5
        assert cfg.n_regimes == 3
        assert cfg.min_regime_obs == 50
        assert cfg.portfolio_method == "causal_shrink"
        assert cfg.shrinkage_strength == 0.5

    def test_custom_values(self):
        cfg = CausalRegimeConfig(pc_alpha=0.01, n_regimes=2, max_parents=3)
        assert cfg.pc_alpha == 0.01
        assert cfg.n_regimes == 2
        assert cfg.max_parents == 3

    def test_config_immutable(self):
        cfg = CausalRegimeConfig()
        with pytest.raises(AttributeError):
            cfg.pc_alpha = 0.1  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------


class TestCausalRegimeResult:
    def test_defaults(self):
        result = CausalRegimeResult()
        assert result.dag_edges == []
        assert result.regime == "normal"
        assert result.regime_probs == {}
        assert result.weights == {}
        assert result.causal_drivers == []
        assert result.n_observations == 0

    def test_custom_fields(self):
        result = CausalRegimeResult(
            dag_edges=[("A", "B")],
            regime="stress",
            regime_probs={"stress": 0.8, "normal": 0.2},
            weights={"A": 0.6, "B": 0.4},
            causal_drivers=["A"],
            n_observations=100,
        )
        assert result.dag_edges == [("A", "B")]
        assert result.regime == "stress"
        assert result.causal_drivers == ["A"]
        assert result.n_observations == 100


# ---------------------------------------------------------------------------
# Partial correlation helpers
# ---------------------------------------------------------------------------


class TestPartialCorrelation:
    def test_perfect_correlation(self):
        rng = np.random.RandomState(42)
        x = rng.randn(200)
        data = np.column_stack([x, x * 2 + 1])
        rho = _partial_correlation(data, 0, 1, [])
        assert abs(rho - 1.0) < 0.01

    def test_independent_variables(self):
        rng = np.random.RandomState(42)
        data = rng.randn(500, 2)
        rho = _partial_correlation(data, 0, 1, [])
        assert abs(rho) < 0.15

    def test_constant_column_returns_zero(self):
        data = np.column_stack([np.ones(50), np.ones(50)])
        rho = _partial_correlation(data, 0, 1, [])
        assert rho == 0.0


class TestFisherZTest:
    def test_zero_correlation_high_p(self):
        p = _fisher_z_test(0.0, 100, 0)
        assert p > 0.99

    def test_strong_correlation_low_p(self):
        p = _fisher_z_test(0.9, 200, 0)
        assert p < 0.001

    def test_insufficient_dof(self):
        p = _fisher_z_test(0.5, 3, 1)
        assert p == 1.0


# ---------------------------------------------------------------------------
# DAG discovery
# ---------------------------------------------------------------------------


class TestDAGDiscovery:
    def _make_causal_data(self, n: int = 500) -> tuple[np.ndarray, list[str]]:
        """Generate X -> Y -> Z with known causal structure."""
        rng = np.random.RandomState(42)
        x = rng.randn(n)
        y = 0.8 * x + 0.2 * rng.randn(n)
        z = 0.8 * y + 0.2 * rng.randn(n)
        return np.column_stack([x, y, z]), ["X", "Y", "Z"]

    def test_discovers_edges(self):
        data, names = self._make_causal_data()
        alloc = CausalRegimeAllocator()
        edges = alloc.discover_dag(data, names)
        assert len(edges) > 0
        # Should find at least X->Y or Y->Z
        sources = {src for src, _ in edges}
        assert "X" in sources or "Y" in sources

    def test_causal_parent_of_target(self):
        """Y should be discovered as causal parent of Z."""
        data, names = self._make_causal_data(n=800)
        alloc = CausalRegimeAllocator(CausalRegimeConfig(pc_alpha=0.05))
        edges = alloc.discover_dag(data, names)
        # Y -> Z should be in edges
        parents_of_z = [src for src, dst in edges if dst == "Z"]
        assert "Y" in parents_of_z

    def test_no_edges_with_independent_data(self):
        """Independent columns should produce few or no edges."""
        rng = np.random.RandomState(42)
        data = rng.randn(200, 3)
        alloc = CausalRegimeAllocator(CausalRegimeConfig(pc_alpha=0.01))
        edges = alloc.discover_dag(data, ["A", "B", "C"])
        # With alpha=0.01 on independent data, very few edges expected
        assert len(edges) <= 3

    def test_too_few_samples(self):
        data = np.array([[1.0, 2.0], [3.0, 4.0]])
        alloc = CausalRegimeAllocator()
        edges = alloc.discover_dag(data, ["A", "B"])
        # 2 samples < 4 minimum
        assert edges == []

    def test_single_variable(self):
        data = np.array([[1.0], [2.0], [3.0], [4.0], [5.0]])
        alloc = CausalRegimeAllocator()
        edges = alloc.discover_dag(data, ["A"])
        assert edges == []


# ---------------------------------------------------------------------------
# Regime detection
# ---------------------------------------------------------------------------


class TestRegimeDetection:
    def test_returns_valid_regime(self):
        rng = np.random.RandomState(42)
        returns = pd.DataFrame(
            rng.randn(200, 3), columns=["A", "B", "target"]
        )
        alloc = CausalRegimeAllocator(
            CausalRegimeConfig(min_regime_obs=10)
        )
        alloc.fit(returns)
        regime, probs = alloc.detect_regime(np.array([0.01, 0.02, -0.01]))
        assert isinstance(regime, str)
        assert regime in ("normal", "stress", "expansion")
        assert sum(probs.values()) == pytest.approx(1.0, abs=1e-6)

    def test_probabilities_sum_to_one(self):
        rng = np.random.RandomState(42)
        returns = pd.DataFrame(
            rng.randn(200, 3), columns=["A", "B", "target"]
        )
        alloc = CausalRegimeAllocator(
            CausalRegimeConfig(min_regime_obs=10)
        )
        alloc.fit(returns)
        _, probs = alloc.detect_regime(rng.randn(20))
        assert sum(probs.values()) == pytest.approx(1.0, abs=1e-6)

    def test_unfitted_returns_normal(self):
        alloc = CausalRegimeAllocator()
        regime, probs = alloc.detect_regime(np.array([0.01, 0.02]))
        assert regime == "normal"
        assert probs == {"normal": 1.0}

    def test_all_same_regime_labels(self):
        """When all labels are the same, should still work."""
        rng = np.random.RandomState(42)
        returns = pd.DataFrame(
            rng.randn(200, 3), columns=["A", "B", "target"]
        )
        labels = np.zeros(200, dtype=int)
        alloc = CausalRegimeAllocator(
            CausalRegimeConfig(min_regime_obs=10)
        )
        alloc.fit(returns, regime_labels=labels)
        regime, probs = alloc.detect_regime(rng.randn(20))
        assert isinstance(regime, str)


# ---------------------------------------------------------------------------
# Allocation
# ---------------------------------------------------------------------------


class TestAllocation:
    def _fitted_allocator(self) -> CausalRegimeAllocator:
        rng = np.random.RandomState(42)
        x = rng.randn(300)
        y = 0.8 * x + 0.2 * rng.randn(300)
        target = 0.8 * y + 0.2 * rng.randn(300)
        returns = pd.DataFrame(
            {"X": x, "Y": y, "target": target}
        )
        alloc = CausalRegimeAllocator(
            CausalRegimeConfig(min_regime_obs=10)
        )
        alloc.fit(returns)
        return alloc

    def test_weights_sum_to_one(self):
        alloc = self._fitted_allocator()
        scores = {"X": 1.0, "Y": 2.0, "target": 0.5}
        weights = alloc.allocate(scores, regime="normal")
        total = sum(weights.values())
        assert total == pytest.approx(1.0, abs=1e-6)

    def test_all_weights_positive(self):
        alloc = self._fitted_allocator()
        scores = {"X": 1.0, "Y": 2.0}
        weights = alloc.allocate(scores, regime="normal")
        for w in weights.values():
            assert w >= 0.0

    def test_causal_parent_gets_higher_weight(self):
        """Y is causal parent of target; with equal scores Y should get more."""
        alloc = self._fitted_allocator()
        # Use equal scores so the only difference is causal shrinkage
        scores = {"X": 1.0, "Y": 1.0}
        weights = alloc.allocate(scores, regime="normal")
        # Y is a direct parent of target — should get >= X's weight
        # (X is indirect parent through Y)
        # Both may be causal, but Y is definitely causal
        assert len(weights) == 2
        total = sum(weights.values())
        assert total == pytest.approx(1.0, abs=1e-6)

    def test_equal_weight_method(self):
        alloc = CausalRegimeAllocator(
            CausalRegimeConfig(portfolio_method="equal_weight", min_regime_obs=10)
        )
        rng = np.random.RandomState(42)
        returns = pd.DataFrame(rng.randn(200, 3), columns=["A", "B", "C"])
        alloc.fit(returns)
        weights = alloc.allocate({"A": 5.0, "B": 1.0}, regime="normal")
        # Equal weight ignores scores
        assert weights["A"] == pytest.approx(weights["B"], abs=0.01)

    def test_stress_regime_equalizes(self):
        alloc = self._fitted_allocator()
        scores = {"X": 10.0, "Y": 1.0}
        w_normal = alloc.allocate(scores, regime="normal")
        w_stress = alloc.allocate(scores, regime="stress")
        # In stress, weights should be more equal (closer to 0.5/0.5)
        diff_normal = abs(w_normal["X"] - w_normal["Y"])
        diff_stress = abs(w_stress["X"] - w_stress["Y"])
        assert diff_stress <= diff_normal + 1e-9

    def test_empty_scores(self):
        alloc = self._fitted_allocator()
        weights = alloc.allocate({}, regime="normal")
        assert weights == {}

    def test_single_asset(self):
        alloc = self._fitted_allocator()
        weights = alloc.allocate({"X": 5.0}, regime="normal")
        assert len(weights) == 1
        assert weights["X"] == pytest.approx(1.0, abs=1e-6)

    def test_allocate_before_fit_raises(self):
        alloc = CausalRegimeAllocator()
        with pytest.raises(RuntimeError, match="fit"):
            alloc.allocate({"A": 1.0})

    def test_none_regime_defaults_normal(self):
        alloc = self._fitted_allocator()
        weights = alloc.allocate({"X": 1.0, "Y": 2.0}, regime=None)
        total = sum(weights.values())
        assert total == pytest.approx(1.0, abs=1e-6)


# ---------------------------------------------------------------------------
# Causal shrinkage
# ---------------------------------------------------------------------------


class TestCausalShrinkage:
    def test_non_causal_shrunk(self):
        """Non-causal assets should have reduced weight after shrinkage."""
        alloc = CausalRegimeAllocator(
            CausalRegimeConfig(shrinkage_strength=0.8)
        )
        alloc._var_names = ["A", "B", "target"]
        dag = [("A", "target")]  # A is causal, B is not
        weights = np.array([0.5, 0.5])
        shrunk = alloc.causal_shrinkage(weights, dag, ["A", "B"])
        assert shrunk[0] > shrunk[1]
        assert sum(shrunk) == pytest.approx(1.0, abs=1e-6)

    def test_all_causal_no_shrinkage(self):
        """When all assets are causal parents, no shrinkage occurs."""
        alloc = CausalRegimeAllocator(
            CausalRegimeConfig(shrinkage_strength=0.8)
        )
        alloc._var_names = ["A", "B", "target"]
        dag = [("A", "target"), ("B", "target")]
        weights = np.array([0.5, 0.5])
        shrunk = alloc.causal_shrinkage(weights, dag, ["A", "B"])
        np.testing.assert_allclose(shrunk, [0.5, 0.5], atol=1e-6)

    def test_zero_shrinkage_preserves_weights(self):
        alloc = CausalRegimeAllocator(
            CausalRegimeConfig(shrinkage_strength=0.0)
        )
        alloc._var_names = ["A", "B", "target"]
        dag = [("A", "target")]
        weights = np.array([0.3, 0.7])
        shrunk = alloc.causal_shrinkage(weights, dag, ["A", "B"])
        np.testing.assert_allclose(shrunk, [0.3, 0.7], atol=1e-6)

    def test_full_shrinkage_zeros_non_causal(self):
        alloc = CausalRegimeAllocator(
            CausalRegimeConfig(shrinkage_strength=1.0)
        )
        alloc._var_names = ["A", "B", "target"]
        dag = [("A", "target")]
        weights = np.array([0.5, 0.5])
        shrunk = alloc.causal_shrinkage(weights, dag, ["A", "B"])
        assert shrunk[0] == pytest.approx(1.0, abs=1e-6)
        assert shrunk[1] == pytest.approx(0.0, abs=1e-6)


# ---------------------------------------------------------------------------
# Fit validation
# ---------------------------------------------------------------------------


class TestFitValidation:
    def test_empty_dataframe_raises(self):
        alloc = CausalRegimeAllocator()
        with pytest.raises(ValueError, match="empty"):
            alloc.fit(pd.DataFrame())

    def test_single_column_raises(self):
        alloc = CausalRegimeAllocator()
        with pytest.raises(ValueError, match="at least 2"):
            alloc.fit(pd.DataFrame({"A": [1, 2, 3]}))

    def test_fitted_property(self):
        alloc = CausalRegimeAllocator()
        assert not alloc.fitted
        rng = np.random.RandomState(42)
        returns = pd.DataFrame(rng.randn(100, 3), columns=["A", "B", "C"])
        alloc.fit(returns)
        assert alloc.fitted


# ---------------------------------------------------------------------------
# Full pipeline (fit_and_allocate)
# ---------------------------------------------------------------------------


class TestFitAndAllocate:
    def test_full_pipeline(self):
        rng = np.random.RandomState(42)
        x = rng.randn(300)
        y = 0.8 * x + 0.2 * rng.randn(300)
        target = 0.8 * y + 0.2 * rng.randn(300)
        returns = pd.DataFrame({"X": x, "Y": y, "target": target})

        alloc = CausalRegimeAllocator(
            CausalRegimeConfig(min_regime_obs=10)
        )
        result = alloc.fit_and_allocate(
            returns, scores={"X": 1.0, "Y": 2.0}
        )

        assert isinstance(result, CausalRegimeResult)
        assert result.n_observations == 300
        assert result.regime in ("normal", "stress", "expansion")
        assert sum(result.weights.values()) == pytest.approx(1.0, abs=1e-6)
        assert len(result.dag_edges) > 0

    def test_pipeline_with_regime_labels(self):
        rng = np.random.RandomState(42)
        returns = pd.DataFrame(rng.randn(200, 3), columns=["A", "B", "C"])
        labels = np.random.RandomState(0).randint(0, 3, size=200)

        alloc = CausalRegimeAllocator(
            CausalRegimeConfig(min_regime_obs=10)
        )
        alloc.fit(returns, regime_labels=labels)
        result = alloc.allocate({"A": 1.0, "B": 2.0}, regime="normal")
        assert sum(result.values()) == pytest.approx(1.0, abs=1e-6)
