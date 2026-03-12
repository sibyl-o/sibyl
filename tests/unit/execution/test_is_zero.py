"""Tests for IS-Zero execution algorithm (Item 5.2)."""

import numpy as np
import pytest

from sibyl.execution.algo_execution import ISZeroConfig, ISZeroExecutor


class TestISZeroExecutor:
    def test_degrades_to_twap_without_spread(self):
        """No spread profile → TWAP schedule."""
        ex = ISZeroExecutor(ISZeroConfig(n_steps=5))
        slices = ex.schedule(50)
        assert len(slices) == 5
        qtys = [s.quantity for s in slices]
        assert sum(qtys) == 50
        assert all(q == 10.0 for q in qtys)

    def test_tight_spreads_accelerate(self):
        """Tight spreads → more contracts in those steps."""
        ex = ISZeroExecutor(ISZeroConfig(n_steps=5, base_spread_cents=4.0))
        spreads = [2.0, 2.0, 4.0, 4.0, 4.0]
        slices = ex.schedule(50, spread_profile=spreads)
        tight_qty = slices[0].quantity + slices[1].quantity
        normal_qty = slices[2].quantity + slices[3].quantity + slices[4].quantity
        assert tight_qty > normal_qty * 2 / 3  # Tight steps get disproportionate share

    def test_wide_spreads_pause(self):
        """Wide spreads → zero allocation."""
        ex = ISZeroExecutor(
            ISZeroConfig(
                n_steps=5,
                base_spread_cents=4.0,
                spread_pause_threshold=2.0,
            )
        )
        spreads = [4.0, 4.0, 10.0, 4.0, 4.0]
        slices = ex.schedule(50, spread_profile=spreads)
        assert slices[2].quantity == 0.0
        assert sum(s.quantity for s in slices) == 50

    def test_total_quantity_preserved(self):
        """Total contracts always sum to requested quantity."""
        ex = ISZeroExecutor(ISZeroConfig(n_steps=10))
        rng = np.random.default_rng(42)
        spreads = list(rng.uniform(1, 10, 10))
        slices = ex.schedule(100, spread_profile=spreads)
        assert sum(s.quantity for s in slices) == 100

    def test_zero_quantity(self):
        """Zero quantity → empty schedule."""
        ex = ISZeroExecutor()
        assert ex.schedule(0) == []

    def test_all_paused_fallback(self):
        """All steps paused → last step gets everything."""
        ex = ISZeroExecutor(
            ISZeroConfig(
                n_steps=3,
                base_spread_cents=2.0,
                spread_pause_threshold=1.5,
            )
        )
        spreads = [10.0, 10.0, 10.0]
        slices = ex.schedule(10, spread_profile=spreads)
        assert sum(s.quantity for s in slices) == 10
        assert slices[-1].quantity == 10.0

    def test_vol_profile_adjusts_weights(self):
        """Low vol steps get more weight, high vol steps get less."""
        ex = ISZeroExecutor(ISZeroConfig(n_steps=4, base_spread_cents=4.0))
        spreads = [4.0, 4.0, 4.0, 4.0]  # Uniform spreads
        vols = [0.01, 0.01, 0.10, 0.10]  # Low vol first two, high vol last two
        slices = ex.schedule(40, spread_profile=spreads, vol_profile=vols)
        low_vol_qty = slices[0].quantity + slices[1].quantity
        high_vol_qty = slices[2].quantity + slices[3].quantity
        assert low_vol_qty > high_vol_qty

    def test_single_contract(self):
        """Single contract → single slice."""
        ex = ISZeroExecutor(ISZeroConfig(n_steps=5))
        slices = ex.schedule(1, spread_profile=[2.0, 4.0, 4.0, 4.0, 4.0])
        total = sum(s.quantity for s in slices)
        assert total == 1
