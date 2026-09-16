"""Tests for economics distribution model (CDF-based bracket pricing)."""

from __future__ import annotations

import math

import pytest

from sibyl.domains.economics.distribution_model import (
    DistributionModel,
    IndicatorDistribution,
    _normal_cdf,
    _poisson_cdf,
)


class TestNormalCDF:
    def test_cdf_at_mean_is_half(self):
        assert abs(_normal_cdf(0.0, 0.0, 1.0) - 0.5) < 0.001

    def test_cdf_far_right_is_one(self):
        assert _normal_cdf(10.0, 0.0, 1.0) > 0.999

    def test_cdf_far_left_is_zero(self):
        assert _normal_cdf(-10.0, 0.0, 1.0) < 0.001

    def test_cdf_with_custom_mu_sigma(self):
        # P(X ≤ 3.5) for Normal(3.0, 0.5)
        p = _normal_cdf(3.5, 3.0, 0.5)
        assert 0.8 < p < 0.9  # ~84%

    def test_cdf_zero_sigma(self):
        assert _normal_cdf(5.0, 3.0, 0.0) == 1.0
        assert _normal_cdf(2.0, 3.0, 0.0) == 0.0


class TestPoissonCDF:
    def test_poisson_cdf_zero(self):
        # P(X ≤ 0) for Poisson(2.0) = e^{-2} ≈ 0.135
        p = _poisson_cdf(0, 2.0)
        assert abs(p - math.exp(-2.0)) < 0.001

    def test_poisson_cdf_large_k(self):
        # P(X ≤ 10) for Poisson(2.0) ≈ 1.0
        assert _poisson_cdf(10, 2.0) > 0.999

    def test_poisson_cdf_negative_k(self):
        assert _poisson_cdf(-1, 2.0) == 0.0

    def test_poisson_cdf_zero_lambda(self):
        assert _poisson_cdf(0, 0.0) == 1.0
        assert _poisson_cdf(-1, 0.0) == 0.0


class TestDistributionModel:
    @pytest.fixture
    def model(self):
        return DistributionModel()

    def test_set_estimate(self, model):
        model.set_estimate("CPI", mu=3.2, sigma=0.12)
        dist = model.get_distribution("CPI")
        assert dist is not None
        assert dist.mu == 3.2
        assert dist.sigma == 0.12
        assert dist.dist_type == "normal"

    def test_set_estimate_rate_cuts_is_poisson(self, model):
        model.set_estimate("RATE_CUTS", mu=2.5)
        dist = model.get_distribution("RATE_CUTS")
        assert dist is not None
        assert dist.dist_type == "poisson"

    def test_default_sigma_applied(self, model):
        model.set_estimate("CPI", mu=3.0)
        dist = model.get_distribution("CPI")
        assert dist.sigma == 0.12  # Default from _DEFAULT_SIGMA

    def test_price_above_below_complement(self, model):
        model.set_estimate("CPI", mu=3.0, sigma=0.15)
        p_above = model.price_above("CPI", 3.5)
        p_below = model.price_below("CPI", 3.5)
        # price_above + price_below should sum to exactly 1.0
        # (only deviate due to 0.01-0.99 clamping at extremes)
        assert abs(p_above + p_below - 1.0) < 0.001

    def test_price_above_symmetric(self, model):
        model.set_estimate("CPI", mu=3.0, sigma=0.15)
        # At the mean, P(above) should be ~50%
        p = model.price_above("CPI", 3.0)
        assert abs(p - 0.5) < 0.02

    def test_price_above_far_threshold(self, model):
        model.set_estimate("CPI", mu=3.0, sigma=0.15)
        # Far above mean → low probability
        p = model.price_above("CPI", 5.0)
        assert p < 0.05

    def test_price_bracket(self, model):
        model.set_estimate("CPI", mu=3.0, sigma=0.15)
        p = model.price_bracket("CPI", 2.8, 3.2)
        # Bracket around mean should have substantial probability
        assert p > 0.3

    def test_price_bracket_full_range(self, model):
        model.set_estimate("CPI", mu=3.0, sigma=0.15)
        # Very wide bracket should be ~1.0
        p = model.price_bracket("CPI", -10.0, 100.0)
        assert p > 0.95

    def test_price_bracket_narrow(self, model):
        model.set_estimate("CPI", mu=3.0, sigma=0.15)
        # Very narrow bracket far from mean → small probability
        p = model.price_bracket("CPI", 4.0, 4.01)
        assert p < 0.1

    def test_poisson_price_above(self, model):
        model.set_estimate("RATE_CUTS", mu=2.0)
        # P(cuts > 3) for Poisson(2)
        p = model.price_above("RATE_CUTS", 3)
        assert 0.0 < p < 0.5

    def test_poisson_price_bracket(self, model):
        model.set_estimate("RATE_CUTS", mu=3.0)
        # P(2 < X ≤ 4) for Poisson(3)
        p = model.price_bracket("RATE_CUTS", 2, 4)
        assert 0.0 < p < 1.0

    def test_get_confidence_narrow_sigma(self, model):
        model.set_estimate("CPI", mu=3.0, sigma=0.06)  # Half of default 0.12
        c = model.get_confidence("CPI")
        # Narrow sigma → higher confidence
        assert c > 0.5

    def test_get_confidence_wide_sigma(self, model):
        model.set_estimate("CPI", mu=3.0, sigma=0.24)  # Double the default
        c = model.get_confidence("CPI")
        # Wide sigma → lower confidence
        assert c < 0.5

    def test_default_distribution(self, model):
        # Should create default distribution when not explicitly set
        p = model.price_above("GDP", 2.0)
        assert 0.01 <= p <= 0.99


class TestSetEstimateFromFeatures:
    @pytest.fixture
    def model(self):
        return DistributionModel()

    def test_cpi_from_nowcast(self, model):
        features = {"cpinow_mom_estimate": 0.31}
        model.set_estimate_from_features("CPI", features)
        dist = model.get_distribution("CPI")
        assert dist.mu == 0.31
        # Nowcast reduces sigma by 0.7x
        assert dist.sigma < 0.12

    def test_gdp_from_gdpnow(self, model):
        features = {"gdpnow_estimate": 2.8}
        model.set_estimate_from_features("GDP", features)
        dist = model.get_distribution("GDP")
        assert dist.mu == 2.8

    def test_payrolls_from_consensus(self, model):
        features = {"consensus_estimate": 200.0}
        model.set_estimate_from_features("PAYROLLS", features)
        dist = model.get_distribution("PAYROLLS")
        assert dist.mu == 200.0

    def test_rate_cuts_from_fedwatch(self, model):
        features = {"fedwatch_year_end_cuts": 3.5}
        model.set_estimate_from_features("RATE_CUTS", features)
        dist = model.get_distribution("RATE_CUTS")
        assert dist.mu == 3.5
        assert dist.dist_type == "poisson"

    def test_fallback_to_default(self, model):
        features = {}  # No relevant features
        model.set_estimate_from_features("CPI", features)
        dist = model.get_distribution("CPI")
        assert dist.mu == 0.2  # _DEFAULT_MU["CPI"]


class TestIndicatorDistribution:
    def test_zero_sigma_gets_default(self):
        dist = IndicatorDistribution("CPI", mu=3.0, sigma=0.0)
        assert dist.sigma > 0  # Should use default

    def test_positive_sigma_preserved(self):
        dist = IndicatorDistribution("CPI", mu=3.0, sigma=0.2)
        assert dist.sigma == 0.2


class TestNaNGuard:
    """The 2026-08 prod-rescued guard: degenerate params must price 0.5, not 0.99.

    Without the guard, min(0.99, nan) evaluates to 0.99 (Python's min keeps the
    first operand when the NaN comparison is False), so garbage parameters
    produced a maximally-CONFIDENT price. Rescued from a gmk-local hotfix.
    """

    def test_nan_mu_prices_uninformative_not_confident(self, caplog):
        model = DistributionModel()
        model.set_estimate("CPI", float("nan"), 0.2)
        with caplog.at_level("WARNING"):
            p = model.price_above("CPI", 3.5)
        assert p == 0.5
        assert "falling back to uninformative 0.5" in caplog.text

    def test_nan_mu_price_below_symmetric(self):
        model = DistributionModel()
        model.set_estimate("CPI", float("nan"), 0.2)
        assert model.price_below("CPI", 3.5) == 0.5

    def test_poisson_nan_mu_guarded(self):
        model = DistributionModel()
        model.set_estimate("RATE_CUTS", float("nan"), 1.0)
        model.get_distribution("RATE_CUTS").dist_type = "poisson"
        p = model.price_above("RATE_CUTS", 2)
        assert p == 0.5

    def test_healthy_params_unchanged(self):
        model = DistributionModel()
        model.set_estimate("CPI", 3.0, 0.2)
        p = model.price_above("CPI", 3.5)
        assert 0.01 <= p <= 0.99
        assert not math.isnan(p)
        assert p != 0.5  # a real distribution prices away from the fallback

    def test_nan_sigma_gets_floor_confidence_not_max(self, caplog):
        # OpenAI (panel of #1790): min(0.85, nan) == 0.85 — a NaN sigma shipped
        # MAXIMUM confidence alongside a price already rescued to 0.5.
        model = DistributionModel()
        model.set_estimate("CPI", 3.0, float("nan"))
        with caplog.at_level("WARNING"):
            conf = model.get_confidence("CPI")
        assert conf == 0.15
        assert "floor confidence" in caplog.text

    def test_price_bracket_nan_is_loud(self, caplog):
        model = DistributionModel()
        model.set_estimate("CPI", float("nan"), 0.2)
        with caplog.at_level("WARNING"):
            p = model.price_bracket("CPI", 3.0, 3.5)
        assert p == 0.5
        assert "price_bracket" in caplog.text
