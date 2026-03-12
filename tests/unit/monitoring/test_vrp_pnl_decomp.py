"""Tests for VRP P&L decomposition (Ahmad-Wilmott)."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.monitoring.vrp_pnl_decomp import VRPDecomposition, VRPPnLDecomposer


class TestVRPPnLDecomposer:
    """Tests for the decompose() method."""

    def test_positive_vrp_positive_pnl(self) -> None:
        """When IV > RV, P&L should be positive (seller collects premium)."""
        d = VRPPnLDecomposer()
        result = d.decompose(
            implied_vols=np.array([0.25, 0.25, 0.25]),
            realized_vols=np.array([0.15, 0.15, 0.15]),
            spot_prices=np.array([400.0, 401.0, 402.0]),
        )
        assert result.total_pnl_cents > 0
        assert result.variance_edge_cents > 0
        assert result.n_periods == 3

    def test_negative_vrp_negative_pnl(self) -> None:
        """When RV > IV, short vol loses money."""
        d = VRPPnLDecomposer()
        result = d.decompose(
            implied_vols=np.array([0.15, 0.15]),
            realized_vols=np.array([0.25, 0.25]),
            spot_prices=np.array([400.0, 400.0]),
        )
        assert result.total_pnl_cents < 0

    def test_zero_vrp_zero_pnl(self) -> None:
        """When IV == RV, P&L should be zero."""
        d = VRPPnLDecomposer()
        result = d.decompose(
            implied_vols=np.array([0.20, 0.20]),
            realized_vols=np.array([0.20, 0.20]),
            spot_prices=np.array([400.0, 400.0]),
        )
        assert result.total_pnl_cents == pytest.approx(0.0, abs=0.01)

    def test_empty_arrays(self) -> None:
        d = VRPPnLDecomposer()
        result = d.decompose(
            implied_vols=np.array([]),
            realized_vols=np.array([]),
            spot_prices=np.array([]),
        )
        assert result.n_periods == 0
        assert result.total_pnl_cents == 0.0

    def test_single_period(self) -> None:
        d = VRPPnLDecomposer()
        result = d.decompose(
            implied_vols=np.array([0.30]),
            realized_vols=np.array([0.20]),
            spot_prices=np.array([450.0]),
        )
        assert result.n_periods == 1
        assert result.total_pnl_cents > 0

    def test_pnl_scales_with_gamma(self) -> None:
        """Higher gamma should amplify P&L."""
        d = VRPPnLDecomposer()
        r1 = d.decompose(
            implied_vols=np.array([0.25]),
            realized_vols=np.array([0.15]),
            spot_prices=np.array([400.0]),
            gamma=0.01,
        )
        r2 = d.decompose(
            implied_vols=np.array([0.25]),
            realized_vols=np.array([0.15]),
            spot_prices=np.array([400.0]),
            gamma=0.04,
        )
        assert abs(r2.total_pnl_cents) > abs(r1.total_pnl_cents)

    def test_pnl_scales_with_spot(self) -> None:
        """Higher spot → larger notional → larger P&L."""
        d = VRPPnLDecomposer()
        r1 = d.decompose(
            implied_vols=np.array([0.25]),
            realized_vols=np.array([0.15]),
            spot_prices=np.array([200.0]),
        )
        r2 = d.decompose(
            implied_vols=np.array([0.25]),
            realized_vols=np.array([0.15]),
            spot_prices=np.array([800.0]),
        )
        assert abs(r2.gamma_pnl_cents) > abs(r1.gamma_pnl_cents)

    def test_mismatched_lengths_uses_min(self) -> None:
        d = VRPPnLDecomposer()
        result = d.decompose(
            implied_vols=np.array([0.25, 0.25, 0.25]),
            realized_vols=np.array([0.15, 0.15]),
            spot_prices=np.array([400.0, 400.0, 400.0, 400.0]),
        )
        assert result.n_periods == 2

    def test_decomposition_is_frozen(self) -> None:
        d = VRPPnLDecomposer()
        result = d.decompose(
            implied_vols=np.array([0.25]),
            realized_vols=np.array([0.15]),
            spot_prices=np.array([400.0]),
        )
        with pytest.raises(AttributeError):
            result.total_pnl_cents = 99.0  # type: ignore[misc]

    def test_large_variance_edge(self) -> None:
        """Extreme VRP conditions should still work."""
        d = VRPPnLDecomposer()
        result = d.decompose(
            implied_vols=np.array([0.80]),
            realized_vols=np.array([0.10]),
            spot_prices=np.array([400.0]),
        )
        assert result.variance_edge_cents > 0
        assert result.total_pnl_cents > 0


class TestMinEdge:
    def test_default_min_edge(self) -> None:
        """Default: 1bp cost × 13 ratio × 2 = 0.26 vol pts."""
        edge = VRPPnLDecomposer.compute_min_edge()
        assert edge == pytest.approx(0.26, abs=0.01)

    def test_higher_cost_higher_min_edge(self) -> None:
        e1 = VRPPnLDecomposer.compute_min_edge(transaction_cost_bps=1.0)
        e2 = VRPPnLDecomposer.compute_min_edge(transaction_cost_bps=3.0)
        assert e2 > e1

    def test_zero_cost_zero_edge(self) -> None:
        edge = VRPPnLDecomposer.compute_min_edge(transaction_cost_bps=0.0)
        assert edge == 0.0

    def test_custom_ratio(self) -> None:
        edge = VRPPnLDecomposer.compute_min_edge(
            transaction_cost_bps=2.0,
            effective_vol_ratio=10.0,
        )
        assert edge == pytest.approx(0.40, abs=0.01)
