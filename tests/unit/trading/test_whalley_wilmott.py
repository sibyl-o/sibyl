"""Tests for Whalley-Wilmott hedging bandwidth."""

from __future__ import annotations

import math

import pytest

from sibyl.trading.whalley_wilmott import BandwidthResult, WhalleyWilmottBandwidth


class TestBandwidthComputation:
    def test_positive_inputs_positive_bandwidth(self) -> None:
        ww = WhalleyWilmottBandwidth()
        bw = ww.bandwidth(gamma=0.02, spot=400.0)
        assert bw > 0

    def test_zero_gamma_zero_bandwidth(self) -> None:
        ww = WhalleyWilmottBandwidth()
        assert ww.bandwidth(gamma=0.0, spot=400.0) == 0.0

    def test_zero_spot_zero_bandwidth(self) -> None:
        ww = WhalleyWilmottBandwidth()
        assert ww.bandwidth(gamma=0.02, spot=0.0) == 0.0

    def test_zero_cost_zero_bandwidth(self) -> None:
        ww = WhalleyWilmottBandwidth(transaction_cost=0.0)
        assert ww.bandwidth(gamma=0.02, spot=400.0) == 0.0

    def test_bandwidth_scales_with_cost(self) -> None:
        ww1 = WhalleyWilmottBandwidth(transaction_cost=0.001)
        ww2 = WhalleyWilmottBandwidth(transaction_cost=0.005)
        assert ww2.bandwidth(0.02, 400.0) > ww1.bandwidth(0.02, 400.0)

    def test_bandwidth_scales_with_gamma(self) -> None:
        ww = WhalleyWilmottBandwidth()
        assert ww.bandwidth(0.05, 400.0) > ww.bandwidth(0.01, 400.0)

    def test_bandwidth_scales_with_spot(self) -> None:
        ww = WhalleyWilmottBandwidth()
        assert ww.bandwidth(0.02, 800.0) > ww.bandwidth(0.02, 200.0)

    def test_higher_risk_aversion_tighter_band(self) -> None:
        ww_loose = WhalleyWilmottBandwidth(risk_aversion=1.0)
        ww_tight = WhalleyWilmottBandwidth(risk_aversion=10.0)
        assert ww_loose.bandwidth(0.02, 400.0) > ww_tight.bandwidth(0.02, 400.0)

    def test_cube_root_formula(self) -> None:
        """Verify exact formula: w = (3cGS / 2a)^(1/3)."""
        c, gamma, spot, a = 0.002, 0.03, 500.0, 4.0
        ww = WhalleyWilmottBandwidth(transaction_cost=c, risk_aversion=a)
        expected = math.pow(3 * c * gamma * spot / (2 * a), 1.0 / 3.0)
        assert ww.bandwidth(gamma, spot) == pytest.approx(expected, rel=1e-10)

    def test_negative_cost_raises(self) -> None:
        with pytest.raises(ValueError, match="transaction_cost"):
            WhalleyWilmottBandwidth(transaction_cost=-0.001)

    def test_zero_risk_aversion_raises(self) -> None:
        with pytest.raises(ValueError, match="risk_aversion"):
            WhalleyWilmottBandwidth(risk_aversion=0.0)


class TestOptimalFrequency:
    def test_positive_frequency(self) -> None:
        ww = WhalleyWilmottBandwidth()
        freq = ww.optimal_hedge_frequency(gamma=0.02, spot=400.0, vol=0.20)
        assert freq > 0

    def test_zero_vol_zero_frequency(self) -> None:
        ww = WhalleyWilmottBandwidth()
        assert ww.optimal_hedge_frequency(0.02, 400.0, vol=0.0) == 0.0

    def test_higher_vol_higher_frequency(self) -> None:
        ww = WhalleyWilmottBandwidth()
        f1 = ww.optimal_hedge_frequency(0.02, 400.0, vol=0.10)
        f2 = ww.optimal_hedge_frequency(0.02, 400.0, vol=0.40)
        assert f2 > f1


class TestComputeFull:
    def test_returns_bandwidth_result(self) -> None:
        ww = WhalleyWilmottBandwidth()
        result = ww.compute(gamma=0.02, spot=400.0, vol=0.20)
        assert isinstance(result, BandwidthResult)
        assert result.bandwidth > 0
        assert result.optimal_frequency > 0
        assert result.cost_per_rebalance > 0
