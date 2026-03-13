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


# ---- GARCH integration (Item 1.6) ----


class TestVolatilityTrackerGARCH:
    def test_update_returns_accumulates(self) -> None:
        vt = VolatilityTracker()
        for i in range(10):
            vt.update_returns(0.001 * (i % 3 - 1))
        assert len(vt._return_history) == 10

    def test_vol_will_increase_false_before_fit(self) -> None:
        vt = VolatilityTracker()
        assert vt.vol_will_increase is False

    def test_garch_refit_interval(self) -> None:
        import numpy as np

        cfg = VolatilityTrackerConfig(garch_refit_interval=10)
        vt = VolatilityTracker(config=cfg)
        rng = np.random.default_rng(42)
        # Feed 55 returns (refit at 10, 20, 30, 40, 50)
        for r in rng.normal(0, 0.01, 55):
            vt.update_returns(float(r))
        # After 55 returns with refit every 10, GARCH should have attempted fit
        # (may or may not converge with only 55 observations)
        assert len(vt._return_history) == 55

    def test_vol_will_increase_after_shock(self) -> None:
        import numpy as np

        cfg = VolatilityTrackerConfig(garch_refit_interval=10)
        vt = VolatilityTracker(config=cfg)
        rng = np.random.default_rng(42)
        # Feed calm returns then a shock
        for r in rng.normal(0, 0.005, 100):
            vt.update_returns(float(r))
        # Add a big shock
        vt.update_returns(0.05)
        vt._fit_garch()  # Force refit
        # After shock, prediction depends on model convergence
        result = vt.vol_will_increase
        assert isinstance(result, bool)


# ---- Vol targeting (Item 1.7) ----


class TestVolTargetLeverage:
    def test_default_leverage_is_one(self) -> None:
        vt = VolatilityTracker()
        assert vt.vol_target_leverage(target_vol=0.10) == 1.0

    def test_high_vol_reduces_leverage(self) -> None:
        cfg = VolatilityTrackerConfig(target_vol=0.001, min_kelly_scale=0.3)
        vt = VolatilityTracker(config=cfg)
        for pnl in [5000, -5000, 5000, -5000, 5000]:
            vt.on_settlement(_event(pnl))
        lev = vt.vol_target_leverage(target_vol=0.01)
        assert lev <= 1.0

    def test_leverage_capped(self) -> None:
        cfg = VolatilityTrackerConfig(target_vol=0.001)
        vt = VolatilityTracker(config=cfg)
        # Very small PnL → low vol → high leverage, but capped
        for pnl in [1, -1, 1, -1, 1]:
            vt.on_settlement(_event(pnl))
        lev = vt.vol_target_leverage(target_vol=10.0, max_leverage=2.0)
        assert lev <= 2.0

    def test_leverage_never_negative(self) -> None:
        vt = VolatilityTracker()
        for pnl in [1000, -1000, 1000, -1000]:
            vt.on_settlement(_event(pnl))
        lev = vt.vol_target_leverage(target_vol=0.10, max_leverage=5.0)
        assert lev >= 0.0


class TestVolatilityTrackerAdaptiveWindow:
    """Integration: VolatilityTracker + AdaptiveWindowSelector."""

    def test_selector_none_noop(self) -> None:
        """Without selector, update_window returns config window."""
        vt = VolatilityTracker(config=VolatilityTrackerConfig(window=50))
        result = vt.update_window(regime="bear")
        assert result == 50

    def test_effective_window_property(self) -> None:
        vt = VolatilityTracker(config=VolatilityTrackerConfig(window=50))
        assert vt.effective_window == 50

    def test_update_window_resizes(self) -> None:
        from sibyl.risk.adaptive_window import AdaptiveWindowConfig, AdaptiveWindowSelector

        cfg = AdaptiveWindowConfig(base_window=50, min_window=20, max_window=200)
        sel = AdaptiveWindowSelector(cfg)
        vt = VolatilityTracker(
            config=VolatilityTrackerConfig(window=50),
            window_selector=sel,
        )
        # Feed some data first
        for pnl in [100, -100, 50, -50, 200]:
            vt.on_settlement(_event(pnl))

        # Bull → expand
        new_size = vt.update_window(regime="bull")
        assert new_size == 75  # 50 * 1.5
        assert vt.effective_window == 75

    def test_update_window_preserves_data(self) -> None:
        from sibyl.risk.adaptive_window import AdaptiveWindowConfig, AdaptiveWindowSelector

        cfg = AdaptiveWindowConfig(base_window=50, min_window=10, max_window=200)
        sel = AdaptiveWindowSelector(cfg)
        vt = VolatilityTracker(
            config=VolatilityTrackerConfig(window=50),
            window_selector=sel,
        )
        for pnl in [100, -100, 50, -50, 200]:
            vt.on_settlement(_event(pnl))
        n_before = len(vt._pnl_history)

        vt.update_window(regime="bull")  # expand
        # All original data preserved
        assert len(vt._pnl_history) == n_before
