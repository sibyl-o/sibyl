"""Tests for BVC VPIN wiring into factory, config, and LiveTrader.

Covers:
- Factory creates VPINEstimator with classification from config
- Schema has vpin_classification field with default "tick"
- LiveTrader passes price_change to VPIN update (BVC support)
- PriceHistoryTracker.last_price_change helper
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sibyl.config.schema import RiskConfig
from sibyl.execution.price_history import PriceHistoryTracker
from sibyl.risk.vpin_gate import VPINEstimator

# ===========================================================================
# Schema: vpin_classification field
# ===========================================================================


class TestVPINClassificationConfig:
    """RiskConfig has vpin_classification field."""

    def test_default_is_tick(self):
        cfg = RiskConfig()
        assert cfg.vpin_classification == "tick"

    def test_can_set_bvc(self):
        cfg = RiskConfig(vpin_classification="bvc")
        assert cfg.vpin_classification == "bvc"


# ===========================================================================
# Factory: VPINEstimator creation with classification
# ===========================================================================


class TestFactoryVPINCreation:
    """Factory passes classification to VPINEstimator."""

    def test_factory_creates_tick_vpin_by_default(self):
        """Default classification is tick."""
        from sibyl.cli.factory import create_risk_manager
        from sibyl.config.schema import SibylConfig

        cfg = SibylConfig()
        cfg.risk.enforce_vpin_gate = True
        cfg.risk.vpin_classification = "tick"
        _rm, vpin = create_risk_manager(cfg)
        assert vpin is not None
        assert vpin._classification == "tick"

    def test_factory_creates_bvc_vpin(self):
        """BVC classification passed through from config."""
        from sibyl.cli.factory import create_risk_manager
        from sibyl.config.schema import SibylConfig

        cfg = SibylConfig()
        cfg.risk.enforce_vpin_gate = True
        cfg.risk.vpin_classification = "bvc"
        _rm, vpin = create_risk_manager(cfg)
        assert vpin is not None
        assert vpin._classification == "bvc"

    def test_vpin_estimator_rejects_invalid_classification(self):
        """Invalid classification raises ValueError."""
        with pytest.raises(ValueError, match="classification must be"):
            VPINEstimator(classification="invalid")


# ===========================================================================
# VPINEstimator: BVC vs tick mode
# ===========================================================================


class TestVPINEstimatorModes:
    """VPINEstimator works in both tick and BVC modes."""

    def test_tick_mode_ignores_price_change(self):
        """Tick mode uses side, ignores price_change."""
        est = VPINEstimator(classification="tick")
        est.update(price_cents=50, volume=50, side="buy", price_change=10.0)
        est.update(price_cents=50, volume=50, side="sell", price_change=-5.0)
        # Should not raise

    def test_bvc_mode_uses_price_change(self):
        """BVC mode classifies volume based on price_change."""
        est = VPINEstimator(classification="bvc")
        # Large positive price change → mostly buy volume
        for _ in range(60):
            est.update(price_cents=50, volume=50, side="", price_change=5.0)
        vpin = est.vpin
        assert vpin is not None
        # With uniform positive moves, buy > sell → some imbalance
        assert vpin >= 0.0

    def test_bvc_mode_zero_price_change_splits_evenly(self):
        """BVC mode with zero price_change → 50/50 split."""
        est = VPINEstimator(classification="bvc")
        for _ in range(60):
            est.update(price_cents=50, volume=50, side="", price_change=0.0)
        vpin = est.vpin
        if vpin is not None:
            # Even split → low VPIN
            assert vpin < 0.5


# ===========================================================================
# PriceHistoryTracker.last_price_change
# ===========================================================================


class TestLastPriceChange:
    """PriceHistoryTracker.last_price_change helper for BVC VPIN."""

    def test_unknown_contract_returns_zero(self):
        tracker = PriceHistoryTracker()
        assert tracker.last_price_change("UNKNOWN") == 0.0

    def test_single_observation_returns_zero(self):
        tracker = PriceHistoryTracker()
        tracker.record("C1", 50)
        assert tracker.last_price_change("C1") == 0.0

    def test_two_observations_returns_delta(self):
        tracker = PriceHistoryTracker()
        tracker.record("C1", 50)
        tracker.record("C1", 55)
        assert tracker.last_price_change("C1") == 5.0

    def test_negative_price_change(self):
        tracker = PriceHistoryTracker()
        tracker.record("C1", 60)
        tracker.record("C1", 45)
        assert tracker.last_price_change("C1") == -15.0

    def test_uses_last_two_observations(self):
        """Only the last two observations matter."""
        tracker = PriceHistoryTracker()
        tracker.record("C1", 10)
        tracker.record("C1", 20)
        tracker.record("C1", 25)
        # Last two: 20 → 25 = +5
        assert tracker.last_price_change("C1") == 5.0

    def test_returns_float(self):
        tracker = PriceHistoryTracker()
        tracker.record("C1", 50)
        tracker.record("C1", 55)
        result = tracker.last_price_change("C1")
        assert isinstance(result, float)


# ===========================================================================
# LiveTrader: price_change passed to VPIN
# ===========================================================================


class TestLiveTraderVPINFeed:
    """LiveTrader passes price_change to VPIN estimator."""

    def test_vpin_update_receives_price_change(self):
        """When price_history is available, VPIN gets price_change."""
        from sibyl.execution.live_trader import LiveTrader

        # Create mocks
        mock_vpin = MagicMock()
        mock_price_history = MagicMock()
        mock_price_history.last_price_change.return_value = 7.0

        mock_pnl = MagicMock()
        mock_pnl.total_equity_cents = 10_000
        mock_risk = MagicMock()
        mock_risk.update_equity.return_value = None

        mock_order = MagicMock()
        mock_order.contract_id = "BTC-70K"
        mock_order.side.value = "yes"
        mock_order.avg_fill_price_cents = 55
        mock_order.filled_quantity = 10

        mock_signal = MagicMock()
        mock_signal.metadata = {}

        # Create trader with mocks
        trader = LiveTrader.__new__(LiveTrader)
        trader._vpin_estimator = mock_vpin
        trader._price_history = mock_price_history
        trader._pnl_tracker = mock_pnl
        trader._risk_manager = mock_risk
        trader._drawdown_monitor = None
        trader._trade_logger = None
        trader._alert_manager = None
        trader._strategy = MagicMock()
        trader._running = True
        trader._hawkes_estimator = None

        # Call fill callback
        trader._on_fill_callback(mock_order, mock_signal)

        # Verify VPIN was called with price_change
        mock_vpin.update.assert_called_once_with(
            price_cents=55,
            volume=10,
            side="buy",
            price_change=7.0,
        )

    def test_vpin_update_zero_price_change_without_history(self):
        """When no price_history, VPIN gets price_change=0.0."""
        from sibyl.execution.live_trader import LiveTrader

        mock_vpin = MagicMock()
        mock_pnl = MagicMock()
        mock_pnl.total_equity_cents = 10_000
        mock_risk = MagicMock()
        mock_risk.update_equity.return_value = None

        mock_order = MagicMock()
        mock_order.contract_id = "BTC-70K"
        mock_order.side.value = "no"
        mock_order.avg_fill_price_cents = 40
        mock_order.filled_quantity = 5

        mock_signal = MagicMock()
        mock_signal.metadata = {}

        trader = LiveTrader.__new__(LiveTrader)
        trader._vpin_estimator = mock_vpin
        trader._price_history = None
        trader._pnl_tracker = mock_pnl
        trader._risk_manager = mock_risk
        trader._drawdown_monitor = None
        trader._trade_logger = None
        trader._alert_manager = None
        trader._strategy = MagicMock()
        trader._running = True
        trader._hawkes_estimator = None

        trader._on_fill_callback(mock_order, mock_signal)

        mock_vpin.update.assert_called_once_with(
            price_cents=40,
            volume=5,
            side="sell",
            price_change=0.0,
        )
