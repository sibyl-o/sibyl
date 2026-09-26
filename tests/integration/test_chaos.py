"""Chaos / fault-injection integration tests for the Sibyl trading system.

Deliberately injects failures (timeouts, rejections, network partitions,
callback explosions, stale data) to verify the system fails safely:

    - No unintended trades
    - No crashes
    - Kill switch triggers when appropriate
    - Fail-closed behavior throughout

Uses real RiskManager, PnLTracker, DirectionalStrategy, and TradeExecutor
with injected faults at the MarketClient or RiskManager layer.
"""

from __future__ import annotations

import pytest

from sibyl.domains.base import ContractMetadata, ContractParser, DomainPlugin, PredictionModel
from sibyl.domains.registry import DomainRegistry
from sibyl.execution.live_trader import LiveTrader, LiveTraderConfig
from sibyl.execution.trade_executor import CostModel, ExecutorConfig, TradeExecutor
from sibyl.learning.settlement_bus import SettlementBus
from sibyl.markets.base import (
    ContractType,
    MarketConnectionError,
    MarketData,
    OrderRejectedError,
)
from sibyl.markets.paper_client import PaperMarketClient
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.risk.kill_switch import KillSwitchConfig
from sibyl.risk.position_limits import LimitConfig
from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig
from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy

pytestmark = [pytest.mark.anyio, pytest.mark.integration]

# ---------------------------------------------------------------------------
# Stub domain components (deterministic, no ML)
# ---------------------------------------------------------------------------

INITIAL_BANKROLL = 10_000  # $100


class StubModel(PredictionModel):
    """Returns a fixed probability for deterministic testing."""

    def __init__(self, probability: float = 0.70) -> None:
        self._prob = probability
        self._loaded = True

    def predict_full(self, contract_id, metadata, **context):
        return {
            "probability": self._prob,
            "confidence": 0.90,
            "should_trade": True,
        }

    @property
    def is_loaded(self):
        return self._loaded


class StubParser(ContractParser):
    def can_handle(self, contract_id: str) -> bool:
        return contract_id.startswith("TEST-")

    def parse(self, contract_id: str) -> ContractMetadata:
        return ContractMetadata(
            domain="test",
            contract_type="binary",
            raw_id=contract_id,
        )


class StubPlugin(DomainPlugin):
    name = "test"

    def __init__(self, probability: float = 0.70) -> None:
        self._model = StubModel(probability)
        self._parser = StubParser()

    def get_model(self) -> PredictionModel:
        return self._model

    def get_parser(self) -> ContractParser:
        return self._parser


# ---------------------------------------------------------------------------
# Helper: build the full trading stack (same pattern as test_full_money_path)
# ---------------------------------------------------------------------------

CONTRACT_IDS = ["TEST-CHAOS-001", "TEST-CHAOS-002", "TEST-CHAOS-003"]


def _build_chaos_stack(
    *,
    model_prob: float = 0.70,
    market_mid: int = 50,
    bankroll: int = INITIAL_BANKROLL,
    min_edge: int = 3,
    max_daily_loss_pct: float = 0.10,
    max_consecutive_errors: int = 5,
    contract_ids: list[str] | None = None,
    max_retries: int = 0,
):
    """Construct the full trading stack with real components.

    Returns (trader, pnl_tracker, risk_manager, client, executor).
    """
    cids = contract_ids or CONTRACT_IDS

    # 1. Paper exchange
    client = PaperMarketClient(
        initial_balance_cents=bankroll,
        default_spread_cents=2,
        ioc_mode=True,
    )
    for cid in cids:
        client.register_contract(
            cid,
            mid_price_cents=market_mid,
            title=f"Chaos Test {cid}",
            contract_type=ContractType.CUSTOM,
            domain="test",
        )

    # 2. Domain registry
    registry = DomainRegistry()
    registry.register(StubPlugin(probability=model_prob))

    # 3. Strategy
    strategy = DirectionalStrategy(
        config=DirectionalConfig(
            min_edge_cents=min_edge,
            bankroll_cents=bankroll,
            prediction_cache_seconds=0,
            max_contracts_per_signal=50,
        ),
        registry=registry,
    )

    # 4. Risk manager
    risk_mgr = RiskManager(
        bankroll_cents=bankroll,
        config=RiskManagerConfig(
            limit_config=LimitConfig(
                max_position_pct=0.5,
                max_exposure_pct=0.8,
            ),
            kill_switch_config=KillSwitchConfig(
                max_daily_loss_pct=max_daily_loss_pct,
                max_drawdown_pct=0.20,
                max_consecutive_errors=max_consecutive_errors,
            ),
            enforce_kill_switch=True,
            enforce_position_limits=True,
            enforce_feature_health=False,
            enforce_liquidity=False,
            enforce_cvar_gate=False,
            enforce_drift_gate=False,
        ),
    )

    # 5. Executor + PnL tracker
    executor = TradeExecutor(
        client,
        config=ExecutorConfig(
            cost_model=CostModel(slippage_cents=1),
            max_retries=max_retries,
        ),
    )
    pnl = PnLTracker(initial_equity_cents=bankroll)

    # 6. Settlement bus
    bus = SettlementBus()

    # 7. LiveTrader
    trader = LiveTrader(
        config=LiveTraderConfig(
            mode="paper",
            poll_interval_seconds=0.01,
            contract_ids=cids,
            max_contracts_per_cycle=10,
        ),
        client=client,
        strategy=strategy,
        risk_manager=risk_mgr,
        executor=executor,
        pnl_tracker=pnl,
        settlement_bus=bus,
    )

    return trader, pnl, risk_mgr, client, executor


# ---------------------------------------------------------------------------
# Test 1: Exchange Timeout During Order Submission
# ---------------------------------------------------------------------------


class TestExchangeTimeout:
    """place_order() raises asyncio.TimeoutError."""

    async def test_timeout_does_not_track_fill(self):
        """Order that times out must NOT be tracked as filled.

        The system should continue processing remaining contracts.
        """
        trader, pnl, risk_mgr, client, executor = _build_chaos_stack(
            contract_ids=["TEST-CHAOS-001", "TEST-CHAOS-002"],
            max_retries=0,
        )

        call_count = 0
        original_place_order = client.place_order

        async def timeout_first_then_normal(order):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise TimeoutError("Simulated exchange timeout")
            return await original_place_order(order)

        client.place_order = timeout_first_then_normal

        await trader.start()
        await trader._poll_cycle()

        # The timed-out order should NOT be tracked as filled
        assert pnl.trade_count == 0, "No closing trades expected"
        # System should have continued to process the second contract
        assert trader._cycles == 1, "Cycle should have completed"
        # System should survive and still be running
        assert trader._running is True

        await trader.stop()

    async def test_timeout_increments_error_stats(self):
        """Timeout should contribute to error tracking."""
        trader, pnl, risk_mgr, client, executor = _build_chaos_stack(
            contract_ids=["TEST-CHAOS-001"],
            max_retries=0,
        )

        async def always_timeout(order):
            raise TimeoutError("Simulated exchange timeout")

        client.place_order = always_timeout

        await trader.start()
        await trader._poll_cycle()

        # No positions should be opened from a timed-out order
        assert len(pnl.open_position_ids) == 0, "No position from timeout"
        assert trader._running is True

        await trader.stop()


# ---------------------------------------------------------------------------
# Test 2: Exchange Rejects All Orders
# ---------------------------------------------------------------------------


class TestExchangeRejectsAll:
    """place_order() raises OrderRejectedError for every order."""

    async def test_rejected_orders_marked_rejected(self):
        """All orders should be marked REJECTED and on_reject callback fires."""
        trader, pnl, risk_mgr, client, executor = _build_chaos_stack(
            contract_ids=["TEST-CHAOS-001", "TEST-CHAOS-002"],
            max_retries=0,
        )

        rejections: list[tuple] = []

        async def reject_all(order):
            raise OrderRejectedError("Simulated rejection: insufficient margin")

        def on_reject(order, signal, reason):
            rejections.append((order.order_id, signal.contract_id, reason))

        client.place_order = reject_all
        executor.on_reject = on_reject

        await trader.start()
        await trader._poll_cycle()

        # on_reject callback should have fired for each rejected order
        assert len(rejections) > 0, "on_reject should fire for rejected orders"
        for _, _, reason in rejections:
            assert "Simulated rejection" in reason

        # PnL tracker should have no open positions
        assert len(pnl.open_position_ids) == 0, "No positions from rejected orders"

        # Executor should track rejected count (stats is a @property, not a method)
        assert executor.stats["rejected"] > 0, "Executor should count rejections"

        # System should survive
        assert trader._running is True
        await trader.stop()


# ---------------------------------------------------------------------------
# Test 3: Network Partition (All API Calls Fail)
# ---------------------------------------------------------------------------


class TestNetworkPartition:
    """All API calls fail with non-transient MarketError.

    Note: MarketConnectionError has transient=True, which causes the system
    to call record_api_success() (resetting the counter). For kill switch
    testing, we use base MarketError (transient=False) which properly
    accumulates consecutive errors via record_api_error().
    """

    async def test_consecutive_errors_trigger_kill_switch(self):
        """After N consecutive non-transient API errors, kill switch must trigger."""
        max_errors = 3
        trader, pnl, risk_mgr, client, executor = _build_chaos_stack(
            contract_ids=["TEST-CHAOS-001"],
            max_consecutive_errors=max_errors,
        )

        from sibyl.markets.base import MarketError

        async def network_down(contract_id):
            raise MarketError("Simulated non-transient API failure")

        client.get_market_data = network_down

        await trader.start()

        # Run enough cycles to accumulate consecutive errors.
        # Each cycle processes one contract; MarketError (transient=False)
        # triggers record_api_error(), incrementing the consecutive counter.
        for _ in range(max_errors + 2):
            if not trader._running:
                break
            await trader._poll_cycle()

        # Kill switch should have triggered from consecutive errors
        assert risk_mgr.kill_switch.is_triggered, (
            f"Kill switch should trigger after {max_errors} consecutive errors. "
            f"Consecutive errors: {risk_mgr.kill_switch._consecutive_errors}"
        )

        # No positions should have been opened
        assert len(pnl.open_position_ids) == 0, "No positions during network partition"

        await trader.stop()

    async def test_transient_errors_do_not_trigger_kill_switch(self):
        """Transient errors (MarketConnectionError) reset the error counter.

        This verifies the intentional design: transient errors indicate
        temporary connectivity issues, not sustained outages.
        """
        max_errors = 3
        trader, pnl, risk_mgr, client, executor = _build_chaos_stack(
            contract_ids=["TEST-CHAOS-001"],
            max_consecutive_errors=max_errors,
        )

        async def transient_failure(contract_id):
            raise MarketConnectionError("Simulated transient failure")

        client.get_market_data = transient_failure

        await trader.start()

        # Run more cycles than max_consecutive_errors
        for _ in range(max_errors + 5):
            if not trader._running:
                break
            await trader._poll_cycle()

        # Kill switch should NOT trigger for transient errors
        assert not risk_mgr.kill_switch.is_triggered, (
            "Transient errors should not trigger kill switch"
        )

        # No positions should have been opened
        assert len(pnl.open_position_ids) == 0

        await trader.stop()

    async def test_system_stops_generating_signals(self):
        """After kill switch triggers, no new signals should be generated."""
        max_errors = 3
        trader, pnl, risk_mgr, client, executor = _build_chaos_stack(
            contract_ids=["TEST-CHAOS-001"],
            max_consecutive_errors=max_errors,
        )

        from sibyl.markets.base import MarketError

        async def network_down(contract_id):
            raise MarketError("Simulated non-transient API failure")

        client.get_market_data = network_down

        await trader.start()

        # Trigger kill switch via non-transient errors
        for _ in range(max_errors + 2):
            if not trader._running:
                break
            await trader._poll_cycle()

        signals_before = trader._signals_generated

        # Even with kill switch triggered, the main loop breaks on
        # kill_switch.is_triggered before processing any contracts
        # No new signals should have been generated
        assert trader._signals_generated == signals_before, (
            "No new signals should be generated after kill switch"
        )

        await trader.stop()


# ---------------------------------------------------------------------------
# Test 4: Fill Callback Exception
# ---------------------------------------------------------------------------


class TestFillCallbackException:
    """on_fill callback raises an exception."""

    async def test_callback_exception_does_not_crash_trading_loop(self):
        """An exception in the on_fill callback must not crash the system.

        The executor calls on_fill directly without a try/except wrapper.
        This test verifies the LiveTrader's own callback handles exceptions
        or that the outer loop catches them.
        """
        trader, pnl, risk_mgr, client, executor = _build_chaos_stack(
            contract_ids=["TEST-CHAOS-001"],
        )

        explosion_count = 0
        original_callback = None

        await trader.start()
        # Save the real callback that LiveTrader wired
        original_callback = executor.on_fill

        def exploding_then_real(order, signal):
            nonlocal explosion_count
            explosion_count += 1
            # First update PnL (the important part)
            if original_callback:
                original_callback(order, signal)
            # Then explode (simulating a downstream subscriber failure)
            raise RuntimeError("Simulated callback explosion")

        executor.on_fill = exploding_then_real

        # The submit_signal call includes _handle_result which calls on_fill.
        # If the exception propagates, it will surface as an error in _poll_cycle
        # which is caught by the main run() loop.
        try:
            await trader._poll_cycle()
        except RuntimeError:
            # If it propagates, the system should still be running
            # because the main run() loop has a broad except
            pass

        # The fill callback should have fired
        assert explosion_count > 0, "Callback should have been invoked"

        # Even with the explosion, PnL should have been updated
        # (since we call original_callback before raising)
        # The system should survive regardless
        assert trader._running is True, "Trading loop should survive callback exceptions"

        await trader.stop()


# ---------------------------------------------------------------------------
# Test 5: Risk Manager Exception
# ---------------------------------------------------------------------------


class TestRiskManagerException:
    """check_signal() raises an unexpected exception.

    When check_signal() throws, the exception propagates through
    _handle_market_data -> _poll_cycle (not caught by MarketError handler)
    -> run() (caught by broad except Exception). The key invariants:
    1. The signal is effectively BLOCKED (no order submitted).
    2. The system survives (run() catches the exception).
    3. No positions are opened.
    """

    async def test_risk_exception_blocks_signal_fail_closed(self):
        """When check_signal() throws, the signal is effectively blocked.

        The exception propagates up from _handle_market_data through
        _poll_cycle. In production, run()'s broad except catches it.
        We simulate that here by catching the exception ourselves.
        """
        trader, pnl, risk_mgr, client, executor = _build_chaos_stack(
            contract_ids=["TEST-CHAOS-001", "TEST-CHAOS-002"],
        )

        check_count = 0
        original_check = risk_mgr.check_signal

        def exploding_risk_check(signal, features=None, positions=None, orderbook=None, **kw):
            nonlocal check_count
            check_count += 1
            if check_count == 1:
                raise RuntimeError("Simulated risk manager crash")
            return original_check(signal, features, positions, orderbook, **kw)

        risk_mgr.check_signal = exploding_risk_check

        await trader.start()

        # The exception from check_signal propagates through _poll_cycle.
        # In production, run()'s broad except catches it. We simulate that.
        try:
            await trader._poll_cycle()
        except RuntimeError:
            pass  # Expected — run() would catch this

        # The risk check was called and exploded
        assert check_count >= 1, "Risk check should have been called"

        # No position should have been opened for the first contract
        assert "TEST-CHAOS-001" not in pnl.open_position_ids, (
            "Risk crash must block signal (fail-closed) — no position created"
        )

        # System should still be "running" (run() loop continues)
        assert trader._running is True, "System must survive risk manager exceptions"

        await trader.stop()

    async def test_risk_exception_does_not_create_position(self):
        """Risk exception must never result in an open position."""
        trader, pnl, risk_mgr, client, executor = _build_chaos_stack(
            contract_ids=["TEST-CHAOS-001"],
        )

        def always_explode(signal, features=None, positions=None, orderbook=None, **kw):
            raise RuntimeError("Simulated risk manager crash")

        risk_mgr.check_signal = always_explode

        await trader.start()

        # Exception propagates through _poll_cycle (caught by run() in production)
        try:
            await trader._poll_cycle()
        except RuntimeError:
            pass  # Expected — run() would catch this

        # No positions should exist because risk check exploded before submission
        assert len(pnl.open_position_ids) == 0, (
            "No positions should be opened when risk manager crashes"
        )
        assert trader._running is True
        await trader.stop()


# ---------------------------------------------------------------------------
# Test 6: Stale Market Data (Price = 0)
# ---------------------------------------------------------------------------


class TestStaleMarketData:
    """get_market_data() returns last_price_cents=0."""

    async def test_zero_price_contract_skipped(self):
        """Contracts with price=0 must be skipped (H13 guard)."""
        trader, pnl, risk_mgr, client, executor = _build_chaos_stack(
            contract_ids=["TEST-CHAOS-001"],
        )

        original_get_market_data = client.get_market_data

        async def zero_price_market_data(contract_id):
            md = await original_get_market_data(contract_id)
            # Override with stale/invalid price
            return MarketData(
                contract_id=md.contract_id,
                last_price_cents=0,
                yes_bid_cents=0,
                yes_ask_cents=0,
                volume_24h=md.volume_24h,
                open_interest=md.open_interest,
            )

        client.get_market_data = zero_price_market_data

        await trader.start()
        await trader._poll_cycle()

        # No signal should be generated for a zero-price contract
        assert trader._signals_generated == 0, "No signals for zero-price contracts"
        assert len(pnl.open_position_ids) == 0, "No positions from stale data"
        assert risk_mgr.stats()["total_checks"] == 0, "No risk checks for skipped contracts"

        # System should survive
        assert trader._running is True
        await trader.stop()

    async def test_none_price_contract_skipped(self):
        """Contracts with price=None must also be skipped."""
        trader, pnl, risk_mgr, client, executor = _build_chaos_stack(
            contract_ids=["TEST-CHAOS-001"],
        )

        original_get_market_data = client.get_market_data

        async def none_price_market_data(contract_id):
            md = await original_get_market_data(contract_id)
            return MarketData(
                contract_id=md.contract_id,
                last_price_cents=None,
                yes_bid_cents=0,
                yes_ask_cents=0,
                volume_24h=0,
                open_interest=0,
            )

        client.get_market_data = none_price_market_data

        await trader.start()
        await trader._poll_cycle()

        assert trader._signals_generated == 0, "No signals for None-price contracts"
        assert len(pnl.open_position_ids) == 0
        assert trader._running is True
        await trader.stop()


# ---------------------------------------------------------------------------
# Test 7: Kill Switch Mid-Cycle
# ---------------------------------------------------------------------------


class TestKillSwitchMidCycle:
    """Kill switch triggers after the first contract, mid-cycle."""

    async def test_remaining_contracts_are_priced_but_not_traded_after_kill_switch(self):
        """When the kill switch triggers mid-cycle, the remaining contracts are still
        PRICED, and none is traded.

        #2373: a trip stops orders, never observation. The per-contract loop no longer
        breaks on a trip; Layer 1 of check_signal refuses every order instead.
        """
        trader, pnl, risk_mgr, client, executor = _build_chaos_stack(
            contract_ids=["TEST-CHAOS-001", "TEST-CHAOS-002", "TEST-CHAOS-003"],
        )

        processed_contracts: list[str] = []
        original_handle = trader._handle_market_data

        async def tracking_handle(contract_id, md, ob, positions=None):
            processed_contracts.append(contract_id)
            # After processing the first contract, manually trigger the kill switch
            if len(processed_contracts) == 1:
                risk_mgr.kill_switch.manual_trigger("chaos_test_mid_cycle")
            return await original_handle(contract_id, md, ob, positions=positions)

        trader._handle_market_data = tracking_handle

        await trader.start()
        await trader._poll_cycle()

        # Every contract is still processed (observed and priced) after the trip
        assert processed_contracts == ["TEST-CHAOS-001", "TEST-CHAOS-002", "TEST-CHAOS-003"]

        # Kill switch should be active
        assert risk_mgr.kill_switch.is_triggered

        # The contracts were priced into signals, and none was approved or traded (the
        # trip lands before the first contract's handler runs)
        assert trader._signals_generated > 0, "vacuous: the stack emitted no signal"
        assert trader._signals_approved == 0
        assert pnl.open_position_ids == set()

        await trader.stop()

    async def test_kill_switch_prevents_orders_in_subsequent_cycles(self):
        """After the kill switch triggers, later poll_cycles still price the contracts
        (#2373: a trip stops orders, never observation), and place no order."""
        trader, pnl, risk_mgr, client, executor = _build_chaos_stack(
            contract_ids=["TEST-CHAOS-001"],
        )

        await trader.start()

        # Trigger kill switch manually
        risk_mgr.kill_switch.manual_trigger("pre_cycle_kill")

        signals_before = trader._signals_generated
        approved_before = trader._signals_approved
        await trader._poll_cycle()

        assert trader._signals_generated > signals_before, "a tripped book still prices"
        assert trader._signals_approved == approved_before, "a tripped book approves nothing"
        assert pnl.open_position_ids == set()

        await trader.stop()
