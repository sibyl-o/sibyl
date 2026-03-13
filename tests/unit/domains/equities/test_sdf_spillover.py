"""Tests for SDF cross-domain spillover analyzer."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.domains.equities.sdf_spillover import (
    SDFSpilloverAnalyzer,
    SDFSpilloverConfig,
    SpilloverResult,
)

# ------------------------------------------------------------------ #
#  Config tests                                                       #
# ------------------------------------------------------------------ #


class TestSDFSpilloverConfig:
    def test_defaults(self):
        cfg = SDFSpilloverConfig()
        assert cfg.domains == ("crypto", "rates", "commodities", "fx")
        assert cfg.lookback == 252
        assert cfg.var_lags == 5
        assert cfg.spillover_horizon == 10

    def test_custom(self):
        cfg = SDFSpilloverConfig(
            domains=("a", "b"),
            lookback=100,
            var_lags=3,
            spillover_horizon=5,
        )
        assert cfg.domains == ("a", "b")
        assert cfg.lookback == 100
        assert cfg.var_lags == 3
        assert cfg.spillover_horizon == 5

    def test_frozen(self):
        cfg = SDFSpilloverConfig()
        with pytest.raises(AttributeError):
            cfg.lookback = 100  # type: ignore[misc]


# ------------------------------------------------------------------ #
#  Helpers                                                            #
# ------------------------------------------------------------------ #


def _make_returns(
    n: int = 300, k: int = 4, seed: int = 42
) -> dict[str, np.ndarray]:
    """Generate synthetic uncorrelated return series."""
    rng = np.random.default_rng(seed)
    domains = [f"domain_{i}" for i in range(k)]
    return {d: rng.standard_normal(n) * 0.01 for d in domains}


def _make_leading_returns(
    n: int = 300, seed: int = 42
) -> dict[str, np.ndarray]:
    """Generate returns where domain A leads domain B by one period."""
    rng = np.random.default_rng(seed)
    shocks_a = rng.standard_normal(n) * 0.02
    noise_b = rng.standard_normal(n) * 0.005

    a = shocks_a.copy()
    b = np.zeros(n)
    b[1:] = 0.8 * shocks_a[:-1] + noise_b[1:]
    b[0] = noise_b[0]

    return {"A": a, "B": b}


# ------------------------------------------------------------------ #
#  SpilloverResult tests                                              #
# ------------------------------------------------------------------ #


class TestSpilloverResult:
    def test_dataclass_fields(self):
        r = SpilloverResult(
            spillover_index=25.0,
            directional={"a": {"a": 75.0, "b": 25.0}},
            net_spillover={"a": 5.0, "b": -5.0},
            dominant_channel="a",
        )
        assert r.spillover_index == 25.0
        assert r.dominant_channel == "a"


# ------------------------------------------------------------------ #
#  Analyzer construction                                              #
# ------------------------------------------------------------------ #


class TestAnalyzerInit:
    def test_default_config(self):
        analyzer = SDFSpilloverAnalyzer()
        assert analyzer.config.var_lags == 5

    def test_custom_config(self):
        cfg = SDFSpilloverConfig(var_lags=3)
        analyzer = SDFSpilloverAnalyzer(config=cfg)
        assert analyzer.config.var_lags == 3


# ------------------------------------------------------------------ #
#  Core compute tests                                                 #
# ------------------------------------------------------------------ #


class TestComputeBasic:
    def test_spillover_index_range(self):
        """Spillover index must be in [0, 100]."""
        returns = _make_returns(n=200, k=4)
        analyzer = SDFSpilloverAnalyzer(
            SDFSpilloverConfig(var_lags=2, spillover_horizon=5)
        )
        result = analyzer.compute(returns)
        assert 0.0 <= result.spillover_index <= 100.0

    def test_directional_has_correct_domains(self):
        returns = _make_returns(n=200, k=3)
        analyzer = SDFSpilloverAnalyzer(
            SDFSpilloverConfig(var_lags=2, spillover_horizon=5)
        )
        result = analyzer.compute(returns)
        domains = list(returns.keys())
        for from_d in domains:
            assert from_d in result.directional
            for to_d in domains:
                assert to_d in result.directional[from_d]

    def test_net_spillover_sums_near_zero(self):
        """Net spillover across all domains should sum to approximately 0."""
        returns = _make_returns(n=300, k=4)
        analyzer = SDFSpilloverAnalyzer(
            SDFSpilloverConfig(var_lags=2, spillover_horizon=5)
        )
        result = analyzer.compute(returns)
        total_net = sum(result.net_spillover.values())
        assert abs(total_net) < 1e-6

    def test_dominant_channel_is_valid_domain(self):
        returns = _make_returns(n=200, k=4)
        analyzer = SDFSpilloverAnalyzer(
            SDFSpilloverConfig(var_lags=2, spillover_horizon=5)
        )
        result = analyzer.compute(returns)
        assert result.dominant_channel in returns

    def test_result_is_spillover_result(self):
        returns = _make_returns(n=200, k=3)
        analyzer = SDFSpilloverAnalyzer(
            SDFSpilloverConfig(var_lags=2, spillover_horizon=5)
        )
        result = analyzer.compute(returns)
        assert isinstance(result, SpilloverResult)


# ------------------------------------------------------------------ #
#  VAR fitting                                                        #
# ------------------------------------------------------------------ #


class TestVARFit:
    def test_coefficients_finite(self):
        data = np.random.default_rng(42).standard_normal((100, 3)) * 0.01
        analyzer = SDFSpilloverAnalyzer()
        coeffs, cov = analyzer._fit_var(data, lags=2)
        assert np.all(np.isfinite(coeffs))
        assert np.all(np.isfinite(cov))

    def test_coefficient_shape(self):
        K, lags = 3, 4
        data = np.random.default_rng(42).standard_normal((100, K)) * 0.01
        analyzer = SDFSpilloverAnalyzer()
        coeffs, cov = analyzer._fit_var(data, lags=lags)
        assert coeffs.shape == (K, K * lags + 1)
        assert cov.shape == (K, K)

    def test_residual_covariance_symmetric(self):
        data = np.random.default_rng(42).standard_normal((100, 3)) * 0.01
        analyzer = SDFSpilloverAnalyzer()
        _, cov = analyzer._fit_var(data, lags=2)
        np.testing.assert_allclose(cov, cov.T, atol=1e-12)


# ------------------------------------------------------------------ #
#  FEVD tests                                                         #
# ------------------------------------------------------------------ #


class TestFEVD:
    def test_rows_sum_to_one(self):
        """Each row of the FEVD matrix must sum to 1.0."""
        data = np.random.default_rng(42).standard_normal((200, 3)) * 0.01
        analyzer = SDFSpilloverAnalyzer()
        coeffs, cov = analyzer._fit_var(data, lags=3)
        fevd = analyzer._forecast_error_variance_decomposition(
            coeffs, cov, horizon=10
        )
        row_sums = fevd.sum(axis=1)
        np.testing.assert_allclose(row_sums, 1.0, atol=1e-10)

    def test_fevd_non_negative(self):
        data = np.random.default_rng(42).standard_normal((200, 3)) * 0.01
        analyzer = SDFSpilloverAnalyzer()
        coeffs, cov = analyzer._fit_var(data, lags=3)
        fevd = analyzer._forecast_error_variance_decomposition(
            coeffs, cov, horizon=10
        )
        assert np.all(fevd >= -1e-12)

    def test_fevd_shape(self):
        K = 4
        data = np.random.default_rng(42).standard_normal((200, K)) * 0.01
        analyzer = SDFSpilloverAnalyzer()
        coeffs, cov = analyzer._fit_var(data, lags=2)
        fevd = analyzer._forecast_error_variance_decomposition(
            coeffs, cov, horizon=5
        )
        assert fevd.shape == (K, K)


# ------------------------------------------------------------------ #
#  Edge cases                                                         #
# ------------------------------------------------------------------ #


class TestEdgeCases:
    def test_single_domain_zero_spillover(self):
        """Single domain should produce spillover index of exactly 0."""
        returns = {"only": np.random.default_rng(42).standard_normal(100)}
        analyzer = SDFSpilloverAnalyzer(
            SDFSpilloverConfig(var_lags=2, spillover_horizon=5)
        )
        result = analyzer.compute(returns)
        assert result.spillover_index == 0.0
        assert result.dominant_channel == "only"
        assert result.net_spillover["only"] == 0.0

    def test_two_domains(self):
        """Two domains should work with a valid result."""
        rng = np.random.default_rng(42)
        returns = {
            "a": rng.standard_normal(100) * 0.01,
            "b": rng.standard_normal(100) * 0.01,
        }
        analyzer = SDFSpilloverAnalyzer(
            SDFSpilloverConfig(var_lags=2, spillover_horizon=5)
        )
        result = analyzer.compute(returns)
        assert 0.0 <= result.spillover_index <= 100.0
        assert len(result.net_spillover) == 2

    def test_identical_returns(self):
        """Identical return series (with small noise for stability)."""
        rng = np.random.default_rng(42)
        base = rng.standard_normal(200) * 0.01
        returns = {
            "a": base + rng.standard_normal(200) * 1e-8,
            "b": base + rng.standard_normal(200) * 1e-8,
        }
        analyzer = SDFSpilloverAnalyzer(
            SDFSpilloverConfig(var_lags=2, spillover_horizon=5)
        )
        result = analyzer.compute(returns)
        # Highly correlated series should show high spillover
        assert result.spillover_index >= 0.0

    def test_minimum_observations(self):
        """Just enough observations for the VAR to fit."""
        lags = 2
        n = lags + 2  # minimum
        rng = np.random.default_rng(42)
        returns = {
            "a": rng.standard_normal(n) * 0.01,
            "b": rng.standard_normal(n) * 0.01,
        }
        analyzer = SDFSpilloverAnalyzer(
            SDFSpilloverConfig(var_lags=lags, spillover_horizon=3)
        )
        result = analyzer.compute(returns)
        assert 0.0 <= result.spillover_index <= 100.0

    def test_too_few_observations_raises(self):
        lags = 5
        n = lags + 1  # one short
        rng = np.random.default_rng(42)
        returns = {
            "a": rng.standard_normal(n),
            "b": rng.standard_normal(n),
        }
        analyzer = SDFSpilloverAnalyzer(
            SDFSpilloverConfig(var_lags=lags)
        )
        with pytest.raises(ValueError, match="at least"):
            analyzer.compute(returns)

    def test_mismatched_lengths_raises(self):
        returns = {
            "a": np.ones(100),
            "b": np.ones(50),
        }
        analyzer = SDFSpilloverAnalyzer()
        with pytest.raises(ValueError, match="same length"):
            analyzer.compute(returns)

    def test_empty_returns_raises(self):
        analyzer = SDFSpilloverAnalyzer()
        with pytest.raises(ValueError, match="(?i)at least one"):
            analyzer.compute({})


# ------------------------------------------------------------------ #
#  Known structure: leading domain                                     #
# ------------------------------------------------------------------ #


class TestKnownStructure:
    def test_leading_domain_has_higher_spillover(self):
        """If A leads B, spillover A->B should exceed B->A."""
        returns = _make_leading_returns(n=500, seed=42)
        analyzer = SDFSpilloverAnalyzer(
            SDFSpilloverConfig(var_lags=3, spillover_horizon=10)
        )
        result = analyzer.compute(returns)

        # A->B = directional["A"]["B"]
        a_to_b = result.directional["A"]["B"]
        # B->A = directional["B"]["A"]
        b_to_a = result.directional["B"]["A"]
        assert a_to_b > b_to_a, (
            f"A->B ({a_to_b:.2f}) should exceed B->A ({b_to_a:.2f})"
        )

    def test_leading_domain_is_net_transmitter(self):
        """Domain A should be a net transmitter when it leads B."""
        returns = _make_leading_returns(n=500, seed=42)
        analyzer = SDFSpilloverAnalyzer(
            SDFSpilloverConfig(var_lags=3, spillover_horizon=10)
        )
        result = analyzer.compute(returns)
        assert result.net_spillover["A"] > 0
        assert result.net_spillover["B"] < 0

    def test_lookback_truncation(self):
        """Lookback shorter than data should still work."""
        returns = _make_returns(n=500, k=3)
        analyzer = SDFSpilloverAnalyzer(
            SDFSpilloverConfig(var_lags=2, spillover_horizon=5, lookback=100)
        )
        result = analyzer.compute(returns)
        assert 0.0 <= result.spillover_index <= 100.0

    def test_spillover_index_computation(self):
        """Verify spillover index formula directly."""
        analyzer = SDFSpilloverAnalyzer()
        # Construct a known FEVD matrix
        # 2x2: diagonal = 0.8 each, off-diagonal = 0.2 each
        fevd = np.array([[0.8, 0.2], [0.2, 0.8]])
        idx = analyzer._spillover_index(fevd)
        # off-diagonal sum = 0.4, total = 2.0
        expected = 0.4 / 2.0 * 100.0  # 20.0
        assert abs(idx - expected) < 1e-10
