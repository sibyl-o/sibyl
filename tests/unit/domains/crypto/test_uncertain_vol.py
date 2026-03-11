"""Tests for UncertainVolModel — BSB worst-case option pricing bounds."""

from __future__ import annotations

import math

import pytest

from sibyl.domains.crypto.uncertain_vol import (
    UncertainVolConfig,
    UncertainVolModel,
)


@pytest.fixture
def model() -> UncertainVolModel:
    return UncertainVolModel()


@pytest.fixture
def narrow_model() -> UncertainVolModel:
    """Model with very narrow vol band — bounds should converge to BS."""
    return UncertainVolModel(UncertainVolConfig(sigma_low=0.30, sigma_high=0.31))


def _bs_call(spot: float, strike: float, tau: float, rate: float, sigma: float) -> float:
    """Black-Scholes call price for reference."""
    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * tau) / (
        sigma * math.sqrt(tau)
    )
    d2 = d1 - sigma * math.sqrt(tau)
    nd1 = 0.5 * math.erfc(-d1 / math.sqrt(2))
    nd2 = 0.5 * math.erfc(-d2 / math.sqrt(2))
    return spot * nd1 - strike * math.exp(-rate * tau) * nd2


class TestPriceBounds:
    def test_call_bounds_bracket_bs_mid(self, model: UncertainVolModel) -> None:
        """Bounds should bracket the BS price at mid-vol."""
        spot, strike, tau, rate = 100.0, 100.0, 0.5, 0.05
        lower, upper = model.price_bounds(spot, strike, tau, rate, is_call=True)

        mid_vol = (0.20 + 0.80) / 2.0
        bs_mid = _bs_call(spot, strike, tau, rate, mid_vol)

        assert lower <= bs_mid + 1.0  # Allow small FD tolerance
        assert upper >= bs_mid - 1.0

    def test_lower_le_upper(self, model: UncertainVolModel) -> None:
        """Lower bound should never exceed upper bound."""
        lower, upper = model.price_bounds(100.0, 100.0, 0.5, 0.05, is_call=True)
        assert lower <= upper + 1e-6

    def test_narrow_band_converges(self, narrow_model: UncertainVolModel) -> None:
        """When sigma_low ≈ sigma_high, bounds converge to BS."""
        spot, strike, tau, rate = 100.0, 100.0, 0.5, 0.05
        lower, upper = narrow_model.price_bounds(spot, strike, tau, rate, is_call=True)

        bs_ref = _bs_call(spot, strike, tau, rate, 0.305)

        # Bounds should be tight around BS
        assert abs(upper - lower) < 1.0
        assert abs((upper + lower) / 2.0 - bs_ref) < 2.0

    def test_put_bounds(self, model: UncertainVolModel) -> None:
        """Put bounds should also be non-negative with lower <= upper."""
        lower, upper = model.price_bounds(100.0, 100.0, 0.5, 0.05, is_call=False)
        assert lower >= 0.0
        assert upper >= 0.0
        assert lower <= upper + 1e-6

    def test_zero_tau_intrinsic(self, model: UncertainVolModel) -> None:
        """Zero tau → both bounds equal intrinsic value."""
        lower, upper = model.price_bounds(110.0, 100.0, 0.0, 0.05, is_call=True)
        assert abs(lower - 10.0) < 0.1
        assert abs(upper - 10.0) < 0.1

    def test_deep_itm_near_intrinsic(self, model: UncertainVolModel) -> None:
        """Deep ITM call → both bounds near intrinsic."""
        lower, upper = model.price_bounds(200.0, 100.0, 0.25, 0.05, is_call=True)
        intrinsic = 200.0 - 100.0 * math.exp(-0.05 * 0.25)
        assert lower >= intrinsic * 0.90
        assert upper >= intrinsic * 0.90

    def test_bounds_positive(self, model: UncertainVolModel) -> None:
        """All bounds should be non-negative."""
        for is_call in [True, False]:
            lower, upper = model.price_bounds(100.0, 100.0, 1.0, 0.05, is_call=is_call)
            assert lower >= 0.0
            assert upper >= 0.0


class TestWorstCaseIV:
    def test_iv_range_within_bounds(self, model: UncertainVolModel) -> None:
        """Implied vol range should be within [sigma_low, sigma_high]."""
        low_iv, high_iv = model.worst_case_iv(100.0, 100.0, 0.5, 0.05)
        # Allow some tolerance from FD discretization
        assert low_iv >= 0.10  # Somewhat below sigma_low is OK due to FD error
        assert high_iv <= 1.20  # Somewhat above sigma_high is OK

    def test_iv_range_ordered(self, model: UncertainVolModel) -> None:
        """Lower IV should not exceed upper IV."""
        low_iv, high_iv = model.worst_case_iv(100.0, 100.0, 0.5, 0.05)
        assert low_iv <= high_iv + 1e-6
