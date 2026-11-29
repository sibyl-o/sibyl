"""Tests for trade executor — signal submission with retry logic."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.execution.trade_executor import (
    ALPACA_COSTS,
    KALSHI_COSTS,
    POLYMARKET_COSTS,
    CostModel,
    ExecutorConfig,
    KalshiCostModel,
    TradeExecutor,
)
from sibyl.markets.base import (
    MarketClient,
    MarketConnectionError,
    Order,
    OrderRejectedError,
    OrderStatus,
    RateLimitError,
    Side,
)
from sibyl.trading.signal import Signal

pytestmark = pytest.mark.anyio


# ============================================================
# Helpers
# ============================================================


def _signal(
    contract_id: str = "TEST-01",
    side: Side = Side.YES,
    price_cents: int = 55,
    quantity: int = 10,
    edge_cents: int = 5,
) -> Signal:
    return Signal(
        contract_id=contract_id,
        side=side,
        quantity=quantity,
        price_cents=price_cents,
        edge_cents=edge_cents,
        model_prob=0.60,
        confidence=0.8,
        strategy="test",
    )


def _filled_order(order: Order) -> Order:
    """Make a copy of the order that's filled."""
    order.status = OrderStatus.FILLED
    order.filled_quantity = order.quantity
    order.avg_fill_price_cents = order.price_cents
    return order


def _mock_client() -> MagicMock:
    """Create a mock MarketClient."""
    client = AsyncMock(spec=MarketClient)

    # Default: place_order returns a FILLED order
    async def _place_order(order):
        return _filled_order(order)

    client.place_order.side_effect = _place_order
    return client


# ============================================================
# Single signal submission
# ============================================================


class TestSingleSignal:
    """Submit a single signal."""

    async def test_submit_signal_success(self):
        """Single signal gets submitted and filled."""
        client = _mock_client()
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        signal = _signal()
        order = await executor.submit_signal(signal)

        assert order.status == OrderStatus.FILLED
        assert executor.stats["submitted"] == 1
        assert executor.stats["filled"] == 1

    async def test_submit_signal_rejected(self):
        """Signal rejected by exchange."""
        client = _mock_client()
        client.place_order.side_effect = OrderRejectedError("Bad order")
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        signal = _signal()
        order = await executor.submit_signal(signal)

        assert order.status == OrderStatus.REJECTED
        assert executor.stats["rejected"] == 1

    async def test_submit_signal_circuit_breaker_returns_none(self):
        """CB-open → submit_signal is a no-op (returns None), never raises.

        The only empty path from submit_signals for a single signal is the
        circuit-breaker pre-submission skip. submit_signal must return None
        (a legitimate no-op) rather than raise RuntimeError — a raise would
        abort the poll cycle and inflate the API-error counter toward a halt.
        """
        import time as _time

        client = _mock_client()
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        signal = _signal(contract_id="CB-OPEN-01")
        # Force the circuit open for this contract.
        executor._circuit_open_until[signal.contract_id] = _time.monotonic() + 300.0

        order = await executor.submit_signal(signal)

        assert order is None
        client.place_order.assert_not_called()

    async def test_submit_signal_resting(self):
        """Signal becomes a resting order."""
        client = _mock_client()

        async def _place_resting(order):
            order.status = OrderStatus.OPEN
            return order

        client.place_order.side_effect = _place_resting
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        signal = _signal()
        order = await executor.submit_signal(signal)

        assert order.status == OrderStatus.OPEN
        assert executor.stats["submitted"] == 1
        assert executor.stats["filled"] == 0


# ============================================================
# Retry logic
# ============================================================


class TestRetryLogic:
    """Retry on transient failures."""

    async def test_retry_on_rate_limit(self):
        """Rate limit error triggers retry."""
        client = _mock_client()
        call_count = 0

        async def _rate_limit_then_success(order):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RateLimitError()
            return _filled_order(order)

        client.place_order.side_effect = _rate_limit_then_success

        executor = TradeExecutor(client, ExecutorConfig(max_retries=2, initial_backoff_ms=10))
        signal = _signal()
        order = await executor.submit_signal(signal)

        assert order.status == OrderStatus.FILLED
        assert call_count == 2

    async def test_retry_on_connection_error(self):
        """Connection error triggers retry."""
        client = _mock_client()
        call_count = 0

        async def _connect_fail_then_success(order):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise MarketConnectionError("Network down")
            return _filled_order(order)

        client.place_order.side_effect = _connect_fail_then_success

        executor = TradeExecutor(client, ExecutorConfig(max_retries=2, initial_backoff_ms=10))
        signal = _signal()
        order = await executor.submit_signal(signal)

        assert order.status == OrderStatus.FILLED
        assert call_count == 2

    async def test_no_retry_on_rejection(self):
        """OrderRejectedError does not retry (client error)."""
        client = _mock_client()
        client.place_order.side_effect = OrderRejectedError("Invalid")

        executor = TradeExecutor(client, ExecutorConfig(max_retries=3, initial_backoff_ms=10))
        signal = _signal()
        order = await executor.submit_signal(signal)

        # Should only call once (no retry)
        assert client.place_order.call_count == 1
        assert order.status == OrderStatus.REJECTED

    async def test_exhausted_retries(self):
        """All retries exhausted → rejected."""
        client = _mock_client()
        client.place_order.side_effect = RateLimitError()

        executor = TradeExecutor(client, ExecutorConfig(max_retries=2, initial_backoff_ms=10))
        signal = _signal()
        order = await executor.submit_signal(signal)

        assert order.status == OrderStatus.REJECTED
        assert client.place_order.call_count == 3  # initial + 2 retries


# ============================================================
# Multiple signals
# ============================================================


class TestMultipleSignals:
    """Submit multiple signals at once."""

    async def test_submit_multiple_individual(self):
        """Multiple signals submitted individually."""
        client = _mock_client()
        executor = TradeExecutor(
            client,
            ExecutorConfig(use_batch_api=False, max_retries=0),
        )

        signals = [_signal(f"C-{i}") for i in range(3)]
        orders = await executor.submit_signals(signals)

        assert len(orders) == 3
        assert all(o.status == OrderStatus.FILLED for o in orders)

    async def test_submit_batch(self):
        """Multiple signals submitted via batch API."""
        client = _mock_client()

        async def _batch_place(orders):
            for o in orders:
                _filled_order(o)
            return orders

        client.batch_place_orders.side_effect = _batch_place

        executor = TradeExecutor(
            client,
            ExecutorConfig(use_batch_api=True, max_retries=0),
        )

        signals = [_signal(f"C-{i}") for i in range(3)]
        orders = await executor.submit_signals(signals)

        assert len(orders) == 3
        client.batch_place_orders.assert_called_once()

    async def test_empty_signals_returns_empty(self):
        """No signals → no orders."""
        client = _mock_client()
        executor = TradeExecutor(client)

        orders = await executor.submit_signals([])
        assert orders == []


# ============================================================
# Callbacks
# ============================================================


class TestCallbacks:
    """Fill and reject callbacks."""

    async def test_on_fill_callback(self):
        """on_fill callback invoked on successful fill."""
        client = _mock_client()
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        fills = []
        executor.on_fill = lambda order, signal: fills.append((order, signal))

        signal = _signal()
        await executor.submit_signal(signal)

        assert len(fills) == 1
        assert fills[0][0].status == OrderStatus.FILLED
        assert fills[0][1].contract_id == "TEST-01"

    async def test_on_reject_callback(self):
        """on_reject callback invoked on rejection."""
        client = _mock_client()
        client.place_order.side_effect = OrderRejectedError("Bad")
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        rejects = []
        executor.on_reject = lambda order, signal, reason: rejects.append((order, signal, reason))

        signal = _signal()
        await executor.submit_signal(signal)

        assert len(rejects) == 1
        assert "Bad" in rejects[0][2]


# ============================================================
# Order management
# ============================================================


class TestOrderManagement:
    """Cancel and refresh tracked orders."""

    async def test_cancel_tracked_order(self):
        """Cancel a tracked resting order."""
        client = _mock_client()

        async def _place_resting(order):
            order.status = OrderStatus.OPEN
            return order

        client.place_order.side_effect = _place_resting

        async def _cancel(oid):
            o = Order(order_id=oid, contract_id="C-1", side=Side.YES, price_cents=50, quantity=1)
            o.status = OrderStatus.CANCELLED
            return o

        client.cancel_order.side_effect = _cancel

        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        signal = _signal()
        order = await executor.submit_signal(signal)
        result = await executor.cancel_order(order.order_id)

        assert result is not None
        assert result.status == OrderStatus.CANCELLED

    async def test_cancel_untracked_order(self):
        """Cancelling an untracked order returns None."""
        client = _mock_client()
        executor = TradeExecutor(client)

        result = await executor.cancel_order("nonexistent")
        assert result is None

    async def test_terminal_orders_evicted(self):
        """Filled/rejected orders are evicted from _tracked to prevent memory leaks."""
        client = _mock_client()
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        signal = _signal()
        order = await executor.submit_signal(signal)

        # Filled order should be evicted from _tracked
        assert order.status == OrderStatus.FILLED
        assert executor.get_tracked_order(order.order_id) is None
        assert executor.stats["tracked_total"] == 0

    async def test_resting_orders_not_evicted(self):
        """Open/resting orders remain in _tracked."""
        client = _mock_client()

        async def _place_resting(order):
            order.status = OrderStatus.OPEN
            return order

        client.place_order.side_effect = _place_resting
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        signal = _signal()
        order = await executor.submit_signal(signal)

        assert order.status == OrderStatus.OPEN
        assert executor.get_tracked_order(order.order_id) is not None
        assert executor.stats["tracked_total"] == 1

    async def test_get_active_orders(self):
        """List only active (resting) orders."""
        client = _mock_client()

        async def _place_resting(order):
            order.status = OrderStatus.OPEN
            return order

        client.place_order.side_effect = _place_resting
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0, use_batch_api=False))

        signals = [_signal(f"C-{i}") for i in range(3)]
        await executor.submit_signals(signals)

        active = executor.get_active_orders()
        assert len(active) == 3


# ============================================================
# Stats
# ============================================================


class TestStats:
    """Executor statistics tracking."""

    async def test_stats_tracking(self):
        """Stats correctly count submitted, filled, rejected."""
        client = _mock_client()
        call_count = 0

        async def _alternate(order):
            nonlocal call_count
            call_count += 1
            if call_count % 2 == 0:
                raise OrderRejectedError("Nope")
            return _filled_order(order)

        client.place_order.side_effect = _alternate

        executor = TradeExecutor(client, ExecutorConfig(max_retries=0, use_batch_api=False))

        signals = [_signal(f"C-{i}") for i in range(4)]
        await executor.submit_signals(signals)

        stats = executor.stats
        assert stats["submitted"] == 4
        assert stats["filled"] == 2
        assert stats["rejected"] == 2


# ============================================================
# Cost model
# ============================================================


class TestCostModel:
    """CostModel — slippage + exchange fee calculations."""

    def test_per_side_cost_fixed_only(self):
        """Kalshi-style: 1¢ slippage + 1¢ fee, no percentage."""
        model = CostModel(slippage_cents=1, exchange_fee_cents=1, exchange_fee_pct=0.0)
        assert model.per_side_cost_cents(50) == 2  # 1 + 1

    def test_per_side_cost_with_pct(self):
        """Polymarket-style: 1¢ slippage + 2% fee, no fixed fee."""
        model = CostModel(slippage_cents=1, exchange_fee_cents=0, exchange_fee_pct=0.02)
        assert model.per_side_cost_cents(50) == 2  # 1 + round(50*0.02) = 1 + 1

    def test_round_trip_cost(self):
        """Round-trip = 2 × per-side cost."""
        model = CostModel(slippage_cents=1, exchange_fee_cents=1)
        assert model.round_trip_cost_cents(50) == 4  # 2 * (1+1)

    def test_adjusted_price_buy(self):
        """Buy (YES) adjusts price UP by slippage."""
        model = CostModel(slippage_cents=2)
        assert model.adjusted_price(55, Side.YES) == 57

    def test_adjusted_price_no_side_up(self):
        """NO (buy intent) adjusts price UP by slippage."""
        model = CostModel(slippage_cents=2)
        assert model.adjusted_price(55, Side.NO) == 57

    def test_adjusted_price_sell(self):
        """SELL adjusts price DOWN by slippage."""
        model = CostModel(slippage_cents=2)
        assert model.adjusted_price(55, Side.SELL) == 53

    def test_adjusted_price_clamped_high(self):
        """YES adjustment capped at 99¢."""
        model = CostModel(slippage_cents=5)
        assert model.adjusted_price(97, Side.YES) == 99

    def test_adjusted_price_clamped_low(self):
        """SELL adjustment floored at 1¢."""
        model = CostModel(slippage_cents=5)
        assert model.adjusted_price(3, Side.SELL) == 1

    def test_fee_cents(self):
        """Fee for a fill = (fixed + pct) × quantity."""
        model = CostModel(exchange_fee_cents=1, exchange_fee_pct=0.02)
        # Per contract: 1 + round(50*0.02) = 1 + 1 = 2
        assert model.fee_cents(50, quantity=10) == 20

    def test_net_edge_after_costs(self):
        """Net edge = gross - round-trip costs."""
        model = CostModel(slippage_cents=1, exchange_fee_cents=1)
        # Round-trip: 2 * (1+1) = 4¢
        assert model.net_edge_cents(gross_edge_cents=7, price_cents=50) == 3

    def test_net_edge_floored_at_zero(self):
        """Net edge cannot go negative."""
        model = CostModel(slippage_cents=3, exchange_fee_cents=2)
        # Round-trip: 2 * (3+2) = 10¢ > 5¢ edge → 0
        assert model.net_edge_cents(gross_edge_cents=5, price_cents=50) == 0

    def test_kalshi_preset(self):
        """KALSHI_COSTS preset: KalshiCostModel with variable fees."""
        assert isinstance(KALSHI_COSTS, KalshiCostModel)
        assert KALSHI_COSTS.slippage_cents == 1
        assert KALSHI_COSTS.taker_rate == 0.07

    def test_kalshi_variable_fee_at_50c(self):
        """Max fee at 50¢: 0.07 × 0.5 × 0.5 × 100 = 1.75¢/side."""
        fee = KALSHI_COSTS._variable_fee_cents(50)
        assert abs(fee - 1.75) < 0.01
        # Per-side: 1¢ slippage + 1.75¢ fee ≈ 3¢
        assert KALSHI_COSTS.per_side_cost_cents(50) == 3
        # Round-trip: 2 × 2.75 = 5.5 → 6¢
        assert KALSHI_COSTS.round_trip_cost_cents(50) == 6

    def test_kalshi_variable_fee_at_95c(self):
        """Low fee at 95¢ (deep ITM): 0.07 × 0.95 × 0.05 × 100 = 0.33¢.

        This test used to assert ``per_side_cost_cents(95) == 1`` — i.e. that the
        fee ROUNDED AWAY to nothing ("1 + 0.33 ≈ 1¢"). It was pinning the defect:
        the venue rounds UP, so a real 1¢ is charged, and at 95¢ that is the band
        ADR-027 measures at 10-20% of premium. The fee must survive into the cost.
        """
        fee = KALSHI_COSTS._variable_fee_cents(95)
        assert abs(fee - 0.3325) < 0.01
        # 1¢ slippage + the venue's ceil'd 1¢ fee — the fee is no longer absorbed.
        assert KALSHI_COSTS.per_side_cost_cents(95) == 2
        assert KALSHI_COSTS.per_side_cost_cents(95) - KALSHI_COSTS.slippage_cents == 1

    def test_kalshi_variable_fee_at_5c(self):
        """Low fee at 5¢ (deep OTM): symmetric to 95¢."""
        fee = KALSHI_COSTS._variable_fee_cents(5)
        assert abs(fee - 0.3325) < 0.01

    def test_kalshi_fee_monotonicity_toward_50(self):
        """Fee increases as price moves toward 50¢."""
        fees = [KALSHI_COSTS._variable_fee_cents(p) for p in range(5, 50)]
        for i in range(len(fees) - 1):
            assert fees[i] <= fees[i + 1]

    def test_kalshi_fee_cents_quantity(self):
        """fee_cents scales by quantity — ceiled ONCE on the order aggregate.

        Was ``round(1.75) = 2`` per contract × 10 = 20¢. Kalshi charges
        ``ceil(0.07·C·P·(1−P))`` on the aggregate:
        ``ceil(7·10·50·50 / 10_000) = ceil(17.5) = 18``.
        """
        assert KALSHI_COSTS.fee_cents(50, 10) == 18

    def test_kalshi_net_edge_variable(self):
        """Net edge uses variable round-trip cost.

        The 95¢ leg previously expected 8¢ net, on ``per_side = round(1 + 0.3325)
        = 1¢``. That arithmetic discarded the fee entirely at the tails, which is
        exactly where it bites hardest — so the edge gate was passing trades on a
        cost the venue does charge.
        """
        # At 50¢: slippage 1 + fee 2 = 3/side, RT = 6¢, so 10¢ gross → 4¢ net
        assert KALSHI_COSTS.net_edge_cents(10, 50) == 4
        # At 95¢: slippage 1 + fee 1 = 2/side, RT = 4¢, so 10¢ gross → 6¢ net
        assert KALSHI_COSTS.net_edge_cents(10, 95) == 6

    def test_polymarket_preset(self):
        """POLYMARKET_COSTS preset: 1¢ slippage, 0¢ fixed, 0.1% pct."""
        assert POLYMARKET_COSTS.slippage_cents == 1
        assert POLYMARKET_COSTS.exchange_fee_cents == 0
        assert POLYMARKET_COSTS.exchange_fee_pct == 0.001

    def test_kalshi_fee_never_zero_on_a_cheap_tail(self):
        """ADR-027: the cheap tails are the MOST heavily taxed band, not a free one.

        ``round(0.07·P·(1−P)·100)`` per contract returns EXACTLY 0¢ for
        ``price_cents <= 7`` and ``>= 93`` — 20-33% of premium modelled as free,
        which is precisely where the satellite mandate points. Kalshi rounds the
        fee UP, so the floor on any non-degenerate order is 1¢.
        """
        for price in (1, 3, 5, 7, 93, 95, 97, 99):
            assert KALSHI_COSTS.fee_cents(price, 1) >= 1, f"{price}¢ modelled as a free trade"

    def test_kalshi_fee_ceils_once_on_the_aggregate_not_per_contract(self):
        """Ceil ONCE on the order, not per contract (which over-charges ~2.2x)."""
        # 7¢ × 100 contracts: 7·100·7·93 / 10_000 = 45.57 → 46¢.
        # Ceiling each contract separately would charge 1¢ × 100 = 100¢.
        assert KALSHI_COSTS.fee_cents(7, 100) == 46
        # 50¢ × 10: 7·10·50·50 / 10_000 = 17.5 → 18¢ (not 2¢ × 10 = 20¢).
        assert KALSHI_COSTS.fee_cents(50, 10) == 18
        # Sub-additivity witness: the aggregate is strictly cheaper than N × the
        # single-contract fee everywhere the single-contract fee is a fraction.
        assert KALSHI_COSTS.fee_cents(7, 100) < 100 * KALSHI_COSTS.fee_cents(7, 1)

    def test_kalshi_fee_matches_the_canonical_ledger_helper(self):
        """One fee formula, one home — this model must not drift from the ledger's."""
        from sibyl.learning.alpha_event_ledger import kalshi_fee_cents

        for price in range(0, 101):
            for qty in (0, 1, 3, 10, 100, 2_000):
                assert KALSHI_COSTS.fee_cents(price, qty) == kalshi_fee_cents(price, qty), (
                    f"drift at price={price}, qty={qty}"
                )

    def test_kalshi_fee_degenerate_inputs_are_zero(self):
        """No variance term (0¢/100¢) or no contracts → no fee, never a crash."""
        assert KALSHI_COSTS.fee_cents(0, 10) == 0
        assert KALSHI_COSTS.fee_cents(100, 10) == 0
        assert KALSHI_COSTS.fee_cents(50, 0) == 0
        assert KALSHI_COSTS.fee_cents(50, -3) == 0

    def test_alpaca_preset(self):
        """ALPACA_COSTS preset: 1¢ slippage, 0¢ fee, 0% pct (zero-commission)."""
        assert ALPACA_COSTS.slippage_cents == 1
        assert ALPACA_COSTS.exchange_fee_cents == 0
        assert ALPACA_COSTS.exchange_fee_pct == 0.0


# ============================================================
# Cost model integration with executor
# ============================================================


class TestCostModelIntegration:
    """CostModel integrated into TradeExecutor."""

    async def test_slippage_adjusts_limit_price(self):
        """Slippage increases YES buy price by slippage_cents."""
        client = _mock_client()
        config = ExecutorConfig(
            max_retries=0,
            cost_model=CostModel(slippage_cents=2),
        )
        executor = TradeExecutor(client, config)

        signal = _signal(price_cents=55, side=Side.YES)
        order = await executor.submit_signal(signal)

        # Order limit price should be 55 + 2 = 57
        assert order.price_cents == 57

    async def test_slippage_adjusts_no_side_up(self):
        """Slippage increases NO buy price by slippage_cents (buying NO = buy intent)."""
        client = _mock_client()
        config = ExecutorConfig(
            max_retries=0,
            cost_model=CostModel(slippage_cents=2),
        )
        executor = TradeExecutor(client, config)

        signal = _signal(price_cents=55, side=Side.NO)
        order = await executor.submit_signal(signal)

        # NO is buy-intent: order limit price should be 55 + 2 = 57
        assert order.price_cents == 57

    async def test_slippage_adjusts_sell_side_down(self):
        """Slippage decreases SELL price by slippage_cents."""
        client = _mock_client()
        config = ExecutorConfig(
            max_retries=0,
            cost_model=CostModel(slippage_cents=2),
        )
        executor = TradeExecutor(client, config)

        signal = _signal(price_cents=55, side=Side.SELL)
        order = await executor.submit_signal(signal)

        # SELL is sell-intent: order limit price should be 55 - 2 = 53
        assert order.price_cents == 53

    async def test_fees_tracked_on_fill(self):
        """Exchange fees accumulated on fills."""
        client = _mock_client()
        config = ExecutorConfig(
            max_retries=0,
            cost_model=CostModel(exchange_fee_cents=1, exchange_fee_pct=0.0),
        )
        executor = TradeExecutor(client, config)

        signal = _signal(price_cents=50, quantity=10)
        await executor.submit_signal(signal)

        # 1¢ fee × 10 contracts = 10¢ total
        assert executor.stats["total_fees_cents"] == 10

    async def test_fees_accumulate_across_fills(self):
        """Fees accumulate across multiple fills."""
        client = _mock_client()
        config = ExecutorConfig(
            max_retries=0,
            use_batch_api=False,
            cost_model=CostModel(exchange_fee_cents=1),
        )
        executor = TradeExecutor(client, config)

        signals = [_signal(f"C-{i}", quantity=5, price_cents=50) for i in range(3)]
        await executor.submit_signals(signals)

        # 3 fills × 5 contracts × 1¢ = 15¢
        assert executor.stats["total_fees_cents"] == 15

    async def test_no_cost_model_no_fees_in_stats(self):
        """Without cost model, no fee tracking in stats."""
        client = _mock_client()
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        signal = _signal()
        await executor.submit_signal(signal)

        assert "total_fees_cents" not in executor.stats

    async def test_no_cost_model_preserves_original_price(self):
        """Without cost model, order price matches signal price."""
        client = _mock_client()
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        signal = _signal(price_cents=55)
        order = await executor.submit_signal(signal)

        assert order.price_cents == 55


# ============================================================
# Duplicate-exit guard (2026-07-16 MLB NYMPHI flip hardening)
# ============================================================


class TestDuplicateExitGuard:
    """One live exit order per contract.

    Exits skip the strategy entry cooldown by design, so while an exit
    order RESTS unfilled the strategy re-emits the same full-size exit
    every cycle. Before the guard, the duplicates stacked on the paper
    book and sweep-filled together — closing the position, then flipping
    it into a growing opposite-side entry (MLB NYMPHI: 6 stacked 87x
    exits flipped a NO book into 315x YES = 17% of bankroll).
    """

    @staticmethod
    def _exit_signal(contract_id: str = "TEST-01", tag: str = "exit") -> Signal:
        sig = _signal(contract_id=contract_id, side=Side.NO)
        sig.metadata[tag] = True
        return sig

    @staticmethod
    def _resting_client() -> MagicMock:
        client = _mock_client()
        placed: dict[str, object] = {}

        async def _place_resting(order):
            order.status = OrderStatus.OPEN
            placed[order.order_id] = order
            return order

        async def _get_order(order_id):
            return placed[order_id]

        client.place_order.side_effect = _place_resting
        # The guard refreshes candidates before suppressing — serve the
        # exchange's view of the order from the placed book.
        client.get_order.side_effect = _get_order
        client._placed = placed
        return client

    async def test_second_exit_skipped_while_first_rests(self):
        client = self._resting_client()
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        first = await executor.submit_signal(self._exit_signal())
        assert first is not None and first.status == OrderStatus.OPEN

        second = await executor.submit_signal(self._exit_signal())
        assert second is None  # skipped — an exit order is already live
        assert client.place_order.await_count == 1

    async def test_exit_allowed_again_after_first_fills(self):
        client = _mock_client()  # default: fills immediately (terminal → evicted)
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        first = await executor.submit_signal(self._exit_signal())
        assert first is not None and first.status == OrderStatus.FILLED

        second = await executor.submit_signal(self._exit_signal())
        assert second is not None
        assert client.place_order.await_count == 2

    async def test_entry_not_blocked_by_resting_exit(self):
        client = self._resting_client()
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        await executor.submit_signal(self._exit_signal())
        entry = await executor.submit_signal(_signal(side=Side.YES))
        assert entry is not None
        assert client.place_order.await_count == 2

    async def test_exits_on_different_contracts_independent(self):
        client = self._resting_client()
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        await executor.submit_signal(self._exit_signal("TEST-01"))
        other = await executor.submit_signal(self._exit_signal("TEST-02"))
        assert other is not None
        assert client.place_order.await_count == 2

    async def test_partial_exit_and_stop_loss_tags_also_guarded(self):
        client = self._resting_client()
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        await executor.submit_signal(self._exit_signal(tag="stop_loss"))
        dup = await executor.submit_signal(self._exit_signal(tag="partial_exit"))
        assert dup is None
        assert client.place_order.await_count == 1

    async def test_within_batch_duplicate_exits_collapsed(self):
        client = self._resting_client()
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        orders = await executor.submit_signals([self._exit_signal(), self._exit_signal()])
        assert len(orders) == 1
        assert client.place_order.await_count == 1

    async def test_swept_exit_no_longer_suppresses_after_refresh(self):
        """A resting exit that filled INSIDE the client must not suppress.

        Sweep fills bypass the executor, so the tracked snapshot still says
        OPEN while the exchange says FILLED. The guard refreshes before
        suppressing and evicts the terminal entry — otherwise the NEXT
        position's exit on this contract would be starved for up to the 24h
        tracked-order TTL (panel review 2026-07-16).
        """
        import copy

        client = self._resting_client()
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        first = await executor.submit_signal(self._exit_signal())
        assert first is not None and first.status == OrderStatus.OPEN

        # Exchange's view: swept and filled. Executor's tracked snapshot
        # must stay OPEN, so serve a distinct object from get_order.
        swept = copy.copy(first)
        swept.status = OrderStatus.FILLED
        client.get_order.side_effect = None
        client.get_order.return_value = swept

        second = await executor.submit_signal(self._exit_signal())
        assert second is not None  # suppression cleared by the refresh
        assert first.order_id not in executor._tracked  # terminal evicted


# ============================================================
# Exit cancel-and-replace (stale resting exits, follow-up to the
# 2026-07-16 duplicate-exit guard)
# ============================================================


class TestExitCancelReplace:
    """A resting exit at a stale price is replaced, not kept forever.

    The duplicate-exit guard alone kept the FIRST exit order resting at its
    original limit price while the market walked away — the exit could rest
    unfilled indefinitely (the NYMPHI 315x rested @54¢ while mid moved).
    When the incoming exit's price has moved >= exit_requote_min_move_cents
    (or the position grew past the resting order's remaining quantity), the
    executor cancels the stale exit and submits the fresh one. Cancel
    failure keeps the old order — never two live exits.
    """

    @staticmethod
    def _exit_signal(price_cents: int = 55, quantity: int = 10) -> Signal:
        sig = _signal(side=Side.NO, price_cents=price_cents, quantity=quantity)
        sig.metadata["exit"] = True
        return sig

    @staticmethod
    def _client() -> MagicMock:
        client = _mock_client()
        placed: dict[str, object] = {}

        async def _place(order):
            order.status = OrderStatus.OPEN
            placed[order.order_id] = order
            return order

        async def _get(order_id):
            return placed[order_id]

        async def _cancel(order_id):
            order = placed[order_id]
            order.status = OrderStatus.CANCELLED
            return order

        client.place_order.side_effect = _place
        client.get_order.side_effect = _get
        client.cancel_order.side_effect = _cancel
        client._placed = placed
        return client

    async def test_price_move_replaces_resting_exit(self):
        client = self._client()
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        first = await executor.submit_signal(self._exit_signal(price_cents=55))
        assert first is not None and first.status == OrderStatus.OPEN

        second = await executor.submit_signal(self._exit_signal(price_cents=52))
        assert second is not None  # replaced, not skipped
        client.cancel_order.assert_awaited_once_with(first.order_id)
        assert first.order_id not in executor._tracked
        assert second.order_id in executor._tracked

    async def test_small_move_still_skipped(self):
        client = self._client()
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        first = await executor.submit_signal(self._exit_signal(price_cents=55))
        second = await executor.submit_signal(self._exit_signal(price_cents=56))
        assert second is None  # 1¢ < default 2¢ threshold — duplicate skip
        client.cancel_order.assert_not_awaited()
        assert first.order_id in executor._tracked

    async def test_qty_growth_replaces_resting_exit(self):
        client = self._client()
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        first = await executor.submit_signal(self._exit_signal(quantity=10))
        second = await executor.submit_signal(self._exit_signal(quantity=15))
        assert second is not None  # position grew past the resting cover
        client.cancel_order.assert_awaited_once_with(first.order_id)
        assert first.order_id not in executor._tracked

    async def test_cancel_failure_keeps_resting_exit(self):
        client = self._client()

        async def _cancel_fails(order_id):
            raise MarketConnectionError("cancel refused")

        client.cancel_order.side_effect = _cancel_fails
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        first = await executor.submit_signal(self._exit_signal(price_cents=55))
        second = await executor.submit_signal(self._exit_signal(price_cents=50))
        assert second is None  # replace aborted — old exit kept, no double
        assert first.order_id in executor._tracked
        assert client.place_order.await_count == 1

    async def test_threshold_configurable(self):
        client = self._client()
        executor = TradeExecutor(
            client, ExecutorConfig(max_retries=0, exit_requote_min_move_cents=5)
        )

        await executor.submit_signal(self._exit_signal(price_cents=55))
        second = await executor.submit_signal(self._exit_signal(price_cents=52))
        assert second is None  # 3¢ < configured 5¢ — skip


class TestExitReplaceSafety:
    """Panel amendments: fills defer the replacement; churn is rate-limited."""

    _exit_signal = staticmethod(TestExitCancelReplace._exit_signal)
    _client = staticmethod(TestExitCancelReplace._client)

    async def test_fills_on_old_order_defer_replacement(self):
        """A (partially) filled old exit means signal.quantity was clamped
        against a possibly-stale position — cancel the stale order but DEFER
        the fresh submit to the next cycle's re-clamped signal (over-exit on
        a stale quantity is the #1371 flip class)."""
        client = self._client()
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        first = await executor.submit_signal(self._exit_signal(price_cents=55, quantity=100))
        # The resting exit partially fills inside the client (sweep).
        client._placed[first.order_id].filled_quantity = 30
        client._placed[first.order_id].status = OrderStatus.PARTIAL

        second = await executor.submit_signal(self._exit_signal(price_cents=50, quantity=100))
        assert second is None  # deferred — no replacement this cycle
        client.cancel_order.assert_awaited_once_with(first.order_id)
        assert first.order_id not in executor._tracked  # stale order evicted

        # Next cycle: way is clear, freshly-clamped exit goes straight through.
        third = await executor.submit_signal(self._exit_signal(price_cents=50, quantity=70))
        assert third is not None

    async def test_requote_cooldown_limits_churn(self):
        client = self._client()
        executor = TradeExecutor(
            client,
            ExecutorConfig(max_retries=0, exit_requote_min_interval_s=3600.0),
        )

        await executor.submit_signal(self._exit_signal(price_cents=55))
        replaced = await executor.submit_signal(self._exit_signal(price_cents=50))
        assert replaced is not None  # first requote allowed
        again = await executor.submit_signal(self._exit_signal(price_cents=45))
        assert again is None  # within cooldown — skip, keep the resting exit
        assert client.cancel_order.await_count == 1

    async def test_zero_threshold_clamped_to_one(self):
        client = self._client()
        executor = TradeExecutor(
            client, ExecutorConfig(max_retries=0, exit_requote_min_move_cents=0)
        )

        await executor.submit_signal(self._exit_signal(price_cents=55))
        dup = await executor.submit_signal(self._exit_signal(price_cents=55))
        assert dup is None  # same price never counts as "moved"
        client.cancel_order.assert_not_awaited()

    async def test_failed_cancel_rechecks_terminal_state(self):
        """If the cancel fails because the order actually FILLED, a re-refresh
        must evict it instead of suppressing the incoming exit forever."""
        client = self._client()
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        first = await executor.submit_signal(self._exit_signal(price_cents=55))

        async def _cancel_too_late(order_id):
            # Between refresh and cancel the order fully filled; the exchange
            # refuses the cancel and the client raises.
            client._placed[order_id].status = OrderStatus.FILLED
            client._placed[order_id].filled_quantity = client._placed[order_id].quantity
            raise MarketConnectionError("too late — already filled")

        client.cancel_order.side_effect = _cancel_too_late

        second = await executor.submit_signal(self._exit_signal(price_cents=50))
        # The re-refresh sees FILLED → evicts; whether the fresh exit submits
        # now or next cycle, the tracker must not hold the dead order.
        assert first.order_id not in executor._tracked
        assert second is None  # filled ⇒ fills-defer applies — no same-cycle submit


# ============================================================
# The 99¢ buy cap is a binary-contract bound, not a universal one
# ============================================================


class TestBuyCapIsBinaryOnly:
    """gmk journal 2026-11-28: "paper_place: … buy 1@99¢ on MESZ26 (mid=723900 …)".
    The cap read a ``max_price_cents`` attribute nothing set, so every futures buy was
    an unfillable 99¢ limit. It now applies only to a contract the client prices as a
    1-99¢ binary."""

    def test_a_binary_buy_is_still_capped_at_99(self):
        assert CostModel(slippage_cents=5).adjusted_price(97, Side.YES, binary=True) == 99

    def test_a_real_dollar_buy_is_not_capped(self):
        model = CostModel(slippage_cents=1)
        assert model.adjusted_price(723_900, Side.BUY, binary=False) == 723_901

    def test_a_real_dollar_sell_keeps_the_one_cent_floor(self):
        assert CostModel(slippage_cents=5).adjusted_price(3, Side.SELL, binary=False) == 1

    async def _submit(self, client, signal: Signal) -> Order:
        executor = TradeExecutor(client, config=ExecutorConfig(cost_model=CostModel()))
        (order,) = await executor.submit_signals([signal])
        return order

    async def test_a_futures_buy_on_the_paper_client_is_priced_at_the_mark_and_fills(self):
        from sibyl.markets.paper_client import PaperMarketClient

        client = PaperMarketClient(initial_balance_cents=10_000_000)
        # As the futures feed registers it: real-dollar, zero spread (bid=ask=mid).
        client.register_contract(
            "MESZ26", mid_price_cents=723_900, real_dollar=True, half_spread_cents=0
        )
        order = await self._submit(
            client, _signal("MESZ26", side=Side.BUY, price_cents=723_900, quantity=1)
        )
        assert order.price_cents == 723_901
        assert order.status == OrderStatus.FILLED

    async def test_a_binary_buy_on_the_paper_client_is_still_capped(self):
        from sibyl.markets.paper_client import PaperMarketClient

        client = PaperMarketClient(initial_balance_cents=100_000)
        client.register_contract("KXMLBGAME-26NOV28NYYBOS-NYY", mid_price_cents=97)
        order = await self._submit(
            client, _signal("KXMLBGAME-26NOV28NYYBOS-NYY", price_cents=99, quantity=1)
        )
        assert order.price_cents == 99

    async def test_a_client_with_no_price_model_is_treated_as_binary(self):
        client = _mock_client()  # spec=MarketClient: no is_real_dollar at all
        order = await self._submit(client, _signal(price_cents=99, quantity=1))
        assert order.price_cents == 99

    async def test_a_mock_client_cannot_lift_the_cap(self):
        """Only a literal True from ``is_real_dollar`` lifts it."""
        client = MagicMock()
        client.place_order = AsyncMock(side_effect=lambda o: _filled_order(o))
        order = await self._submit(client, _signal(price_cents=99, quantity=1))
        assert order.price_cents == 99
