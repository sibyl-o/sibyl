"""Tests for Phase 7: Dual-Client Orchestration + Registry Cleanup.

Covers:
  - 7A: DualExchangeExecutor signal routing
  - 7B: ArbOrchestrator scan-execute-monitor loop
  - 7C: Factory create_arb_trader + config schema
  - 7D: Research registry status corrections
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sibyl.domains.crypto.contract_matcher import CanonicalContract, MatchedContract
from sibyl.domains.crypto.contract_registry import (
    ExchangeContractInfo,
    UnifiedContractEntry,
    UnifiedContractRegistry,
)
from sibyl.execution.dual_executor import DualExchangeExecutor
from sibyl.execution.trade_executor import (
    TradeExecutor,
)
from sibyl.markets.base import Order, OrderStatus, Side
from sibyl.trading.cross_exchange_arb import (
    CrossExchangeArbStrategy,
)
from sibyl.trading.signal import Signal

# ============================================================
# Helpers
# ============================================================


async def _wait_until(predicate, *, timeout: float = 3.0, interval: float = 0.005) -> bool:
    """Poll ``predicate()`` until truthy or ``timeout`` elapses.

    Replaces fixed ``await asyncio.sleep(...)`` in tests that race a
    background task scheduled on the loop: returns as soon as the work is
    done (fast) and waits up to a generous ceiling under load (non-flaky).
    """
    import asyncio

    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return bool(predicate())


def _make_signal(
    target_exchange: str = "kalshi",
    contract_id: str = "TEST-CONTRACT",
    side: Side = Side.YES,
    price_cents: int = 50,
    **extra_meta,
) -> Signal:
    """Build a minimal Signal with target_exchange metadata."""
    meta = {"target_exchange": target_exchange, **extra_meta}
    return Signal(
        contract_id=contract_id,
        side=side,
        quantity=10,
        price_cents=price_cents,
        edge_cents=5,
        model_prob=0.55,
        confidence=0.8,
        strategy="cross_exchange_arb",
        domain="crypto",
        metadata=meta,
    )


def _make_order(
    order_id: str = "ORD-1",
    status: OrderStatus = OrderStatus.FILLED,
    price_cents: int = 50,
    filled_qty: int = 10,
) -> Order:
    """Build a minimal Order for testing."""
    return Order(
        order_id=order_id,
        contract_id="TEST",
        side=Side.YES,
        price_cents=price_cents,
        quantity=10,
        status=status,
        avg_fill_price_cents=price_cents,
        filled_quantity=filled_qty,
    )


def _make_matched(
    kalshi_yes: int = 40,
    poly_yes: int = 55,
    asset: str = "BTC",
    strike: int = 100000,
) -> MatchedContract:
    """Build a MatchedContract for arb testing."""
    return MatchedContract(
        canonical=CanonicalContract(
            asset=asset,
            strike=strike,
            expiry_date="2026-03-01",
            direction="above",
        ),
        kalshi_ticker=f"KXBTC-26MAR01-T{strike}",
        kalshi_yes_cents=kalshi_yes,
        polymarket_token_id="0xabc123",
        polymarket_yes_cents=poly_yes,
        price_diff_cents=kalshi_yes - poly_yes,
    )


def _mock_executor(name: str = "kalshi") -> TradeExecutor:
    """Create a mock TradeExecutor."""
    executor = MagicMock(spec=TradeExecutor)
    executor.submit_signal = AsyncMock(return_value=_make_order())
    executor.submit_signals = AsyncMock(return_value=[_make_order()])
    executor.cancel_all = AsyncMock(return_value=3)
    executor.sweep_stale_orders = AsyncMock(return_value=[])
    executor.on_fill = None
    executor.stats = {
        "submitted": 10,
        "filled": 8,
        "rejected": 2,
        "active_orders": 1,
        "tracked_total": 15,
    }
    return executor


# ============================================================
# 7A: DualExchangeExecutor
# ============================================================


class TestDualExchangeExecutor:
    """Tests for DualExchangeExecutor signal routing."""

    def _make_dual(self):
        kalshi = _mock_executor("kalshi")
        poly = _mock_executor("polymarket")
        return DualExchangeExecutor(kalshi, poly), kalshi, poly

    @pytest.mark.asyncio
    async def test_routes_kalshi_signal(self):
        """Signals with target_exchange=kalshi route to kalshi executor."""
        dual, kalshi, poly = self._make_dual()
        signal = _make_signal(target_exchange="kalshi")
        await dual.submit_signal(signal)
        kalshi.submit_signal.assert_awaited_once_with(signal)
        poly.submit_signal.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_routes_polymarket_signal(self):
        """Signals with target_exchange=polymarket route to polymarket executor."""
        dual, kalshi, poly = self._make_dual()
        signal = _make_signal(target_exchange="polymarket")
        await dual.submit_signal(signal)
        poly.submit_signal.assert_awaited_once_with(signal)
        kalshi.submit_signal.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_routes_default_to_kalshi(self):
        """Signals without target_exchange default to kalshi."""
        dual, kalshi, poly = self._make_dual()
        signal = Signal(
            contract_id="TEST",
            side=Side.YES,
            quantity=10,
            price_cents=50,
            edge_cents=5,
            model_prob=0.55,
            confidence=0.8,
            strategy="directional",
            metadata={},
        )
        await dual.submit_signal(signal)
        kalshi.submit_signal.assert_awaited_once()
        poly.submit_signal.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_submit_signals_mixed_batch(self):
        """Mixed batch routes correctly to each executor."""
        dual, kalshi, poly = self._make_dual()
        signals = [
            _make_signal(target_exchange="kalshi", contract_id="K1"),
            _make_signal(target_exchange="polymarket", contract_id="P1"),
            _make_signal(target_exchange="kalshi", contract_id="K2"),
            _make_signal(target_exchange="polymarket", contract_id="P2"),
        ]
        kalshi.submit_signals = AsyncMock(return_value=[_make_order(), _make_order()])
        poly.submit_signals = AsyncMock(return_value=[_make_order(), _make_order()])

        results = await dual.submit_signals(signals)
        assert len(results) == 4

        # Kalshi got 2 signals
        k_args = kalshi.submit_signals.call_args[0][0]
        assert len(k_args) == 2
        assert all(s.metadata["target_exchange"] == "kalshi" for s in k_args)

        # Poly got 2 signals
        p_args = poly.submit_signals.call_args[0][0]
        assert len(p_args) == 2
        assert all(s.metadata["target_exchange"] == "polymarket" for s in p_args)

    @pytest.mark.asyncio
    async def test_submit_signals_empty(self):
        """Empty signal list returns empty results."""
        dual, _, _ = self._make_dual()
        results = await dual.submit_signals([])
        assert results == []

    @pytest.mark.asyncio
    async def test_cancel_all_both_exchanges(self):
        """cancel_all cancels on both and sums counts."""
        dual, kalshi, poly = self._make_dual()
        kalshi.cancel_all = AsyncMock(return_value=5)
        poly.cancel_all = AsyncMock(return_value=3)

        total = await dual.cancel_all()
        assert total == 8
        kalshi.cancel_all.assert_awaited_once()
        poly.cancel_all.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_cancel_all_with_contract_id(self):
        """cancel_all passes contract_id to both executors."""
        dual, kalshi, poly = self._make_dual()
        await dual.cancel_all(contract_id="CONTRACT-123")
        kalshi.cancel_all.assert_awaited_once_with("CONTRACT-123")
        poly.cancel_all.assert_awaited_once_with("CONTRACT-123")

    @pytest.mark.asyncio
    async def test_sweep_stale_both(self):
        """sweep_stale_orders merges results from both executors."""
        dual, kalshi, poly = self._make_dual()
        k_order = _make_order(order_id="K-1")
        p_order = _make_order(order_id="P-1")
        kalshi.sweep_stale_orders = AsyncMock(return_value=[k_order])
        poly.sweep_stale_orders = AsyncMock(return_value=[p_order])

        results = await dual.sweep_stale_orders()
        assert len(results) == 2
        assert results[0].order_id == "K-1"
        assert results[1].order_id == "P-1"

    def test_stats_merged(self):
        """Stats combine counts from both executors."""
        dual, kalshi, poly = self._make_dual()
        kalshi.stats = {"submitted": 10, "filled": 8, "rejected": 2, "active_orders": 1}
        poly.stats = {"submitted": 5, "filled": 4, "rejected": 1, "active_orders": 0}

        stats = dual.stats
        assert stats["submitted"] == 15
        assert stats["filled"] == 12
        assert stats["rejected"] == 3
        assert stats["active_orders"] == 1
        assert stats["kalshi"] == kalshi.stats
        assert stats["polymarket"] == poly.stats

    def test_set_on_fill_wires_both(self):
        """set_on_fill sets callback on both inner executors."""
        dual, kalshi, poly = self._make_dual()
        callback = MagicMock()
        dual.set_on_fill(callback)
        assert kalshi.on_fill is callback
        assert poly.on_fill is callback

    @pytest.mark.asyncio
    async def test_fill_callback_kalshi(self):
        """Fill from kalshi fires the shared callback."""
        dual, kalshi, poly = self._make_dual()
        callback = MagicMock()
        dual.set_on_fill(callback)

        # Simulate fill by directly calling the wired callback
        order = _make_order()
        signal = _make_signal(target_exchange="kalshi")
        kalshi.on_fill(order, signal)
        callback.assert_called_once_with(order, signal)

    @pytest.mark.asyncio
    async def test_fill_callback_polymarket(self):
        """Fill from polymarket fires the shared callback."""
        dual, kalshi, poly = self._make_dual()
        callback = MagicMock()
        dual.set_on_fill(callback)

        order = _make_order()
        signal = _make_signal(target_exchange="polymarket")
        poly.on_fill(order, signal)
        callback.assert_called_once_with(order, signal)


# ============================================================
# 7B: ArbOrchestrator
# ============================================================


class TestArbOrchestrator:
    """Tests for ArbOrchestrator scan-execute-monitor loop."""

    def _make_orchestrator(self, **kwargs):
        from sibyl.execution.arb_orchestrator import ArbOrchestrator, ArbOrchestratorConfig

        config = ArbOrchestratorConfig(scan_interval_seconds=1.0)
        strategy = MagicMock(spec=CrossExchangeArbStrategy)
        strategy.scan_opportunities = MagicMock(return_value=[])
        strategy.get_stale_pairs = MagicMock(return_value=[])
        strategy.abort_pair = MagicMock(return_value=True)
        strategy.summary = MagicMock(return_value={"completed_arbs": 0})
        strategy.on_fill = AsyncMock()

        dual = MagicMock(spec=DualExchangeExecutor)
        dual.submit_signals = AsyncMock(return_value=[])
        dual.cancel_all = AsyncMock(return_value=0)
        dual.set_on_fill = MagicMock()
        dual.stats = {"submitted": 0, "filled": 0, "rejected": 0, "active_orders": 0}

        registry = UnifiedContractRegistry()

        kalshi_scanner = MagicMock()
        kalshi_scanner.scan = AsyncMock(return_value=MagicMock(markets=[]))

        poly_scanner = MagicMock()
        poly_scanner.scan = AsyncMock(return_value=MagicMock(markets=[]))

        risk_manager = kwargs.get("risk_manager")
        alert_manager = kwargs.get("alert_manager")

        orch = ArbOrchestrator(
            config=config,
            strategy=strategy,
            executor=dual,
            registry=registry,
            kalshi_scanner=kalshi_scanner,
            poly_scanner=poly_scanner,
            risk_manager=risk_manager,
            alert_manager=alert_manager,
        )
        return orch, strategy, dual, registry, kalshi_scanner, poly_scanner

    @pytest.mark.asyncio
    async def test_start_wires_fill_callback(self):
        """start() wires fill callback to dual executor."""
        orch, _, dual, *_ = self._make_orchestrator()
        await orch.start()
        dual.set_on_fill.assert_called_once()
        assert orch._running is True

    @pytest.mark.asyncio
    async def test_stop_cancels_all(self):
        """stop() cancels orders on both exchanges."""
        orch, _, dual, *_ = self._make_orchestrator()
        orch._running = True
        await orch.stop()
        dual.cancel_all.assert_awaited_once()
        assert orch._running is False

    @pytest.mark.asyncio
    async def test_scan_cycle_parallel_scanners(self):
        """Both scanners are called during a scan cycle."""
        orch, _, _, _, k_scanner, p_scanner = self._make_orchestrator()
        await orch._scan_cycle()
        k_scanner.scan.assert_awaited_once()
        p_scanner.scan.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_scan_cycle_no_opportunity(self):
        """No signals when strategy finds no opportunities."""
        orch, strategy, dual, *_ = self._make_orchestrator()
        strategy.scan_opportunities.return_value = []
        await orch._scan_cycle()
        dual.submit_signals.assert_not_awaited()
        assert orch._scan_count == 1

    @pytest.mark.asyncio
    async def test_scan_cycle_detects_opportunity(self):
        """Signals are submitted when strategy finds opportunities."""
        orch, strategy, dual, registry, k_scanner, p_scanner = self._make_orchestrator()

        # Populate registry with a matched entry
        canonical = CanonicalContract(
            asset="BTC",
            strike=100000,
            expiry_date="2026-03-01",
            direction="above",
        )
        entry = UnifiedContractEntry(canonical=canonical)
        entry.exchanges["kalshi"] = ExchangeContractInfo(
            exchange="kalshi",
            contract_id="KXBTC-100K",
            price_yes_cents=40,
            price_no_cents=60,
        )
        entry.exchanges["polymarket"] = ExchangeContractInfo(
            exchange="polymarket",
            contract_id="0xabc",
            price_yes_cents=55,
            price_no_cents=45,
        )
        registry._entries[canonical.match_key] = entry
        registry._exchange_id_map["KXBTC-100K"] = canonical.match_key
        registry._exchange_id_map["0xabc"] = canonical.match_key

        # Strategy produces signals
        signals = [
            _make_signal(target_exchange="kalshi"),
            _make_signal(target_exchange="polymarket"),
        ]
        strategy.scan_opportunities.return_value = signals

        await orch._scan_cycle()
        dual.submit_signals.assert_awaited_once()
        submitted = dual.submit_signals.call_args[0][0]
        assert len(submitted) == 2

    @pytest.mark.asyncio
    async def test_scan_cycle_risk_blocks(self):
        """Risk manager rejections prevent signal submission."""
        risk_mgr = MagicMock()
        risk_result = MagicMock()
        risk_result.approved = False
        risk_result.layer = "kill_switch"
        risk_result.reason = "Kill switch active"
        risk_mgr.check_signal = MagicMock(return_value=risk_result)

        orch, strategy, dual, registry, *_ = self._make_orchestrator(risk_manager=risk_mgr)

        # Populate registry
        canonical = CanonicalContract(
            asset="BTC",
            strike=100000,
            expiry_date="2026-03-01",
            direction="above",
        )
        entry = UnifiedContractEntry(canonical=canonical)
        entry.exchanges["kalshi"] = ExchangeContractInfo(
            exchange="kalshi",
            contract_id="K1",
            price_yes_cents=40,
            price_no_cents=60,
        )
        entry.exchanges["polymarket"] = ExchangeContractInfo(
            exchange="polymarket",
            contract_id="P1",
            price_yes_cents=55,
            price_no_cents=45,
        )
        registry._entries[canonical.match_key] = entry
        registry._exchange_id_map["K1"] = canonical.match_key
        registry._exchange_id_map["P1"] = canonical.match_key

        strategy.scan_opportunities.return_value = [_make_signal()]
        await orch._scan_cycle()
        dual.submit_signals.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_scan_cycle_risk_approves(self):
        """Approved signals after risk check are submitted."""
        risk_mgr = MagicMock()
        signal = _make_signal()
        risk_result = MagicMock()
        risk_result.approved = True
        risk_result.signal = signal
        risk_mgr.check_signal = MagicMock(return_value=risk_result)

        orch, strategy, dual, registry, *_ = self._make_orchestrator(risk_manager=risk_mgr)

        # Populate registry
        canonical = CanonicalContract(
            asset="ETH",
            strike=5000,
            expiry_date="2026-03-01",
            direction="above",
        )
        entry = UnifiedContractEntry(canonical=canonical)
        entry.exchanges["kalshi"] = ExchangeContractInfo(
            exchange="kalshi",
            contract_id="K2",
            price_yes_cents=30,
            price_no_cents=70,
        )
        entry.exchanges["polymarket"] = ExchangeContractInfo(
            exchange="polymarket",
            contract_id="P2",
            price_yes_cents=50,
            price_no_cents=50,
        )
        registry._entries[canonical.match_key] = entry
        registry._exchange_id_map["K2"] = canonical.match_key
        registry._exchange_id_map["P2"] = canonical.match_key

        strategy.scan_opportunities.return_value = [signal]
        await orch._scan_cycle()
        dual.submit_signals.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_scanner_error_resilient(self):
        """One scanner failure doesn't crash the cycle."""
        orch, _, _, _, k_scanner, p_scanner = self._make_orchestrator()
        k_scanner.scan = AsyncMock(side_effect=Exception("Kalshi API down"))
        await orch._scan_cycle()  # Should not raise
        assert orch._scan_count == 1
        p_scanner.scan.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_stale_pair_abort(self):
        """Stale partial pairs are aborted."""
        from sibyl.trading.cross_exchange_arb import ArbLeg, ArbPair

        orch, strategy, dual, *_ = self._make_orchestrator()
        stale_pair = MagicMock(spec=ArbPair)
        stale_pair.pair_id = "stale-pair-123"
        stale_pair.status = "partial"
        stale_pair.matched = MagicMock()
        stale_pair.matched.canonical.match_key = "BTC:100000:2026-03-01:above"
        strategy.get_stale_pairs.return_value = [stale_pair]

        # abort_pair now returns the pair (or None)
        aborted = MagicMock(spec=ArbPair)
        aborted.kalshi_leg = MagicMock(spec=ArbLeg, status="cancelled", order_id="")
        aborted.polymarket_leg = MagicMock(spec=ArbLeg, status="cancelled", order_id="")
        strategy.abort_pair.return_value = aborted

        await orch._check_stale_pairs()
        strategy.abort_pair.assert_called_once_with("stale-pair-123")

    @pytest.mark.asyncio
    async def test_stale_pair_alert(self):
        """Alert manager is notified on stale pair abort."""
        from sibyl.trading.cross_exchange_arb import ArbLeg

        alert_mgr = MagicMock()
        orch, strategy, *_ = self._make_orchestrator(alert_manager=alert_mgr)

        stale_pair = MagicMock()
        stale_pair.pair_id = "stale-abc"
        stale_pair.status = "partial"
        stale_pair.matched = MagicMock()
        stale_pair.matched.canonical.match_key = "ETH:5000:2026-03-01:above"
        strategy.get_stale_pairs.return_value = [stale_pair]

        # abort_pair now returns a pair-like object
        aborted = MagicMock()
        aborted.kalshi_leg = MagicMock(spec=ArbLeg, status="cancelled", order_id="")
        aborted.polymarket_leg = MagicMock(spec=ArbLeg, status="cancelled", order_id="")
        strategy.abort_pair.return_value = aborted

        await orch._check_stale_pairs()
        alert_mgr.alert.assert_called_once()
        call_args = alert_mgr.alert.call_args
        assert "timeout" in call_args[0][1].lower()

    def test_to_matched_contracts_conversion(self):
        """UnifiedContractEntry → MatchedContract conversion works."""
        orch, *_ = self._make_orchestrator()
        canonical = CanonicalContract(
            asset="BTC",
            strike=100000,
            expiry_date="2026-03-01",
            direction="above",
        )
        entry = UnifiedContractEntry(canonical=canonical)
        entry.exchanges["kalshi"] = ExchangeContractInfo(
            exchange="kalshi",
            contract_id="K-TICK",
            price_yes_cents=40,
            price_no_cents=60,
        )
        entry.exchanges["polymarket"] = ExchangeContractInfo(
            exchange="polymarket",
            contract_id="0xpoly",
            price_yes_cents=55,
            price_no_cents=45,
        )

        result = orch._to_matched_contracts([entry])
        assert len(result) == 1
        mc = result[0]
        assert mc.kalshi_ticker == "K-TICK"
        assert mc.polymarket_token_id == "0xpoly"
        assert mc.kalshi_yes_cents == 40
        assert mc.polymarket_yes_cents == 55
        assert mc.price_diff_cents == -15

    def test_to_matched_contracts_skips_incomplete(self):
        """Entries missing one exchange are skipped."""
        orch, *_ = self._make_orchestrator()
        canonical = CanonicalContract(
            asset="BTC",
            strike=100000,
            expiry_date="2026-03-01",
            direction="above",
        )
        entry = UnifiedContractEntry(canonical=canonical)
        entry.exchanges["kalshi"] = ExchangeContractInfo(
            exchange="kalshi",
            contract_id="K1",
            price_yes_cents=40,
            price_no_cents=60,
        )
        # No polymarket entry
        result = orch._to_matched_contracts([entry])
        assert len(result) == 0

    def test_stats_combined(self):
        """Stats merge strategy summary and executor stats."""
        orch, strategy, dual, *_ = self._make_orchestrator()
        orch._scan_count = 5
        orch._signals_submitted = 12
        strategy.summary.return_value = {"completed_arbs": 3, "total_profit_cents": 150}
        dual.stats = {"submitted": 12, "filled": 10}

        stats = orch.stats
        assert stats["scan_count"] == 5
        assert stats["signals_submitted"] == 12
        assert stats["strategy"]["completed_arbs"] == 3
        assert stats["executor"]["submitted"] == 12

    @pytest.mark.asyncio
    async def test_fill_routes_to_strategy(self):
        """Fill callback delegates to strategy.on_fill."""
        orch, strategy, *_ = self._make_orchestrator()
        await orch.start()

        order = _make_order(price_cents=45)
        signal = _make_signal(target_exchange="kalshi", contract_id="FILL-TEST")

        # Call the fill callback directly (in a running event loop context)
        orch._on_fill_callback(order, signal)
        # The callback creates a task; wait for the event loop to process it.
        await _wait_until(lambda: strategy.on_fill.await_count > 0)
        strategy.on_fill.assert_awaited_once()


# ============================================================
# 7C: Factory + Config
# ============================================================


class TestConfigSchema:
    """Tests for CrossExchangeArbStrategyConfig in schema.py."""

    def test_arb_config_defaults(self):
        """CrossExchangeArbStrategyConfig has correct defaults."""
        from sibyl.config.schema import CrossExchangeArbStrategyConfig

        cfg = CrossExchangeArbStrategyConfig()
        assert cfg.enabled is False
        assert cfg.min_edge_cents == 5
        assert cfg.max_contracts_per_leg == 50
        assert cfg.cooldown_seconds == 10
        assert cfg.max_open_pairs == 20
        assert cfg.scan_interval_seconds == 15.0
        assert cfg.unhedged_timeout_seconds == 60.0

    def test_arb_config_in_strategy_configs(self):
        """StrategyConfigs includes cross_exchange_arb."""
        from sibyl.config.schema import StrategyConfigs

        configs = StrategyConfigs()
        assert hasattr(configs, "cross_exchange_arb")
        assert configs.cross_exchange_arb.enabled is False

    def test_sibyl_config_has_arb(self):
        """SibylConfig.strategies has cross_exchange_arb."""
        from sibyl.config.schema import SibylConfig

        cfg = SibylConfig()
        assert hasattr(cfg.strategies, "cross_exchange_arb")


class TestFactory:
    """Tests for create_arb_trader factory function."""

    def test_create_arb_trader_disabled(self):
        """Returns (trader, None) when arb is disabled in config."""
        from sibyl.config.schema import SibylConfig

        cfg = SibylConfig()
        cfg.strategies.cross_exchange_arb.enabled = False

        with patch("sibyl.cli.factory.create_live_trader") as mock_clt:
            mock_trader = MagicMock()
            mock_clt.return_value = mock_trader

            from sibyl.cli.factory import create_arb_trader

            trader, orch = create_arb_trader(cfg, paper=True)

            assert trader is mock_trader
            assert orch is None

    def test_create_arb_trader_paper(self):
        """Returns (trader, ArbOrchestrator) when arb is enabled."""
        from sibyl.config.schema import SibylConfig
        from sibyl.execution.arb_orchestrator import ArbOrchestrator

        cfg = SibylConfig()
        cfg.strategies.cross_exchange_arb.enabled = True

        with (
            patch("sibyl.cli.factory.create_live_trader") as mock_clt,
            patch("sibyl.cli.factory.create_market_client") as mock_cmc,
        ):
            mock_trader = MagicMock()
            mock_trader._client = MagicMock()
            mock_trader._risk_manager = MagicMock()
            mock_trader._alert_manager = MagicMock()
            mock_clt.return_value = mock_trader
            mock_cmc.return_value = MagicMock()

            from sibyl.cli.factory import create_arb_trader

            trader, orch = create_arb_trader(cfg, paper=True)

            assert trader is mock_trader
            assert isinstance(orch, ArbOrchestrator)

    def test_create_arb_trader_config_propagation(self):
        """Config values flow to the orchestrator."""
        from sibyl.config.schema import SibylConfig

        cfg = SibylConfig()
        cfg.strategies.cross_exchange_arb.enabled = True
        cfg.strategies.cross_exchange_arb.scan_interval_seconds = 30.0
        cfg.strategies.cross_exchange_arb.min_edge_cents = 10

        with (
            patch("sibyl.cli.factory.create_live_trader") as mock_clt,
            patch("sibyl.cli.factory.create_market_client") as mock_cmc,
        ):
            mock_trader = MagicMock()
            mock_trader._client = MagicMock()
            mock_trader._risk_manager = MagicMock()
            mock_trader._alert_manager = MagicMock()
            mock_clt.return_value = mock_trader
            mock_cmc.return_value = MagicMock()

            from sibyl.cli.factory import create_arb_trader

            trader, orch = create_arb_trader(cfg, paper=True)

            assert orch._config.scan_interval_seconds == 30.0
            # Strategy config should propagate min_edge_cents
            assert orch._strategy._config.min_edge_cents == 10

    def test_backward_compat_single_exchange(self):
        """create_live_trader is NOT modified — existing behavior intact."""
        # Just verify the function signature still accepts the same args
        import inspect

        from sibyl.cli.factory import create_live_trader

        sig = inspect.signature(create_live_trader)
        params = list(sig.parameters.keys())
        assert "config" in params
        assert "strategy" in params
        assert "domain" in params
        assert "exchange" in params
        assert "paper" in params


# ============================================================
# 7D: Research Registry
# ============================================================


class TestResearchRegistry:
    """Tests for research registry status corrections."""

    @pytest.fixture
    def registry_data(self) -> dict:
        """Load the research registry."""
        registry_dir = Path(__file__).resolve().parents[3] / "research"
        from sibyl.research.registry import ResearchRegistry

        # Pin the JSON backend: this fixture asserts against the committed
        # research/ JSON files, so it must not read PG when the ambient
        # SIBYL_REGISTRY_BACKEND=pg leaks in from the dev/gmk environment.
        reg = ResearchRegistry(registry_dir=str(registry_dir), backend="json")
        return {
            eid: {
                "status": e.status,
                "category": e.category,
                "implemented_in_session": e.implemented_in_session,
                "code_targets": [
                    {"file": t.get("file", "")} if isinstance(t, dict) else {"file": str(t)}
                    for t in (e.code_targets or [])
                ],
                "domains": e.domains or [],
            }
            for eid, e in reg._entries.items()
        }

    def test_thompson_strategy_implemented(self, registry_data):
        """thompson-strategy should be implemented (C4)."""
        entry = registry_data["thompson-strategy"]
        assert entry["status"] == "implemented"
        assert entry["implemented_in_session"] == "C4"
        # Code target should point to actual file
        assert any("thompson_selector.py" in t["file"] for t in entry["code_targets"])

    def test_boruta_shap_implemented(self, registry_data):
        """boruta-shap should be implemented (C5)."""
        entry = registry_data["boruta-shap"]
        assert entry["status"] == "implemented"
        assert entry["implemented_in_session"] == "C5"
        assert any("boruta_shap.py" in t["file"] for t in entry["code_targets"])

    def test_meta_labeling_implemented(self, registry_data):
        """meta-labeling should be implemented (C3)."""
        entry = registry_data["meta-labeling"]
        assert entry["status"] == "implemented"
        assert entry["implemented_in_session"] == "C3"
        assert any("meta_labeler.py" in t["file"] for t in entry["code_targets"])

    def test_glicko2_implemented(self, registry_data):
        """glicko2-ratings should be implemented (B3)."""
        entry = registry_data["glicko2-ratings"]
        assert entry["status"] == "implemented"
        assert entry["implemented_in_session"] == "B3"
        assert any("glicko2.py" in t["file"] for t in entry["code_targets"])

    def test_cross_exchange_arb_entry_exists(self, registry_data):
        """cross-exchange-arb entry should exist."""
        assert "cross-exchange-arb" in registry_data
        entry = registry_data["cross-exchange-arb"]
        assert entry["status"] == "implemented"
        assert entry["implemented_in_session"] == "C7/C9"
        assert entry["category"] == "execution"
        assert "crypto" in entry["domains"]

    def test_registry_total_count(self, registry_data):
        """Registry should have 61+ items."""
        assert len(registry_data) >= 61
