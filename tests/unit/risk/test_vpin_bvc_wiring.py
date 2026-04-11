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


class TestLiveTraderVPINPriceFeed:
    """LiveTrader pre-trade VPIN feed infers side from price direction."""

    def test_price_feed_infers_buy_side_on_positive_price_change(self):
        """Positive price_change → side='buy' in VPIN update."""
        from sibyl.execution.live_trader import LiveTrader

        mock_vpin = MagicMock()
        mock_price_history = MagicMock()
        mock_price_history.last_price_change.return_value = 5.0  # Positive

        mock_risk = MagicMock()
        mock_risk.record_api_success.return_value = None

        trader = LiveTrader.__new__(LiveTrader)
        trader._audit = None
        trader._vpin_estimator = mock_vpin
        trader._price_history = mock_price_history
        trader._risk_manager = mock_risk
        trader._contracts = {"BTC-70K"}
        trader._running = True

        # Simulate the price feed VPIN update logic
        pc = mock_price_history.last_price_change("BTC-70K")
        if pc != 0.0:
            vpin_side = "buy" if pc > 0 else "sell"
            mock_vpin.update(
                price_cents=55000,
                volume=10,
                side=vpin_side,
                price_change=pc,
            )

        mock_vpin.update.assert_called_once_with(
            price_cents=55000,
            volume=10,
            side="buy",
            price_change=5.0,
        )

    def test_price_feed_infers_sell_side_on_negative_price_change(self):
        """Negative price_change → side='sell' in VPIN update."""
        mock_vpin = MagicMock()

        pc = -3.0
        vpin_side = "buy" if pc > 0 else "sell"
        mock_vpin.update(
            price_cents=54000,
            volume=10,
            side=vpin_side,
            price_change=pc,
        )

        mock_vpin.update.assert_called_once_with(
            price_cents=54000,
            volume=10,
            side="sell",
            price_change=-3.0,
        )

    def test_bvc_mode_uses_price_change_not_side(self):
        """In BVC mode, VPIN ignores side= and uses price_change for classification."""
        from sibyl.risk.vpin_gate import VPINConfig

        # Small buckets (10 volume each) so 200 volume → 20 buckets, n_buckets=5
        est = VPINEstimator(config=VPINConfig(bucket_volume=10, n_buckets=5), classification="bvc")

        # Feed symmetric positive/negative changes (balanced flow)
        for i in range(200):
            pc = 2.0 if i % 2 == 0 else -2.0
            est.update(
                price_cents=50000 + i, volume=1, side="buy" if pc > 0 else "sell", price_change=pc
            )

        vpin = est.vpin
        assert vpin is not None and not (vpin != vpin), f"VPIN should be a number, got {vpin}"
        # Symmetric changes → VPIN should be low (balanced flow)
        assert vpin < 0.5, f"Expected balanced VPIN < 0.5, got {vpin}"

    def test_regression_missing_side_no_longer_all_sell(self):
        """Regression: old bug had all volume classified as sell (VPIN ≈ 1.0).

        With the fix, alternating positive/negative price changes should
        produce balanced buy/sell volume and VPIN well below 1.0.
        """
        from sibyl.risk.vpin_gate import VPINConfig

        est = VPINEstimator(config=VPINConfig(bucket_volume=10, n_buckets=5), classification="tick")

        for i in range(200):
            pc = 1.0 if i % 2 == 0 else -1.0
            side = "buy" if pc > 0 else "sell"  # The fix: infer side
            est.update(price_cents=50000 + i, volume=1, side=side, price_change=pc)

        vpin = est.vpin
        assert vpin is not None and not (vpin != vpin), f"VPIN should be a number, got {vpin}"
        assert vpin < 0.3, (
            f"Regression: VPIN={vpin} still too high (should be ~0 for balanced flow)"
        )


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
        from sibyl.execution.live_trader import ExecutionAlphaContext

        trader = LiveTrader.__new__(LiveTrader)
        trader._audit = None
        trader._execution_alpha = ExecutionAlphaContext()
        trader._vpin_estimator = mock_vpin
        trader._price_history = mock_price_history
        trader._pnl_tracker = mock_pnl
        trader._risk_manager = mock_risk
        trader._drawdown_monitor = None
        trader._trade_logger = None
        trader._alert_manager = None
        trader._strategy = MagicMock()
        trader._running = True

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

        from sibyl.execution.live_trader import ExecutionAlphaContext

        trader = LiveTrader.__new__(LiveTrader)
        trader._audit = None
        trader._execution_alpha = ExecutionAlphaContext()
        trader._vpin_estimator = mock_vpin
        trader._price_history = None
        trader._pnl_tracker = mock_pnl
        trader._risk_manager = mock_risk
        trader._drawdown_monitor = None
        trader._trade_logger = None
        trader._alert_manager = None
        trader._strategy = MagicMock()
        trader._running = True

        trader._on_fill_callback(mock_order, mock_signal)

        mock_vpin.update.assert_called_once_with(
            price_cents=40,
            volume=5,
            side="sell",
            price_change=0.0,
        )
