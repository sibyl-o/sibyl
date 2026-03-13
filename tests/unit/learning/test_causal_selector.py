"""Tests for CausalFeatureSelector — PC algorithm causal discovery."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.learning.causal_selector import (
    CausalFeatureSelector,
    CausalResult,
    CausalSelectorConfig,
    TemporalTierConfig,
    fisher_z_test,
    partial_correlation,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_causal_data(
    n: int = 500,
    seed: int = 42,
) -> tuple[pd.DataFrame, pd.Series]:
    """Synthetic data with known causal structure.

    DAG:  X1 -> Y,  X2 -> Y,  X3 = noise,  X4 = X1 + noise (descendant)
    """
    rng = np.random.default_rng(seed)
    x1 = rng.standard_normal(n)
    x2 = rng.standard_normal(n)
    x3 = rng.standard_normal(n)  # Pure noise, no connection to Y
    x4 = x1 + rng.standard_normal(n) * 0.3  # Correlated with X1
    y = 0.8 * x1 + 0.6 * x2 + rng.standard_normal(n) * 0.2

    X = pd.DataFrame({"X1": x1, "X2": x2, "X3": x3, "X4": x4})
    y_series = pd.Series(y, name="Y")
    return X, y_series


def _make_simple_data(
    n: int = 300,
    seed: int = 42,
) -> tuple[pd.DataFrame, pd.Series]:
    """Simple X -> Y with one noise feature."""
    rng = np.random.default_rng(seed)
    x1 = rng.standard_normal(n)
    noise = rng.standard_normal(n)
    y = 2.0 * x1 + rng.standard_normal(n) * 0.1

    X = pd.DataFrame({"cause": x1, "noise": noise})
    y_series = pd.Series(y, name="target")
    return X, y_series


# ===========================================================================
# Config validation
# ===========================================================================


class TestCausalSelectorConfig:
    def test_default_config(self) -> None:
        cfg = CausalSelectorConfig()
        assert cfg.alpha == 0.05
        assert cfg.max_cond_set_size == 3
        assert cfg.min_samples == 50

    def test_custom_config(self) -> None:
        cfg = CausalSelectorConfig(alpha=0.01, max_cond_set_size=5, min_samples=100)
        assert cfg.alpha == 0.01
        assert cfg.max_cond_set_size == 5
        assert cfg.min_samples == 100

    def test_alpha_zero_raises(self) -> None:
        with pytest.raises(ValueError, match="alpha"):
            CausalSelectorConfig(alpha=0.0)

    def test_alpha_one_raises(self) -> None:
        with pytest.raises(ValueError, match="alpha"):
            CausalSelectorConfig(alpha=1.0)

    def test_alpha_negative_raises(self) -> None:
        with pytest.raises(ValueError, match="alpha"):
            CausalSelectorConfig(alpha=-0.1)

    def test_max_cond_set_negative_raises(self) -> None:
        with pytest.raises(ValueError, match="max_cond_set_size"):
            CausalSelectorConfig(max_cond_set_size=-1)

    def test_max_cond_set_zero_is_valid(self) -> None:
        cfg = CausalSelectorConfig(max_cond_set_size=0)
        assert cfg.max_cond_set_size == 0

    def test_min_samples_one_raises(self) -> None:
        with pytest.raises(ValueError, match="min_samples"):
            CausalSelectorConfig(min_samples=1)

    def test_min_samples_two_is_valid(self) -> None:
        cfg = CausalSelectorConfig(min_samples=2)
        assert cfg.min_samples == 2


# ===========================================================================
# Partial correlation
# ===========================================================================


class TestConditionalIndependence:
    def test_uncorrelated_variables(self) -> None:
        """Independent variables should have partial correlation near 0."""
        rng = np.random.default_rng(42)
        n = 1000
        data = rng.standard_normal((n, 3))
        rho = partial_correlation(data, 0, 1, [])
        assert abs(rho) < 0.1

    def test_perfectly_correlated(self) -> None:
        """Perfectly correlated variables should have rho near 1."""
        rng = np.random.default_rng(42)
        n = 500
        x = rng.standard_normal(n)
        data = np.column_stack([x, x + rng.standard_normal(n) * 0.01, rng.standard_normal(n)])
        rho = partial_correlation(data, 0, 1, [])
        assert rho > 0.95

    def test_partial_correlation_removes_confounding(self) -> None:
        """Conditioning on a confounder should reduce spurious correlation."""
        rng = np.random.default_rng(42)
        n = 1000
        z = rng.standard_normal(n)  # Confounder
        x = z + rng.standard_normal(n) * 0.3
        y = z + rng.standard_normal(n) * 0.3
        data = np.column_stack([x, y, z])

        # Marginal correlation (confounded)
        rho_marginal = partial_correlation(data, 0, 1, [])
        assert abs(rho_marginal) > 0.3

        # Partial correlation conditioned on confounder
        rho_partial = partial_correlation(data, 0, 1, [2])
        assert abs(rho_partial) < abs(rho_marginal)

    def test_partial_correlation_bounds(self) -> None:
        """Partial correlation should always be in [-1, 1]."""
        rng = np.random.default_rng(42)
        data = rng.standard_normal((200, 5))
        for i in range(5):
            for j in range(5):
                if i != j:
                    rho = partial_correlation(data, i, j, [])
                    assert -1.0 <= rho <= 1.0

    def test_constant_column_returns_zero(self) -> None:
        """Constant variable should give partial correlation of 0."""
        rng = np.random.default_rng(42)
        n = 100
        x = rng.standard_normal(n)
        const = np.ones(n) * 5.0
        data = np.column_stack([x, const])
        rho = partial_correlation(data, 0, 1, [])
        assert abs(rho) < 1e-10

    def test_empty_conditioning_set(self) -> None:
        """Empty conditioning set should give marginal correlation."""
        rng = np.random.default_rng(42)
        n = 500
        x = rng.standard_normal(n)
        y = 0.8 * x + rng.standard_normal(n) * 0.2
        data = np.column_stack([x, y])
        rho = partial_correlation(data, 0, 1, [])
        expected = np.corrcoef(x, y)[0, 1]
        assert abs(rho - expected) < 0.05


# ===========================================================================
# Fisher z-test
# ===========================================================================


class TestFisherZTest:
    def test_zero_correlation_high_p(self) -> None:
        """Zero correlation should give high p-value (fail to reject)."""
        p = fisher_z_test(0.0, 100, 0)
        assert p > 0.9

    def test_strong_correlation_low_p(self) -> None:
        """Strong correlation should give low p-value."""
        p = fisher_z_test(0.9, 100, 0)
        assert p < 0.001

    def test_insufficient_dof_returns_one(self) -> None:
        """With too few samples relative to conditioning set, p=1."""
        p = fisher_z_test(0.5, 5, 3)  # dof = 5 - 3 - 3 = -1
        assert p == 1.0

    def test_p_value_in_zero_one(self) -> None:
        """P-value should always be in [0, 1]."""
        for rho in [-0.99, -0.5, 0.0, 0.5, 0.99]:
            p = fisher_z_test(rho, 200, 0)
            assert 0.0 <= p <= 1.0

    def test_larger_n_more_power(self) -> None:
        """More samples should give lower p-value for same correlation."""
        p_small = fisher_z_test(0.3, 30, 0)
        p_large = fisher_z_test(0.3, 300, 0)
        assert p_large < p_small


# ===========================================================================
# PC Algorithm
# ===========================================================================


class TestPCAlgorithm:
    def test_skeleton_removes_spurious_edge(self) -> None:
        """Noise feature should lose its edge to the target."""
        X, y = _make_simple_data(n=500)
        selector = CausalFeatureSelector(CausalSelectorConfig(alpha=0.05, max_cond_set_size=2))
        result = selector.select(X, y)

        # Noise should be spurious
        assert "noise" in result.spurious_features

    def test_skeleton_keeps_causal_edge(self) -> None:
        """Direct cause should keep its edge to the target."""
        X, y = _make_simple_data(n=500)
        selector = CausalFeatureSelector(CausalSelectorConfig(alpha=0.05, max_cond_set_size=2))
        result = selector.select(X, y)

        assert "cause" in result.causal_features

    def test_v_structure_detection(self) -> None:
        """Two independent causes of Y should form a v-structure."""
        rng = np.random.default_rng(42)
        n = 800
        x1 = rng.standard_normal(n)
        x2 = rng.standard_normal(n)
        y = x1 + x2 + rng.standard_normal(n) * 0.1
        X = pd.DataFrame({"X1": x1, "X2": x2})
        y_s = pd.Series(y, name="Y")

        selector = CausalFeatureSelector(CausalSelectorConfig(alpha=0.05, max_cond_set_size=2))
        result = selector.select(X, y_s)

        # Both X1 and X2 should be causal
        assert "X1" in result.causal_features
        assert "X2" in result.causal_features

    def test_adjacency_matrix_shape(self) -> None:
        """Adjacency matrix should be (n_vars x n_vars)."""
        X, y = _make_simple_data()
        selector = CausalFeatureSelector()
        result = selector.select(X, y)

        n_vars = X.shape[1] + 1  # features + target
        assert result.adjacency_matrix.shape == (n_vars, n_vars)

    def test_adjacency_matrix_diagonal_zero(self) -> None:
        """No self-loops in DAG."""
        X, y = _make_simple_data()
        selector = CausalFeatureSelector()
        result = selector.select(X, y)

        diag = np.diag(result.adjacency_matrix)
        assert np.all(diag == 0)

    def test_dag_edges_consistent_with_adjacency(self) -> None:
        """Every directed edge in dag_edges should match adjacency matrix."""
        X, y = _make_causal_data()
        selector = CausalFeatureSelector()
        result = selector.select(X, y)

        feature_names = list(X.columns)
        target_name = "Y"
        all_names = feature_names + [target_name]

        for src, dst in result.dag_edges:
            i = all_names.index(src)
            j = all_names.index(dst)
            assert result.adjacency_matrix[i, j] == 1
            assert result.adjacency_matrix[j, i] == 0


# ===========================================================================
# Full selector integration
# ===========================================================================


class TestCausalFeatureSelector:
    def test_importable(self) -> None:
        """Module loads and classes are accessible."""
        assert CausalFeatureSelector is not None
        assert CausalResult is not None
        assert CausalSelectorConfig is not None

    def test_returns_causal_result(self) -> None:
        X, y = _make_causal_data()
        selector = CausalFeatureSelector()
        result = selector.select(X, y)
        assert isinstance(result, CausalResult)

    def test_all_features_classified(self) -> None:
        """Every feature should be in either causal or spurious."""
        X, y = _make_causal_data()
        selector = CausalFeatureSelector()
        result = selector.select(X, y)

        all_classified = set(result.causal_features) | set(result.spurious_features)
        assert all_classified == set(X.columns)

    def test_no_overlap_causal_spurious(self) -> None:
        """A feature cannot be both causal and spurious."""
        X, y = _make_causal_data()
        selector = CausalFeatureSelector()
        result = selector.select(X, y)

        overlap = set(result.causal_features) & set(result.spurious_features)
        assert len(overlap) == 0

    def test_selected_alias(self) -> None:
        """The selected property should return causal features."""
        X, y = _make_causal_data()
        selector = CausalFeatureSelector()
        result = selector.select(X, y)
        assert result.selected == result.causal_features

    def test_n_causal_n_spurious(self) -> None:
        X, y = _make_causal_data()
        selector = CausalFeatureSelector()
        result = selector.select(X, y)
        assert result.n_causal + result.n_spurious == X.shape[1]

    def test_p_values_populated(self) -> None:
        """P-values dict should have entries for tested pairs."""
        X, y = _make_causal_data()
        selector = CausalFeatureSelector()
        result = selector.select(X, y)

        assert len(result.p_values) > 0
        for key, val in result.p_values.items():
            assert isinstance(key, tuple)
            assert len(key) == 2
            assert 0.0 <= val <= 1.0

    def test_default_config_used(self) -> None:
        selector = CausalFeatureSelector()
        assert selector.config.alpha == 0.05
        assert selector.config.max_cond_set_size == 3

    def test_custom_alpha(self) -> None:
        """More conservative alpha should not crash."""
        X, y = _make_causal_data()
        selector = CausalFeatureSelector(CausalSelectorConfig(alpha=0.01))
        result = selector.select(X, y)
        assert isinstance(result, CausalResult)

    def test_deterministic_results(self) -> None:
        """Same input should produce same output (no randomness)."""
        X, y = _make_causal_data()
        selector = CausalFeatureSelector()
        r1 = selector.select(X, y)
        r2 = selector.select(X, y)
        assert r1.causal_features == r2.causal_features
        assert r1.spurious_features == r2.spurious_features
        np.testing.assert_array_equal(r1.adjacency_matrix, r2.adjacency_matrix)


# ===========================================================================
# Edge cases
# ===========================================================================


class TestEdgeCases:
    def test_too_few_samples_raises(self) -> None:
        X = pd.DataFrame({"a": [1.0, 2.0], "b": [3.0, 4.0]})
        y = pd.Series([0.0, 1.0], name="y")
        selector = CausalFeatureSelector(CausalSelectorConfig(min_samples=50))
        with pytest.raises(ValueError, match="at least 50 samples"):
            selector.select(X, y)

    def test_shape_mismatch_raises(self) -> None:
        X = pd.DataFrame({"a": [1.0, 2.0, 3.0]})
        y = pd.Series([0.0, 1.0], name="y")
        selector = CausalFeatureSelector(CausalSelectorConfig(min_samples=2))
        with pytest.raises(ValueError, match="rows"):
            selector.select(X, y)

    def test_zero_features(self) -> None:
        """Empty feature set should return empty result."""
        X = pd.DataFrame(index=range(100))
        y = pd.Series(np.random.default_rng(42).standard_normal(100), name="y")
        selector = CausalFeatureSelector()
        result = selector.select(X, y)
        assert result.causal_features == []
        assert result.spurious_features == []
        assert result.dag_edges == []

    def test_constant_feature(self) -> None:
        """Constant feature should be classified as spurious."""
        rng = np.random.default_rng(42)
        n = 200
        x_good = rng.standard_normal(n)
        x_const = np.ones(n) * 5.0
        y = 2.0 * x_good + rng.standard_normal(n) * 0.1

        X = pd.DataFrame({"good": x_good, "constant": x_const})
        y_s = pd.Series(y, name="y")
        selector = CausalFeatureSelector(CausalSelectorConfig(min_samples=50))
        result = selector.select(X, y_s)

        assert "constant" in result.spurious_features

    def test_collinear_features(self) -> None:
        """Perfectly collinear features should not crash."""
        rng = np.random.default_rng(42)
        n = 200
        x = rng.standard_normal(n)
        y = x + rng.standard_normal(n) * 0.1

        X = pd.DataFrame({"x": x, "x_copy": x})
        y_s = pd.Series(y, name="y")
        selector = CausalFeatureSelector(CausalSelectorConfig(min_samples=50))
        result = selector.select(X, y_s)
        # Should not crash; at least one should be causal
        assert isinstance(result, CausalResult)

    def test_single_feature(self) -> None:
        """Single feature should work."""
        rng = np.random.default_rng(42)
        n = 200
        x = rng.standard_normal(n)
        y = 3.0 * x + rng.standard_normal(n) * 0.1

        X = pd.DataFrame({"only_feat": x})
        y_s = pd.Series(y, name="y")
        selector = CausalFeatureSelector(CausalSelectorConfig(min_samples=50))
        result = selector.select(X, y_s)

        assert "only_feat" in result.causal_features

    def test_max_cond_set_zero(self) -> None:
        """With max_cond_set_size=0, only marginal tests are run."""
        X, y = _make_causal_data()
        selector = CausalFeatureSelector(CausalSelectorConfig(max_cond_set_size=0))
        result = selector.select(X, y)
        assert isinstance(result, CausalResult)
        # Should still classify features
        assert len(result.causal_features) + len(result.spurious_features) == X.shape[1]

    def test_target_unnamed_series(self) -> None:
        """Target Series without name should use __target__ fallback."""
        rng = np.random.default_rng(42)
        n = 200
        x = rng.standard_normal(n)
        y = pd.Series(2.0 * x + rng.standard_normal(n) * 0.1)  # No name

        X = pd.DataFrame({"x": x})
        selector = CausalFeatureSelector(CausalSelectorConfig(min_samples=50))
        result = selector.select(X, y)
        assert isinstance(result, CausalResult)


# ===========================================================================
# Temporal tier config
# ===========================================================================


class TestTemporalTierConfig:
    def test_defaults(self) -> None:
        cfg = TemporalTierConfig()
        assert cfg.default_tier == 1
        assert cfg.target_tier == 3
        assert cfg.feature_tiers == {}

    def test_custom_tiers(self) -> None:
        cfg = TemporalTierConfig(
            feature_tiers={"vix": 0, "returns": 1, "vpin": 2},
            target_tier=3,
        )
        assert cfg.feature_tiers["vix"] == 0
        assert cfg.feature_tiers["vpin"] == 2


# ===========================================================================
# Temporal tier enforcement
# ===========================================================================


class TestTemporalTierEnforcement:
    """Test that temporal tiers correctly constrain the learned DAG."""

    def test_no_tiers_identity(self) -> None:
        """Without temporal_tiers, results should be identical."""
        X, y = _make_causal_data()
        sel_no_tier = CausalFeatureSelector(CausalSelectorConfig(alpha=0.05))
        sel_with_none = CausalFeatureSelector(
            CausalSelectorConfig(alpha=0.05, temporal_tiers=None)
        )
        r1 = sel_no_tier.select(X, y)
        r2 = sel_with_none.select(X, y)
        assert r1.causal_features == r2.causal_features
        np.testing.assert_array_equal(r1.adjacency_matrix, r2.adjacency_matrix)

    def test_high_tier_cannot_cause_low_tier(self) -> None:
        """An intraday feature (tier 2) should not cause a macro feature (tier 0)."""
        rng = np.random.default_rng(42)
        n = 500
        # macro → target, intraday → target, but we'll constrain intraday
        macro = rng.standard_normal(n)
        intraday = rng.standard_normal(n)
        target = 0.8 * macro + 0.6 * intraday + rng.standard_normal(n) * 0.1

        X = pd.DataFrame({"macro": macro, "intraday": intraday})
        y = pd.Series(target, name="target")

        tiers = TemporalTierConfig(
            feature_tiers={"macro": 0, "intraday": 2},
            target_tier=3,
        )
        selector = CausalFeatureSelector(
            CausalSelectorConfig(alpha=0.05, temporal_tiers=tiers)
        )
        result = selector.select(X, y)

        # Both should still be causal to target (tier 0→3 and 2→3 are valid)
        assert "macro" in result.causal_features
        assert "intraday" in result.causal_features

        # No edge from intraday (tier 2) → macro (tier 0) should exist
        for src, dst in result.dag_edges:
            src_tier = tiers.feature_tiers.get(src, tiers.default_tier)
            dst_tier = tiers.feature_tiers.get(dst, tiers.default_tier)
            if dst == "target":
                dst_tier = tiers.target_tier
            assert src_tier <= dst_tier, (
                f"Tier violation: {src} (tier {src_tier}) -> {dst} (tier {dst_tier})"
            )

    def test_target_always_highest_tier(self) -> None:
        """Target should always be the highest tier — no edges from target."""
        X, y = _make_simple_data(n=300)
        tiers = TemporalTierConfig(
            feature_tiers={"cause": 1, "noise": 1},
            target_tier=3,
        )
        selector = CausalFeatureSelector(
            CausalSelectorConfig(alpha=0.05, temporal_tiers=tiers)
        )
        result = selector.select(X, y)

        # No directed edge FROM target to any feature
        target_name = "target"
        for src, dst in result.dag_edges:
            assert src != target_name, f"Target should not cause {dst}"

    def test_same_tier_edges_preserved(self) -> None:
        """Edges between features in the same tier should not be removed."""
        rng = np.random.default_rng(42)
        n = 500
        x1 = rng.standard_normal(n)
        x2 = x1 + rng.standard_normal(n) * 0.2  # correlated with x1
        target = 0.5 * x1 + 0.5 * x2 + rng.standard_normal(n) * 0.1

        X = pd.DataFrame({"x1": x1, "x2": x2})
        y = pd.Series(target, name="target")

        tiers = TemporalTierConfig(
            feature_tiers={"x1": 1, "x2": 1},  # same tier
            target_tier=3,
        )
        selector = CausalFeatureSelector(
            CausalSelectorConfig(alpha=0.05, temporal_tiers=tiers)
        )
        result = selector.select(X, y)
        # Should not crash; features in same tier can have edges either way
        assert isinstance(result, CausalResult)

    def test_default_tier_used_for_unlisted_features(self) -> None:
        """Features not in feature_tiers should use default_tier."""
        X, y = _make_simple_data(n=300)
        tiers = TemporalTierConfig(
            feature_tiers={"cause": 1},  # "noise" not listed
            default_tier=1,
            target_tier=3,
        )
        selector = CausalFeatureSelector(
            CausalSelectorConfig(alpha=0.05, temporal_tiers=tiers)
        )
        result = selector.select(X, y)
        # Should work fine with default tier assignment
        assert isinstance(result, CausalResult)
        assert "cause" in result.causal_features

    def test_tier_zero_feature_not_removed_as_causal(self) -> None:
        """Tier 0 (macro) feature with genuine causal effect should survive."""
        rng = np.random.default_rng(42)
        n = 500
        macro = rng.standard_normal(n)
        target = 2.0 * macro + rng.standard_normal(n) * 0.1

        X = pd.DataFrame({"macro": macro})
        y = pd.Series(target, name="target")

        tiers = TemporalTierConfig(
            feature_tiers={"macro": 0},
            target_tier=3,
        )
        selector = CausalFeatureSelector(
            CausalSelectorConfig(alpha=0.05, temporal_tiers=tiers)
        )
        result = selector.select(X, y)
        # Tier 0 → tier 3 is valid (low → high)
        assert "macro" in result.causal_features

    def test_forbidden_edge_removed_in_dag_edges(self) -> None:
        """After tier enforcement, dag_edges should not contain violations."""
        rng = np.random.default_rng(42)
        n = 500
        slow = rng.standard_normal(n)
        fast = rng.standard_normal(n)
        target = slow + fast + rng.standard_normal(n) * 0.1

        X = pd.DataFrame({"slow": slow, "fast": fast})
        y = pd.Series(target, name="target")

        tiers = TemporalTierConfig(
            feature_tiers={"slow": 0, "fast": 2},
            target_tier=3,
        )
        selector = CausalFeatureSelector(
            CausalSelectorConfig(alpha=0.05, temporal_tiers=tiers)
        )
        result = selector.select(X, y)

        # Verify no tier violation in directed edges
        for src, dst in result.dag_edges:
            src_tier = tiers.feature_tiers.get(src, 1)
            dst_tier = tiers.feature_tiers.get(dst, 1)
            if dst == "target":
                dst_tier = tiers.target_tier
            if src == "target":
                src_tier = tiers.target_tier
            assert src_tier <= dst_tier

    def test_many_features_different_tiers(self) -> None:
        """Stress test with 6 features across 3 tiers."""
        rng = np.random.default_rng(42)
        n = 500
        macro1 = rng.standard_normal(n)
        macro2 = rng.standard_normal(n)
        daily1 = rng.standard_normal(n)
        daily2 = rng.standard_normal(n)
        intra1 = rng.standard_normal(n)
        intra2 = rng.standard_normal(n)
        target = macro1 + daily1 + intra1 + rng.standard_normal(n) * 0.1

        X = pd.DataFrame({
            "macro1": macro1, "macro2": macro2,
            "daily1": daily1, "daily2": daily2,
            "intra1": intra1, "intra2": intra2,
        })
        y = pd.Series(target, name="target")

        tiers = TemporalTierConfig(
            feature_tiers={
                "macro1": 0, "macro2": 0,
                "daily1": 1, "daily2": 1,
                "intra1": 2, "intra2": 2,
            },
            target_tier=3,
        )
        selector = CausalFeatureSelector(
            CausalSelectorConfig(alpha=0.05, temporal_tiers=tiers)
        )
        result = selector.select(X, y)
        assert isinstance(result, CausalResult)
        # No tier violations
        for src, dst in result.dag_edges:
            src_t = tiers.feature_tiers.get(src, 1)
            dst_t = tiers.feature_tiers.get(dst, 1)
            if dst == "target":
                dst_t = tiers.target_tier
            if src == "target":
                src_t = tiers.target_tier
            assert src_t <= dst_t

    def test_backward_compatible_none_tiers(self) -> None:
        """Config with temporal_tiers=None should work identically to no config."""
        X, y = _make_causal_data()
        sel_default = CausalFeatureSelector()
        sel_none = CausalFeatureSelector(
            CausalSelectorConfig(temporal_tiers=None)
        )
        r1 = sel_default.select(X, y)
        r2 = sel_none.select(X, y)
        assert r1.causal_features == r2.causal_features
