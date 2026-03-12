"""Tests for BAW American option pricer."""

from __future__ import annotations

import math

import pytest

from sibyl.domains.crypto.american_pricer import (
    BAWPricer,
    BAWResult,
    _norm_cdf,
    _norm_pdf,
)


# -------------------------------------------------------------------
# Fixtures
# -------------------------------------------------------------------


@pytest.fixture
def pricer() -> BAWPricer:
    return BAWPricer(risk_free_rate=0.05)


# ===================================================================
# Normal CDF/PDF helpers
# ===================================================================


class TestNormalHelpers:
    def test_norm_cdf_zero(self) -> None:
        assert abs(_norm_cdf(0.0) - 0.5) < 1e-10

    def test_norm_cdf_large_positive(self) -> None:
        assert _norm_cdf(5.0) > 0.999

    def test_norm_cdf_large_negative(self) -> None:
        assert _norm_cdf(-5.0) < 0.001

    def test_norm_cdf_symmetry(self) -> None:
        for x in [0.5, 1.0, 2.0, 3.0]:
            assert abs(_norm_cdf(x) + _norm_cdf(-x) - 1.0) < 1e-10

    def test_norm_pdf_peak(self) -> None:
        """PDF peak at 0."""
        assert _norm_pdf(0.0) > _norm_pdf(1.0)
        assert _norm_pdf(0.0) > _norm_pdf(-1.0)

    def test_norm_pdf_positive(self) -> None:
        for x in [-3.0, -1.0, 0.0, 1.0, 3.0]:
            assert _norm_pdf(x) > 0


# ===================================================================
# Black-Scholes baseline
# ===================================================================


class TestBlackScholes:
    def test_bs_call_atm(self, pricer: BAWPricer) -> None:
        """ATM call has positive value."""
        c = pricer._bs_call(S=100, K=100, T=1.0, sigma=0.2)
        assert c > 0
        assert c < 100  # Can't be worth more than spot

    def test_bs_call_deep_itm(self, pricer: BAWPricer) -> None:
        """Deep ITM call ≈ S - K * e^(-rT)."""
        c = pricer._bs_call(S=200, K=100, T=1.0, sigma=0.2)
        intrinsic = 200 - 100 * math.exp(-0.05)
        assert c > intrinsic * 0.95

    def test_bs_call_deep_otm(self, pricer: BAWPricer) -> None:
        """Deep OTM call ≈ 0."""
        c = pricer._bs_call(S=50, K=200, T=0.1, sigma=0.2)
        assert c < 0.01

    def test_bs_call_zero_time(self, pricer: BAWPricer) -> None:
        """T=0: call = max(S-K, 0)."""
        assert pricer._bs_call(100, 90, 0, 0.2) == pytest.approx(10.0)
        assert pricer._bs_call(90, 100, 0, 0.2) == pytest.approx(0.0)


# ===================================================================
# BAW American pricing
# ===================================================================


class TestBAWPricing:
    def test_american_geq_european(self, pricer: BAWPricer) -> None:
        """American call >= European call."""
        result = pricer.price_call(S=100, K=100, T=1.0, sigma=0.3)
        assert result.american_price >= result.european_price - 1e-10
        assert result.early_exercise_premium >= -1e-10

    def test_american_geq_intrinsic(self, pricer: BAWPricer) -> None:
        """American call >= intrinsic value."""
        for S, K in [(120, 100), (100, 80), (150, 100)]:
            result = pricer.price_call(S=S, K=K, T=0.5, sigma=0.3)
            intrinsic = max(S - K, 0.0)
            assert result.american_price >= intrinsic - 1e-8

    def test_early_exercise_premium_positive(self, pricer: BAWPricer) -> None:
        """With r > 0, American call on non-dividend stock has near-zero premium.

        For non-dividend stocks, early exercise of calls is never optimal
        (classic result). Premium should be near zero.
        """
        result = pricer.price_call(S=100, K=100, T=1.0, sigma=0.3)
        # Premium should be non-negative (BAW guarantee)
        assert result.early_exercise_premium >= -1e-8

    def test_critical_price_above_strike(self, pricer: BAWPricer) -> None:
        """Critical price S* is above strike for calls."""
        result = pricer.price_call(S=100, K=100, T=1.0, sigma=0.3)
        assert result.critical_price > 100

    def test_zero_vol(self, pricer: BAWPricer) -> None:
        """σ=0 → deterministic pricing."""
        result = pricer.price_call(S=110, K=100, T=1.0, sigma=0.0)
        assert result.american_price >= 10.0  # At least intrinsic

    def test_zero_time(self, pricer: BAWPricer) -> None:
        """T=0 → intrinsic value."""
        result = pricer.price_call(S=110, K=100, T=0.0, sigma=0.3)
        assert abs(result.american_price - 10.0) < 1e-8

    def test_result_is_baw_result(self, pricer: BAWPricer) -> None:
        result = pricer.price_call(S=100, K=100, T=1.0, sigma=0.3)
        assert isinstance(result, BAWResult)

    def test_various_parameters(self, pricer: BAWPricer) -> None:
        """BAW produces finite results across a range of parameters."""
        for S in [50, 100, 200]:
            for K in [80, 100, 120]:
                for T in [0.01, 0.1, 1.0]:
                    for sigma in [0.1, 0.3, 0.8]:
                        result = pricer.price_call(S=S, K=K, T=T, sigma=sigma)
                        assert math.isfinite(result.american_price)
                        assert result.american_price >= 0


# ===================================================================
# Implied probability
# ===================================================================


class TestImpliedProbability:
    def test_itm_high_prob(self, pricer: BAWPricer) -> None:
        """Spot well above target → high probability."""
        p = pricer.implied_probability(S=120, target=100, T=0.1, sigma=0.3)
        assert p is not None
        assert p > 0.7

    def test_otm_low_prob(self, pricer: BAWPricer) -> None:
        """Spot well below target → low probability."""
        p = pricer.implied_probability(S=80, target=120, T=0.1, sigma=0.3)
        assert p is not None
        assert p < 0.3

    def test_atm_near_half(self, pricer: BAWPricer) -> None:
        """ATM with moderate vol → near 50%."""
        p = pricer.implied_probability(S=100, target=100, T=0.5, sigma=0.3)
        assert p is not None
        assert 0.3 < p < 0.7

    def test_probability_bounded(self, pricer: BAWPricer) -> None:
        """Probability always in [0.01, 0.99]."""
        for S, target in [(200, 100), (50, 100), (100, 100)]:
            p = pricer.implied_probability(S=S, target=target, T=0.5, sigma=0.5)
            assert p is not None
            assert 0.01 <= p <= 0.99

    def test_probability_monotonic_in_spot(self, pricer: BAWPricer) -> None:
        """Higher spot → higher probability of exceeding target."""
        probs = []
        for S in [80, 90, 100, 110, 120]:
            p = pricer.implied_probability(S=S, target=100, T=0.5, sigma=0.3)
            assert p is not None
            probs.append(p)
        for i in range(len(probs) - 1):
            assert probs[i] < probs[i + 1], f"Not monotonic: {probs}"

    def test_zero_time_returns_value(self, pricer: BAWPricer) -> None:
        """T=0 → still returns a probability."""
        p = pricer.implied_probability(S=110, target=100, T=0, sigma=0.3)
        assert p is not None
        assert p > 0.5


# ===================================================================
# Integration with OptionsImpliedCalculator
# ===================================================================


class TestOptionsImpliedIntegration:
    def test_consensus_includes_american(self) -> None:
        """When IV is provided, american_prob is included in consensus."""
        from sibyl.domains.crypto.options_implied import OptionsImpliedCalculator

        calc = OptionsImpliedCalculator()
        result = calc.implied_prob(
            spot=60000.0,
            target=65000.0,
            iv=0.5,
            days_to_expiry=7,
        )
        # Should have z_prob and american_prob at minimum
        assert result.zscore_prob is not None
        assert result.american_prob is not None
        assert result.n_methods >= 2
        assert 0.01 <= result.consensus <= 0.99

    def test_no_iv_no_american(self) -> None:
        """Without IV, american_prob should be None."""
        from sibyl.domains.crypto.options_implied import OptionsImpliedCalculator

        calc = OptionsImpliedCalculator()
        result = calc.implied_prob(
            spot=60000.0,
            target=65000.0,
            days_to_expiry=7,
        )
        assert result.american_prob is None
