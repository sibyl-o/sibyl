"""Tests for VolatilityTracker."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from sibyl.learning.settlement_bus import SettlementEvent
from sibyl.trading.volatility_tracker import (
    VolatilityTracker,
    VolatilityTrackerConfig,
)

UTC = timezone.utc


def _event(pnl_cents: int) -> SettlementEvent:
    return SettlementEvent(
        contract_id="TEST-001",
        predicted_prob=0.7,
        outcome=pnl_cents > 0,
        realized_pnl_cents=pnl_cents,
        side="yes",
        domain="crypto",
        settled_at=datetime(2025, 1, 1, tzinfo=UTC),
    )


class TestVolatilityTrackerConfig:
    def test_defaults(self) -> None:
        cfg = VolatilityTrackerConfig()
        assert cfg.window == 50
        assert cfg.target_vol == 0.10
        assert cfg.min_kelly_scale == 0.3
        assert cfg.enabled is True


class TestVolatilityTracker:
    def test_initial_state(self) -> None:
        vt = VolatilityTracker()
        assert vt.n_updates == 0
        assert vt.realized_vol == 0.0
        assert vt.kelly_scale() == 1.0
        assert not vt.is_active

    def test_single_observation(self) -> None:
        vt = VolatilityTracker()
        vt.on_settlement(_event(500))
        assert vt.n_updates == 1
        assert vt.realized_vol == 0.0  # need >= 2 for vol
        assert vt.kelly_scale() == 1.0

    def test_two_observations_nonzero_vol(self) -> None:
        vt = VolatilityTracker()
        vt.on_settlement(_event(500))
        vt.on_settlement(_event(-300))
        assert vt.n_updates == 2
        assert vt.realized_vol > 0.0
        assert vt.is_active

    def test_kelly_scale_at_low_vol(self) -> None:
        cfg = VolatilityTrackerConfig(target_vol=1.0)  # very high target
        vt = VolatilityTracker(config=cfg)
        # Small P&L swings → low vol → kelly_scale = 1.0
        for pnl in [10, -10, 10, -10, 10]:
            vt.on_settlement(_event(pnl))
        assert vt.kelly_scale() == 1.0

    def test_kelly_scale_at_high_vol(self) -> None:
        cfg = VolatilityTrackerConfig(target_vol=0.001, min_kelly_scale=0.3)
        vt = VolatilityTracker(config=cfg)
        # Large P&L swings → high vol relative to target
        for pnl in [5000, -5000, 5000, -5000, 5000]:
            vt.on_settlement(_event(pnl))
        scale = vt.kelly_scale()
        assert scale <= 1.0
        assert scale >= 0.3  # bounded by min_kelly_scale

    def test_kelly_scale_bounds(self) -> None:
        cfg = VolatilityTrackerConfig(min_kelly_scale=0.5)
        vt = VolatilityTracker(config=cfg)
        for pnl in [1000, -1000, 1000, -1000] * 10:
            vt.on_settlement(_event(pnl))
        scale = vt.kelly_scale()
        assert 0.5 <= scale <= 1.0

    def test_disabled(self) -> None:
        cfg = VolatilityTrackerConfig(enabled=False)
        vt = VolatilityTracker(config=cfg)
        vt.on_settlement(_event(5000))
        assert vt.n_updates == 0
        assert vt.kelly_scale() == 1.0

    def test_window_eviction(self) -> None:
        cfg = VolatilityTrackerConfig(window=5)
        vt = VolatilityTracker(config=cfg)
        for pnl in [100, -100, 100, -100, 100, -100, 100, -100]:
            vt.on_settlement(_event(pnl))
        assert vt.n_updates == 8
        # Window only retains last 5 PnL entries
        assert len(vt._pnl_history) == 5

    def test_zero_target_vol(self) -> None:
        cfg = VolatilityTrackerConfig(target_vol=0.0)
        vt = VolatilityTracker(config=cfg)
        vt.on_settlement(_event(100))
        vt.on_settlement(_event(-100))
        assert vt.kelly_scale() == 1.0  # edge case: no scaling when target=0

    def test_ewma_reacts_to_vol_spike(self) -> None:
        cfg = VolatilityTrackerConfig(halflife=2.0, target_vol=0.001)
        vt = VolatilityTracker(config=cfg)
        # Calm period
        for _ in range(10):
            vt.on_settlement(_event(10))
        calm_vol = vt.realized_vol

        # Vol spike
        vt.on_settlement(_event(5000))
        vt.on_settlement(_event(-5000))
        spike_vol = vt.realized_vol

        assert spike_vol > calm_vol

    def test_monotonic_kelly_decrease(self) -> None:
        """As vol increases past target, kelly_scale should decrease."""
        cfg = VolatilityTrackerConfig(target_vol=0.01, min_kelly_scale=0.3)
        vt = VolatilityTracker(config=cfg)

        scales = []
        for magnitude in [100, 500, 1000, 2000, 5000]:
            vt_fresh = VolatilityTracker(config=cfg)
            for _ in range(20):
                vt_fresh.on_settlement(_event(magnitude))
                vt_fresh.on_settlement(_event(-magnitude))
            scales.append(vt_fresh.kelly_scale())

        # Higher magnitude → higher vol → lower kelly_scale (or equal at floor)
        for i in range(1, len(scales)):
            assert scales[i] <= scales[i - 1] + 1e-10

    def test_halflife_affects_alpha(self) -> None:
        vt_fast = VolatilityTracker(
            config=VolatilityTrackerConfig(halflife=1.0),
        )
        vt_slow = VolatilityTracker(
            config=VolatilityTrackerConfig(halflife=100.0),
        )
        assert vt_fast._alpha > vt_slow._alpha

    def test_is_active_requires_two_updates(self) -> None:
        vt = VolatilityTracker()
        assert not vt.is_active
        vt.on_settlement(_event(100))
        assert not vt.is_active
        vt.on_settlement(_event(-100))
        assert vt.is_active
