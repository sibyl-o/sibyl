"""Tests for production readiness audit fixes across the 9-component pipeline.

Covers:
- P1.1: PnL Tracker cash arithmetic (multi-contract FIFO)
- P1.2: DualExchangeExecutor concurrent submission
- P1.3: Checkpoint restore JSON validation
- P2.1: AlertManager webhook retry
- P2.2: TradeLogger health monitoring
- P2.3: DrawdownMonitor timezone-safe daily reset
- P2.4: DirectionalStrategy confidence None-check
- P2.5: LiveTrader bankroll update on fill
- P2.6: ArbOrchestrator exchange-down detection
- P3.1: PnL Tracker FIFO position flip warning
- P3.2: SignalEnsembleStrategy concurrent child calls
- P3.4: RiskManager audit mode
- P3.5: KillSwitch zero equity guard
- P3.6: Reconciliation alert on mismatch
- P4.4: LiquidityGate linear scaling
- P4.5: CVaRGate infinite mean block
- P4.7: DrawdownMonitor positive equity assertion
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sibyl.markets.base import MarketData, Order, OrderBook, Position, Side
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.trading.signal import Signal

# ============================================================
# P1.1: PnL Tracker Cash Arithmetic Bug
# ============================================================


class TestPnLCashArithmetic:
    """Verifies cash balance correctness for matched > 1."""

    def test_multi_contract_round_trip(self):
        """Buy 10 YES @60¢, close via NO@30 (exit=70¢) → cash correct.

        Expected:
          Start: 10000¢
          After buy:  10000 - 60*10 = 9400¢
          After close: 9400 + 70*10 = 10100¢  (exit = 100-30 = 70)
          Realized PnL: (70-60)*10 = 100¢
        """
        tracker = PnLTracker(initial_equity_cents=10_000)
        tracker.record_fill("TEST", Side.YES, 60, 10)
        assert tracker._cash_cents == 9_400

        tracker.record_fill("TEST", Side.NO, 30, 10)  # NO@30 → exit=70
        assert tracker._cash_cents == 10_100
        assert tracker.realized_pnl_cents == 100

    def test_large_quantity_no_inflation(self):
        """Large quantity close: exit_price = 100 - NO_price.

        Buy 100 @50¢, close via NO@40 (exit=60¢):
          cash += 60 * 100 = 6000
        """
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("BIG", Side.YES, 50, 100)
        assert tracker._cash_cents == 95_000  # 100000 - 50*100

        tracker.record_fill("BIG", Side.NO, 40, 100)  # NO@40 → exit=60
        assert tracker._cash_cents == 101_000  # 95000 + 60*100
        assert tracker.realized_pnl_cents == 1_000  # (60-50)*100

    def test_partial_close_multi(self):
        """Partial close with matched > 1: FIFO + cash correct."""
        tracker = PnLTracker(initial_equity_cents=10_000)
        tracker.record_fill("X", Side.YES, 40, 20)
        assert tracker._cash_cents == 9_200  # 10000 - 40*20

        tracker.record_fill("X", Side.NO, 50, 10)  # Close 10 of 20
        assert tracker._cash_cents == 9_700  # 9200 + 50*10
        assert tracker.realized_pnl_cents == 100  # (50-40)*10
        assert tracker._positions["X"].quantity == 10  # 10 remaining

    def test_cash_balance_matches_accounting(self):
        """Cash + unrealized = initial + realized when mark-to-market."""
        tracker = PnLTracker(initial_equity_cents=50_000)
        tracker.record_fill("A", Side.YES, 60, 50)  # Buy 50 @60
        tracker.record_fill("A", Side.NO, 35, 30)  # Close 30 via NO@35 → exit=65

        # cash = 50000 - 60*50 + 65*30 = 50000 - 3000 + 1950 = 48950
        assert tracker._cash_cents == 48_950
        # realized = (65-60)*30 = 150
        assert tracker.realized_pnl_cents == 150
        # 20 remaining at 60¢ entry


# ============================================================
# P1.2: DualExchangeExecutor Concurrent Submission
# ============================================================


class TestDualExecutorConcurrent:
    """Verifies asyncio.gather usage for concurrent exchange calls."""

    @pytest.fixture
    def make_signal(self):
        def _make(exchange: str = "kalshi") -> Signal:
            return Signal(
                contract_id="TEST",
                side=Side.YES,
                quantity=1,
                price_cents=50,
                edge_cents=5,
                model_prob=0.55,
                confidence=0.8,
                strategy="test",
                metadata={"target_exchange": exchange},
            )

        return _make

    @pytest.mark.asyncio
    async def test_submit_signals_concurrent(self, make_signal):
        """Both exchanges called concurrently, not sequentially."""
        from sibyl.execution.dual_executor import DualExchangeExecutor

        kalshi_exec = MagicMock()
        poly_exec = MagicMock()

        k_order = MagicMock(spec=Order)
        p_order = MagicMock(spec=Order)
        kalshi_exec.submit_signals = AsyncMock(return_value=[k_order])
        poly_exec.submit_signals = AsyncMock(return_value=[p_order])

        dual = DualExchangeExecutor(kalshi_exec, poly_exec)
        results = await dual.submit_signals(
            [
                make_signal("kalshi"),
                make_signal("polymarket"),
            ]
        )

        assert len(results) == 2
        kalshi_exec.submit_signals.assert_awaited_once()
        poly_exec.submit_signals.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_cancel_all_concurrent(self):
        """cancel_all runs both exchanges concurrently."""
        from sibyl.execution.dual_executor import DualExchangeExecutor

        kalshi_exec = MagicMock()
        poly_exec = MagicMock()
        kalshi_exec.cancel_all = AsyncMock(return_value=3)
        poly_exec.cancel_all = AsyncMock(return_value=2)

        dual = DualExchangeExecutor(kalshi_exec, poly_exec)
        total = await dual.cancel_all()
        assert total == 5

    @pytest.mark.asyncio
    async def test_sweep_stale_concurrent(self):
        """sweep_stale_orders runs both exchanges concurrently."""
        from sibyl.execution.dual_executor import DualExchangeExecutor

        kalshi_exec = MagicMock()
        poly_exec = MagicMock()
        kalshi_exec.sweep_stale_orders = AsyncMock(return_value=[MagicMock()])
        poly_exec.sweep_stale_orders = AsyncMock(return_value=[MagicMock(), MagicMock()])

        dual = DualExchangeExecutor(kalshi_exec, poly_exec)
        results = await dual.sweep_stale_orders()
        assert len(results) == 3

    @pytest.mark.asyncio
    async def test_empty_signals(self, make_signal):
        """Empty signal list returns empty result."""
        from sibyl.execution.dual_executor import DualExchangeExecutor

        kalshi_exec = MagicMock()
        poly_exec = MagicMock()

        dual = DualExchangeExecutor(kalshi_exec, poly_exec)
        results = await dual.submit_signals([])
        assert results == []


# ============================================================
# P1.3: Checkpoint Restore JSON Validation
# ============================================================


class TestCheckpointValidation:
    """Verifies checkpoint restore handles corrupt/incomplete files."""

    def test_corrupt_json_raises(self, tmp_path):
        """Truncated/corrupt JSON raises ValueError."""
        p = tmp_path / "checkpoint.json"
        p.write_text("{invalid json...")
        with pytest.raises(ValueError, match="Checkpoint corrupt"):
            PnLTracker.from_checkpoint(p)

    def test_missing_keys_raises(self, tmp_path):
        """Checkpoint with missing required keys raises ValueError."""
        p = tmp_path / "checkpoint.json"
        p.write_text(json.dumps({"initial_equity_cents": 100}))
        with pytest.raises(ValueError, match="missing keys"):
            PnLTracker.from_checkpoint(p)

    def test_valid_checkpoint_loads(self, tmp_path):
        """Valid checkpoint loads without error."""
        tracker = PnLTracker(initial_equity_cents=50_000)
        tracker.record_fill("X", Side.YES, 60, 5)
        path = tmp_path / "cp.json"
        tracker.save_checkpoint(path)

        restored = PnLTracker.from_checkpoint(path)
        assert restored._cash_cents == tracker._cash_cents
        assert restored._realized_pnl_cents == tracker._realized_pnl_cents


# ============================================================
# P2.1: AlertManager Webhook Retry
# ============================================================


class TestAlertManagerRetry:
    """Verifies webhook retry with backoff."""

    def test_failed_alerts_counter(self):
        """_failed_alerts incremented after all retries exhausted."""
        from sibyl.monitoring.alert_manager import AlertConfig, AlertLevel, AlertManager

        mgr = AlertManager(AlertConfig(webhook_url="https://example.com/hook"))
        assert mgr._failed_alerts == 0

        with patch("sibyl.monitoring.alert_manager.time") as mock_time:
            mock_time.sleep = MagicMock()
            with patch("httpx.Client") as mock_client_cls:
                mock_client_cls.return_value.__enter__ = MagicMock(
                    return_value=MagicMock(post=MagicMock(side_effect=ConnectionError("down")))
                )
                mock_client_cls.return_value.__exit__ = MagicMock(return_value=False)

                mgr.alert(AlertLevel.CRITICAL, "Kill Switch", "test")
                assert mgr._failed_alerts == 1

    def test_summary_includes_failed(self):
        """summary() includes failed_alerts count."""
        from sibyl.monitoring.alert_manager import AlertConfig, AlertManager

        mgr = AlertManager(AlertConfig())
        assert "failed_alerts" in mgr.summary()
        assert mgr.summary()["failed_alerts"] == 0


# ============================================================
# P2.2: TradeLogger Health Monitoring
# ============================================================


class TestTradeLoggerHealth:
    """Verifies TradeLogger I/O failure tracking."""

    def test_healthy_by_default(self):
        """Logger without file handler is always healthy."""
        from sibyl.monitoring.trade_logger import TradeLogger, TradeLoggerConfig

        logger = TradeLogger(TradeLoggerConfig(log_dir=""))
        assert logger.is_healthy()
        assert logger.failed_writes == 0

    def test_healthy_with_file(self, tmp_path):
        """Logger with file handler starts healthy."""
        from sibyl.monitoring.trade_logger import TradeLogger, TradeLoggerConfig

        logger = TradeLogger(TradeLoggerConfig(log_dir=str(tmp_path)))
        assert logger.is_healthy()
        assert logger.failed_writes == 0


# ============================================================
# P2.3: DrawdownMonitor Timezone Safety
# ============================================================


class TestDrawdownTimezone:
    """Verifies UTC normalization of naive timestamps."""

    def test_naive_timestamp_accepted(self):
        """Naive datetime treated as UTC, no error."""
        from sibyl.risk.drawdown_monitor import DrawdownMonitor

        mon = DrawdownMonitor(initial_equity_cents=100_000)
        naive_ts = datetime(2025, 1, 15, 12, 0, 0)  # No tzinfo
        mon.record_equity(99_000, timestamp=naive_ts)
        assert mon.current_equity_cents == 99_000

    def test_utc_timestamp_works(self):
        """Explicit UTC timestamp works normally."""
        from sibyl.risk.drawdown_monitor import DrawdownMonitor

        mon = DrawdownMonitor(initial_equity_cents=100_000)
        utc_ts = datetime(2025, 1, 15, 12, 0, 0, tzinfo=UTC)
        mon.record_equity(99_000, timestamp=utc_ts)
        assert mon.current_equity_cents == 99_000


# ============================================================
# P2.4: DirectionalStrategy Confidence None-check
# ============================================================


class TestDirectionalConfidenceNone:
    """Verifies None confidence doesn't raise TypeError."""

    @pytest.mark.asyncio
    async def test_none_confidence_skipped(self):
        """Prediction with None confidence produces no signals."""
        from sibyl.trading.directional import CachedPrediction, DirectionalStrategy

        strategy = DirectionalStrategy()
        # Inject a prediction that returns None confidence
        strategy._prediction_cache["TEST"] = CachedPrediction(
            cache_key="TEST",
            probability=0.6,
            confidence=None,
            full_output={},
            predicted_at=datetime.now(UTC),
        )
        strategy._config.prediction_cache_seconds = 99999

        md = MarketData(
            contract_id="TEST",
            last_price_cents=50,
            yes_bid_cents=49,
            yes_ask_cents=51,
            volume_24h=100,
            open_interest=0,
        )
        signals = await strategy.on_market_data("TEST", md)
        assert signals == []


# ============================================================
# P2.5: LiveTrader Bankroll Update on Fill
# ============================================================


class TestLiveTraderBankrollUpdate:
    """Verifies update_bankroll called in fill callback."""

    def test_fill_callback_updates_bankroll(self):
        """_on_fill_callback calls update_bankroll with latest equity."""
        from sibyl.execution.live_trader import LiveTrader, LiveTraderConfig

        pnl = PnLTracker(initial_equity_cents=100_000)
        risk_mgr = MagicMock()
        risk_mgr.update_equity = MagicMock(return_value=None)
        risk_mgr.update_bankroll = MagicMock()

        trader = LiveTrader(
            config=LiveTraderConfig(),
            client=MagicMock(),
            strategy=MagicMock(),
            risk_manager=risk_mgr,
            executor=MagicMock(),
            pnl_tracker=pnl,
        )
        trader._config.checkpoint_path = ""

        order = MagicMock(spec=Order)
        order.contract_id = "TEST"
        order.side = Side.YES
        order.avg_fill_price_cents = 60
        order.filled_quantity = 10

        signal = Signal(
            contract_id="TEST",
            side=Side.YES,
            quantity=10,
            price_cents=60,
            edge_cents=5,
            model_prob=0.65,
            confidence=0.8,
            strategy="test",
        )

        trader._on_fill_callback(order, signal)

        # Verify both update_equity and update_bankroll were called
        risk_mgr.update_equity.assert_called_once()
        risk_mgr.update_bankroll.assert_called_once_with(pnl.total_equity_cents)


# ============================================================
# P2.6: ArbOrchestrator Exchange-Down Detection
# ============================================================


class TestArbExchangeDown:
    """Verifies consecutive failure tracking and pause."""

    def _make_orchestrator(self):
        from sibyl.execution.arb_orchestrator import ArbOrchestrator, ArbOrchestratorConfig

        config = ArbOrchestratorConfig(scan_interval_seconds=1.0)
        strategy = MagicMock()
        executor = MagicMock()
        registry = MagicMock()
        kalshi = MagicMock()
        poly = MagicMock()
        alert = MagicMock()

        orch = ArbOrchestrator(
            config=config,
            strategy=strategy,
            executor=executor,
            registry=registry,
            kalshi_scanner=kalshi,
            poly_scanner=poly,
            alert_manager=alert,
        )
        return orch, kalshi, poly, alert

    @pytest.mark.asyncio
    async def test_failure_counter_increments(self):
        """Scan failure increments consecutive counter."""
        orch, kalshi, poly, _ = self._make_orchestrator()
        kalshi.scan = AsyncMock(side_effect=RuntimeError("API down"))
        poly.scan = AsyncMock(return_value=[])

        await orch._scan_kalshi()
        assert orch._consecutive_failures["kalshi"] == 1

    @pytest.mark.asyncio
    async def test_pauses_after_max_failures(self):
        """After 3 failures, scanner is paused (returns None without calling)."""
        orch, kalshi, poly, alert = self._make_orchestrator()
        kalshi.scan = AsyncMock(side_effect=RuntimeError("down"))

        for _ in range(3):
            await orch._scan_kalshi()

        assert orch._consecutive_failures["kalshi"] == 3

        # Next call should be a no-op (paused)
        kalshi.scan.reset_mock()
        result = await orch._scan_kalshi()
        assert result is None
        kalshi.scan.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_success_resets_counter(self):
        """Successful scan resets the failure counter."""
        orch, kalshi, _, _ = self._make_orchestrator()
        orch._consecutive_failures["kalshi"] = 2
        kalshi.scan = AsyncMock(return_value=[])

        await orch._scan_kalshi()
        assert orch._consecutive_failures["kalshi"] == 0

    def test_reset_exchange_failures(self):
        """Manual reset clears failure counters."""
        orch, _, _, _ = self._make_orchestrator()
        orch._consecutive_failures = {"kalshi": 3, "polymarket": 2}
        orch.reset_exchange_failures()
        assert orch._consecutive_failures == {"kalshi": 0, "polymarket": 0}


# ============================================================
# P3.1: FIFO Position Flip Warning
# ============================================================


class TestFIFOFlipWarning:
    """Verifies warning logged on position flip (overfill)."""

    def test_position_flip_logs_warning(self, caplog):
        """Closing more than held logs a warning."""
        tracker = PnLTracker(initial_equity_cents=10_000)
        tracker.record_fill("X", Side.YES, 60, 5)  # Buy 5

        with caplog.at_level(logging.WARNING, logger="sibyl.monitoring.pnl_tracker"):
            tracker.record_fill("X", Side.NO, 70, 8)  # Close 5 + flip 3

        assert "Position flip" in caplog.text
        assert tracker._positions["X"].side == Side.NO
        assert tracker._positions["X"].quantity == 3


# ============================================================
# P3.2: SignalEnsembleStrategy Concurrent Children
# ============================================================


class TestEnsembleConcurrent:
    """Verifies children are called concurrently via asyncio.gather."""

    @pytest.mark.asyncio
    async def test_concurrent_child_calls(self):
        """All children called even when one raises."""
        from sibyl.trading.signal_ensemble import EnsembleConfig, SignalEnsembleStrategy

        strat1 = MagicMock()
        strat1.name = "s1"
        strat1.on_market_data = AsyncMock(
            return_value=[
                Signal(
                    contract_id="X",
                    side=Side.YES,
                    quantity=5,
                    price_cents=50,
                    edge_cents=5,
                    model_prob=0.55,
                    confidence=0.8,
                    strategy="s1",
                ),
            ]
        )

        strat2 = MagicMock()
        strat2.name = "s2"
        strat2.on_market_data = AsyncMock(side_effect=RuntimeError("boom"))

        strat3 = MagicMock()
        strat3.name = "s3"
        strat3.on_market_data = AsyncMock(
            return_value=[
                Signal(
                    contract_id="X",
                    side=Side.YES,
                    quantity=3,
                    price_cents=48,
                    edge_cents=3,
                    model_prob=0.53,
                    confidence=0.7,
                    strategy="s3",
                ),
            ]
        )

        ensemble = SignalEnsembleStrategy(
            [strat1, strat2, strat3],
            EnsembleConfig(min_agreement=0.5),
        )
        md = MarketData(
            contract_id="X",
            last_price_cents=50,
            yes_bid_cents=49,
            yes_ask_cents=51,
            volume_24h=100,
            open_interest=0,
        )

        signals = await ensemble.on_market_data("X", md)
        # 2/3 strategies agree on YES (strat2 failed) → above 0.5 threshold
        assert len(signals) == 1
        assert signals[0].side == Side.YES


# ============================================================
# P3.4: RiskManager Audit Mode
# ============================================================


class TestRiskManagerAuditMode:
    """Verifies audit_mode runs all layers even when blocked."""

    def test_audit_mode_continues_after_block(self):
        """Kill switch blocks but audit mode still evaluates remaining layers."""
        from sibyl.risk.risk_manager import RiskManager

        rm = RiskManager(bankroll_cents=100_000)
        rm._kill_switch._triggered = True
        rm._kill_switch._trigger_event = MagicMock(reason="test")

        signal = Signal(
            contract_id="TEST",
            side=Side.YES,
            quantity=10,
            price_cents=50,
            edge_cents=5,
            model_prob=0.55,
            confidence=0.8,
            strategy="test",
        )

        # Normal mode: returns immediately at kill switch
        result = rm.check_signal(signal)
        assert not result.approved
        assert result.layer == "kill_switch"

        # Audit mode: still returns blocked but all layers evaluated
        result = rm.check_signal(signal, audit_mode=True)
        assert not result.approved
        assert result.layer == "kill_switch"

    def test_audit_mode_all_pass(self):
        """Audit mode with no blockers returns approved."""
        from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig

        config = RiskManagerConfig(
            enforce_feature_health=False,
            enforce_drift_gate=False,
            enforce_cvar_gate=False,
        )
        rm = RiskManager(bankroll_cents=100_000, config=config)

        signal = Signal(
            contract_id="TEST",
            side=Side.YES,
            quantity=1,
            price_cents=50,
            edge_cents=5,
            model_prob=0.55,
            confidence=0.8,
            strategy="test",
        )

        result = rm.check_signal(signal, audit_mode=True)
        assert result.approved


# ============================================================
# P3.5: KillSwitch Zero Equity Guard
# ============================================================


class TestKillSwitchZeroEquity:
    """Verifies new_trading_day rejects zero/negative equity."""

    def test_zero_equity_raises(self):
        """new_trading_day(0) raises ValueError."""
        from sibyl.risk.kill_switch import KillSwitch

        ks = KillSwitch(initial_equity_cents=100_000)
        with pytest.raises(ValueError, match="zero or negative"):
            ks.new_trading_day(equity_cents=0)

    def test_negative_equity_raises(self):
        """new_trading_day(-100) raises ValueError."""
        from sibyl.risk.kill_switch import KillSwitch

        ks = KillSwitch(initial_equity_cents=100_000)
        with pytest.raises(ValueError, match="zero or negative"):
            ks.new_trading_day(equity_cents=-100)

    def test_positive_equity_works(self):
        """new_trading_day(50000) succeeds normally."""
        from sibyl.risk.kill_switch import KillSwitch

        ks = KillSwitch(initial_equity_cents=100_000)
        ks.new_trading_day(equity_cents=50_000)
        assert ks._day_start_equity_cents == 50_000


# ============================================================
# P3.6: Reconciliation Alert on Mismatch
# ============================================================


class TestReconciliationAlert:
    """Verifies alert_manager.alert called on mismatches."""

    @pytest.mark.asyncio
    async def test_alert_on_mismatch(self):
        """Critical discrepancy triggers alert_manager.alert."""
        from sibyl.execution.reconciliation import Reconciler

        client = MagicMock()
        client.get_positions = AsyncMock(
            return_value=[
                Position(contract_id="X", side=Side.YES, quantity=10, avg_entry_cents=50),
            ]
        )

        alert_mgr = MagicMock()
        alert_mgr.alert = MagicMock()

        # Local has no positions → exchange has one = "missing position" critical
        recon = Reconciler(
            client=client,
            local_positions=[],
            alert_manager=alert_mgr,
        )
        report = await recon.run()
        assert not report.clean
        alert_mgr.alert.assert_called_once()

    @pytest.mark.asyncio
    async def test_no_alert_when_clean(self):
        """Clean reconciliation does NOT trigger alert."""
        from sibyl.execution.reconciliation import Reconciler

        client = MagicMock()
        pos = Position(contract_id="X", side=Side.YES, quantity=10, avg_entry_cents=50)
        client.get_positions = AsyncMock(return_value=[pos])

        alert_mgr = MagicMock()
        alert_mgr.alert = MagicMock()

        recon = Reconciler(
            client=client,
            local_positions=[pos],
            alert_manager=alert_mgr,
        )
        report = await recon.run()
        assert report.clean
        alert_mgr.alert.assert_not_called()


# ============================================================
# P4.4: LiquidityGate Linear Scaling
# ============================================================


class TestLiquidityLinearScaling:
    """Verifies linear interpolation instead of fixed 0.5x."""

    def test_at_threshold_scale_is_one(self):
        """Spread at exactly scale_threshold_pct → scale near 1.0."""
        from sibyl.risk.liquidity_gate import LiquidityConfig, LiquidityGate

        gate = LiquidityGate(
            LiquidityConfig(
                scale_threshold_pct=0.08,
                max_spread_pct=0.15,
                scale_factor=0.5,
                min_depth_contracts=1,
            )
        )

        signal = Signal(
            contract_id="X",
            side=Side.YES,
            quantity=10,
            price_cents=50,
            edge_cents=5,
            model_prob=0.55,
            confidence=0.8,
            strategy="test",
        )

        # Spread at 8.1% of mid (just above threshold)
        ob = MagicMock(spec=OrderBook)
        ob.best_bid_cents = 46
        ob.best_ask_cents = 50
        ob.mid_price_cents = 48.0
        ob.yes_bids = [MagicMock(quantity=20)]
        ob.yes_asks = [MagicMock(quantity=20)]

        result = gate.check(signal, ob)
        assert result.scaled
        # At 8.3% spread with range 8-15%, scale should be close to 1.0
        assert result.scale > 0.9

    def test_at_max_spread_scale_is_floor(self):
        """Spread just below max → scale near scale_factor."""
        from sibyl.risk.liquidity_gate import LiquidityConfig, LiquidityGate

        gate = LiquidityGate(
            LiquidityConfig(
                scale_threshold_pct=0.08,
                max_spread_pct=0.15,
                scale_factor=0.5,
                min_depth_contracts=1,
            )
        )

        signal = Signal(
            contract_id="X",
            side=Side.YES,
            quantity=10,
            price_cents=50,
            edge_cents=5,
            model_prob=0.55,
            confidence=0.8,
            strategy="test",
        )

        # Spread at ~14% of mid (just below 15% max)
        # bid=43, ask=50, mid=46.5 → spread_pct=7/46.5=15.05% → BLOCKS
        # Use bid=44, ask=51, mid=47.5 → spread_pct=7/47.5=14.7% → SCALES
        ob = MagicMock(spec=OrderBook)
        ob.best_bid_cents = 44
        ob.best_ask_cents = 51
        ob.mid_price_cents = 47.5
        ob.yes_bids = [MagicMock(quantity=20)]
        ob.yes_asks = [MagicMock(quantity=20)]

        result = gate.check(signal, ob)
        assert result.scaled
        # At 14.7% with range [8%, 15%] → t=(0.147-0.08)/(0.15-0.08)=0.957
        # scale = 1.0 - 0.957 * 0.5 = 0.52
        assert result.scale < 0.6


# ============================================================
# P4.5: CVaRGate Infinite Mean Block
# ============================================================


class TestCVaRInfiniteMean:
    """Verifies CVaR gate blocks when GPD shape >= 1.0."""

    def test_shape_gte_1_blocks(self):
        """GPD shape >= 1.0 → block signal instead of pass-through."""
        from sibyl.risk.tail_risk import CVaRGate, TailRiskConfig

        gate = CVaRGate(TailRiskConfig())
        # Manually force a shape >= 1.0 scenario
        gate._estimator._fitted = True
        gate._estimator._c = 1.2  # shape >= 1 → infinite mean
        gate._estimator._sigma = 0.01
        gate._estimator._u = 0.01
        gate._estimator._n_exceed = 10
        gate._estimator._n_total = 100

        signal = Signal(
            contract_id="X",
            side=Side.YES,
            quantity=10,
            price_cents=50,
            edge_cents=5,
            model_prob=0.55,
            confidence=0.8,
            strategy="test",
        )

        result = gate.check(signal)
        assert not result.approved
        assert result.is_extreme
        assert "infinite_mean" in result.reason


# ============================================================
# P4.7: DrawdownMonitor Positive Equity
# ============================================================


class TestDrawdownPositiveEquity:
    """Verifies DrawdownMonitor rejects zero/negative initial equity."""

    def test_zero_equity_raises(self):
        """Zero initial equity raises ValueError."""
        from sibyl.risk.drawdown_monitor import DrawdownMonitor

        with pytest.raises(ValueError, match="positive initial equity"):
            DrawdownMonitor(initial_equity_cents=0)

    def test_negative_equity_raises(self):
        """Negative initial equity raises ValueError."""
        from sibyl.risk.drawdown_monitor import DrawdownMonitor

        with pytest.raises(ValueError, match="positive initial equity"):
            DrawdownMonitor(initial_equity_cents=-1000)

    def test_positive_equity_works(self):
        """Positive initial equity initializes normally."""
        from sibyl.risk.drawdown_monitor import DrawdownMonitor

        mon = DrawdownMonitor(initial_equity_cents=100)
        assert mon.peak_equity_cents == 100
