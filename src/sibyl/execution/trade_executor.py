"""
Trade executor — bridge between strategy signals and market orders.

Manages order submission with retry logic, rate-limit awareness, batch
grouping, and order lifecycle tracking. Strategies submit signals; the
executor converts them to orders and manages their lifecycle.

Features:
    - Retry on transient failures (rate limit, connection errors)
    - Batch grouping: signals arriving within a window are batched
    - Order state tracking: pending → submitted → open/filled/rejected
    - Callbacks for fill/reject events (for risk manager, P&L tracker)
    - Cancel-and-replace for amending orders

Pipeline: Signal → RiskCheck → TradeExecutor → MarketClient → Exchange

Usage:
    from sibyl.execution.trade_executor import TradeExecutor

    executor = TradeExecutor(market_client)
    results = await executor.submit_signals(approved_signals)
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sibyl.markets.base import (
    ConnectionError as MarketConnectionError,
)
from sibyl.markets.base import (
    MarketClient,
    MarketError,
    Order,
    OrderRejectedError,
    OrderStatus,
    RateLimitError,
    Side,
)
from sibyl.trading.signal import Signal

logger = logging.getLogger(__name__)

MAX_BATCH_SIZE = 20  # Kalshi batch limit


# ---------------------------------------------------------------------------
# Cost model — slippage + exchange fees
# ---------------------------------------------------------------------------


@dataclass
class CostModel:
    """Slippage and exchange fee model for realistic P&L.

    Prediction market costs:
        - Slippage: expected price impact per side (buy fills higher, sell fills lower)
        - Exchange fees: per-side fixed fee (Kalshi ~1¢) + percentage fee (Polymarket ~2%)

    Round-trip cost = 2 × (slippage + fixed_fee + pct_fee_per_side).
    """

    slippage_cents: int = 1  # Expected price impact per side
    exchange_fee_cents: int = 1  # Per-side fixed fee (Kalshi ~1¢/side)
    exchange_fee_pct: float = 0.0  # Per-side percentage fee (Polymarket: 0.02)

    def per_side_cost_cents(self, price_cents: int) -> int:
        """Total cost per side in cents (slippage + fees)."""
        pct_fee = round(price_cents * self.exchange_fee_pct)
        return self.slippage_cents + self.exchange_fee_cents + pct_fee

    def round_trip_cost_cents(self, price_cents: int) -> int:
        """Round-trip cost in cents (entry + exit)."""
        return 2 * self.per_side_cost_cents(price_cents)

    def adjusted_price(self, price_cents: int, side: Side) -> int:
        """Limit price adjusted for expected slippage.

        Buy (YES): price + slippage (willing to pay more to get filled)
        Sell (NO): price - slippage (willing to accept less)
        """
        if side == Side.YES:
            return min(99, price_cents + self.slippage_cents)
        else:
            return max(1, price_cents - self.slippage_cents)

    def fee_cents(self, fill_price_cents: int, quantity: int) -> int:
        """Total fee for a fill (fixed + percentage, per contract)."""
        pct_fee = round(fill_price_cents * self.exchange_fee_pct)
        per_contract = self.exchange_fee_cents + pct_fee
        return per_contract * quantity

    def net_edge_cents(self, gross_edge_cents: int, price_cents: int) -> int:
        """Edge after deducting round-trip costs."""
        return max(0, gross_edge_cents - self.round_trip_cost_cents(price_cents))


# Pre-configured cost models for known exchanges
KALSHI_COSTS = CostModel(slippage_cents=1, exchange_fee_cents=1, exchange_fee_pct=0.0)
POLYMARKET_COSTS = CostModel(slippage_cents=1, exchange_fee_cents=0, exchange_fee_pct=0.02)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class ExecutorConfig:
    """Configuration for the trade executor."""

    max_retries: int = 3
    initial_backoff_ms: int = 200
    batch_window_ms: int = 200  # Group signals within this window
    max_concurrent_orders: int = 5  # Max parallel order submissions
    use_batch_api: bool = True  # Use batch placement when available
    cost_model: CostModel | None = None  # Slippage + fee model


# ---------------------------------------------------------------------------
# Order tracking
# ---------------------------------------------------------------------------


@dataclass
class TrackedOrder:
    """An order being managed by the executor."""

    signal: Signal
    order: Order
    submitted_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    attempts: int = 0
    last_error: str = ""


# ---------------------------------------------------------------------------
# Trade executor
# ---------------------------------------------------------------------------


class TradeExecutor:
    """Manages order submission from signals to exchange orders.

    The executor is the final step before orders hit the exchange. It
    handles retry logic, batching, and order lifecycle tracking.
    """

    def __init__(
        self,
        client: MarketClient,
        config: ExecutorConfig | None = None,
    ):
        self._client = client
        self._config = config or ExecutorConfig()
        self._cost_model = self._config.cost_model

        # Active order tracking
        self._tracked: dict[str, TrackedOrder] = {}  # order_id → TrackedOrder
        self._submitted_count = 0
        self._filled_count = 0
        self._rejected_count = 0
        self._total_fees_cents = 0

        # Callbacks
        self.on_fill: Callable[[Order, Signal], None] | None = None
        self.on_reject: Callable[[Order, Signal, str], None] | None = None

        # Concurrency control
        self._semaphore = asyncio.Semaphore(self._config.max_concurrent_orders)

    # -------------------------------------------------------------------
    # Signal submission
    # -------------------------------------------------------------------

    async def submit_signals(self, signals: list[Signal]) -> list[Order]:
        """Convert signals to orders and submit them.

        If a cost model is configured, limit prices are adjusted for expected
        slippage before submission (buy orders go higher, sell orders lower).

        Returns list of submitted orders (may include rejected ones).
        """
        if not signals:
            return []

        # Convert signals to orders (with slippage adjustment)
        orders = []
        for sig in signals:
            order = sig.to_order()
            if self._cost_model is not None:
                order.price_cents = self._cost_model.adjusted_price(
                    order.price_cents, order.side,
                )
            orders.append(order)

        # Track each order
        for sig, order in zip(signals, orders):
            self._tracked[order.order_id] = TrackedOrder(signal=sig, order=order)

        # Submit
        if self._config.use_batch_api and len(orders) > 1:
            results = await self._submit_batch(orders, signals)
        else:
            results = await self._submit_individual(orders, signals)

        return results

    async def submit_signal(self, signal: Signal) -> Order:
        """Submit a single signal. Convenience wrapper."""
        results = await self.submit_signals([signal])
        return results[0]

    # -------------------------------------------------------------------
    # Order management
    # -------------------------------------------------------------------

    async def cancel_order(self, order_id: str) -> Order | None:
        """Cancel a tracked order."""
        tracked = self._tracked.get(order_id)
        if not tracked:
            logger.warning("Order %s not tracked by executor", order_id)
            return None

        try:
            result = await self._client.cancel_order(order_id)
            tracked.order = result
            logger.info("Cancelled order %s", order_id[:8])
            return result
        except MarketError as e:
            logger.warning("Failed to cancel order %s: %s", order_id[:8], e)
            return None

    async def cancel_all(self, contract_id: str | None = None) -> int:
        """Cancel all active orders, optionally filtered by contract."""
        return await self._client.cancel_all_orders(contract_id)

    async def refresh_order(self, order_id: str) -> Order | None:
        """Refresh order status from exchange."""
        tracked = self._tracked.get(order_id)
        if not tracked:
            return None

        try:
            result = await self._client.get_order(order_id)
            tracked.order = result
            return result
        except MarketError as e:
            logger.warning("Failed to refresh order %s: %s", order_id[:8], e)
            return None

    # -------------------------------------------------------------------
    # Internal submission
    # -------------------------------------------------------------------

    async def _submit_batch(self, orders: list[Order], signals: list[Signal]) -> list[Order]:
        """Submit orders using the batch API."""
        results: list[Order] = []

        for i in range(0, len(orders), MAX_BATCH_SIZE):
            chunk_orders = orders[i : i + MAX_BATCH_SIZE]
            chunk_signals = signals[i : i + MAX_BATCH_SIZE]

            for attempt in range(self._config.max_retries + 1):
                try:
                    batch_results = await self._client.batch_place_orders(chunk_orders)
                    for result, sig in zip(batch_results, chunk_signals):
                        self._handle_result(result, sig)
                    results.extend(batch_results)
                    break
                except RateLimitError:
                    if attempt < self._config.max_retries:
                        backoff = self._backoff_ms(attempt, base_ms=500)
                        logger.warning(
                            "Rate limited on batch (attempt %d), backing off %dms",
                            attempt + 1, backoff,
                        )
                        await asyncio.sleep(backoff / 1000)
                    else:
                        # Mark all as rejected
                        for order, sig in zip(chunk_orders, chunk_signals):
                            order.status = OrderStatus.REJECTED
                            self._handle_result(order, sig)
                        results.extend(chunk_orders)
                except MarketConnectionError:
                    if attempt < self._config.max_retries:
                        backoff = self._backoff_ms(attempt)
                        logger.warning(
                            "Connection error on batch (attempt %d), retrying in %dms",
                            attempt + 1, backoff,
                        )
                        await asyncio.sleep(backoff / 1000)
                    else:
                        for order, sig in zip(chunk_orders, chunk_signals):
                            order.status = OrderStatus.REJECTED
                            self._handle_result(order, sig)
                        results.extend(chunk_orders)

        return results

    async def _submit_individual(self, orders: list[Order], signals: list[Signal]) -> list[Order]:
        """Submit orders individually with concurrency control."""
        async def _submit_one(order: Order, signal: Signal) -> Order:
            async with self._semaphore:
                return await self._submit_with_retry(order, signal)

        tasks = [_submit_one(o, s) for o, s in zip(orders, signals)]
        return list(await asyncio.gather(*tasks))

    async def _submit_with_retry(self, order: Order, signal: Signal) -> Order:
        """Submit a single order with retry on transient failures."""
        tracked = self._tracked.get(order.order_id)

        for attempt in range(self._config.max_retries + 1):
            if tracked:
                tracked.attempts = attempt + 1

            try:
                result = await self._client.place_order(order)
                self._handle_result(result, signal)
                return result

            except RateLimitError:
                if attempt < self._config.max_retries:
                    backoff = self._backoff_ms(attempt, base_ms=500)
                    logger.warning(
                        "Rate limited (attempt %d), backing off %dms",
                        attempt + 1, backoff,
                    )
                    await asyncio.sleep(backoff / 1000)
                else:
                    order.status = OrderStatus.REJECTED
                    if tracked:
                        tracked.last_error = "Rate limit exhausted"
                    self._handle_result(order, signal)

            except MarketConnectionError as e:
                if attempt < self._config.max_retries:
                    backoff = self._backoff_ms(attempt)
                    await asyncio.sleep(backoff / 1000)
                else:
                    order.status = OrderStatus.REJECTED
                    if tracked:
                        tracked.last_error = str(e)
                    self._handle_result(order, signal)

            except OrderRejectedError as e:
                # Don't retry client errors
                order.status = OrderStatus.REJECTED
                if tracked:
                    tracked.last_error = str(e)
                self._handle_result(order, signal)
                return order

            except MarketError as e:
                if attempt < self._config.max_retries:
                    backoff = self._backoff_ms(attempt)
                    await asyncio.sleep(backoff / 1000)
                else:
                    order.status = OrderStatus.REJECTED
                    if tracked:
                        tracked.last_error = str(e)
                    self._handle_result(order, signal)

        return order

    def _handle_result(self, order: Order, signal: Signal) -> None:
        """Process order result — update stats, track fees, invoke callbacks."""
        self._submitted_count += 1

        if order.status == OrderStatus.FILLED:
            self._filled_count += 1
            # Track exchange fees
            if self._cost_model is not None:
                fill_price = order.avg_fill_price_cents or order.price_cents
                fee = self._cost_model.fee_cents(fill_price, order.filled_quantity)
                self._total_fees_cents += fee
            if self.on_fill:
                self.on_fill(order, signal)
            logger.info(
                "Filled: %s %dx %s @%d¢ (edge=%d¢)",
                signal.side.value,
                order.filled_quantity,
                signal.contract_id[:20],
                order.avg_fill_price_cents,
                signal.edge_cents,
            )

        elif order.status == OrderStatus.REJECTED:
            self._rejected_count += 1
            tracked = self._tracked.get(order.order_id)
            reason = tracked.last_error if tracked else "unknown"
            if self.on_reject:
                self.on_reject(order, signal, reason)
            logger.warning(
                "Rejected: %s %dx %s @%d¢ — %s",
                signal.side.value,
                signal.quantity,
                signal.contract_id[:20],
                signal.price_cents,
                reason,
            )

        elif order.status in (OrderStatus.OPEN, OrderStatus.PARTIAL):
            logger.info(
                "Resting: %s %dx %s @%d¢",
                signal.side.value,
                signal.quantity,
                signal.contract_id[:20],
                signal.price_cents,
            )

    def _backoff_ms(self, attempt: int, base_ms: int | None = None) -> int:
        """Exponential backoff with jitter."""
        import random
        base = base_ms or self._config.initial_backoff_ms
        delay = base * (2 ** attempt)
        jitter = random.randint(0, delay // 2)
        return int(delay + jitter)

    # -------------------------------------------------------------------
    # Diagnostics
    # -------------------------------------------------------------------

    @property
    def stats(self) -> dict:
        """Executor statistics."""
        active = sum(
            1 for t in self._tracked.values()
            if t.order.is_active
        )
        result = {
            "submitted": self._submitted_count,
            "filled": self._filled_count,
            "rejected": self._rejected_count,
            "active_orders": active,
            "tracked_total": len(self._tracked),
        }
        if self._cost_model is not None:
            result["total_fees_cents"] = self._total_fees_cents
        return result

    def get_tracked_order(self, order_id: str) -> TrackedOrder | None:
        return self._tracked.get(order_id)

    def get_active_orders(self) -> list[TrackedOrder]:
        return [t for t in self._tracked.values() if t.order.is_active]
