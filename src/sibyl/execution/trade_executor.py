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
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sibyl.log_config import log_timing
from sibyl.markets.base import (
    MarketClient,
    MarketConnectionError,
    MarketError,
    Order,
    OrderBook,
    OrderRejectedError,
    OrderStateUnknownError,
    OrderStatus,
    RateLimitError,
    Side,
)
from sibyl.trading.signal import Signal, is_exit_signal

logger = logging.getLogger(__name__)

MAX_BATCH_SIZE = 20  # Kalshi batch limit

#: The top of a 1-99¢ binary (Kalshi-style) contract, where price = probability.
BINARY_MAX_PRICE_CENTS = 99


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
        pct_fee = math.ceil(price_cents * self.exchange_fee_pct)
        return self.slippage_cents + self.exchange_fee_cents + pct_fee

    def round_trip_cost_cents(self, price_cents: int) -> int:
        """Round-trip cost in cents (entry + exit)."""
        return 2 * self.per_side_cost_cents(price_cents)

    def adjusted_price(self, price_cents: int, side: Side, *, binary: bool = True) -> int:
        """Limit price adjusted for expected slippage by intent.

        When BUYING (YES, NO, or BUY): add slippage — willing to pay more to fill.
        When SELLING (SELL): subtract slippage — willing to accept less to fill.

        Prediction markets:
          - YES = buying a YES contract → add slippage (pay more)
          - NO  = buying a NO contract  → add slippage (pay more)
        Equities/spot:
          - BUY  = purchasing asset → add slippage (pay more)
          - SELL = selling asset    → subtract slippage (receive less)

        ``binary`` caps a buy at 99¢, the top of a 1-99¢ binary contract. A
        real-dollar instrument (``binary=False``) has no such cap: the old cap,
        read from a ``max_price_cents`` attribute nothing ever set, turned every
        futures buy into an unfillable 99¢ limit ("buy 1@99¢ on MESZ26
        (mid=723900)", gmk journal 2026-11-28).
        """
        if side == Side.SELL:
            return max(1, price_cents - self.slippage_cents)
        # YES, NO, and BUY are all buy-intent: add slippage.
        bumped = price_cents + self.slippage_cents
        return min(BINARY_MAX_PRICE_CENTS, bumped) if binary else bumped

    def fee_cents(self, fill_price_cents: int, quantity: int) -> int:
        """Total fee for a fill (fixed + percentage, per contract)."""
        pct_fee = math.ceil(fill_price_cents * self.exchange_fee_pct)
        per_contract = self.exchange_fee_cents + pct_fee
        return per_contract * quantity

    def net_edge_cents(self, gross_edge_cents: int, price_cents: int) -> int:
        """Edge after deducting round-trip costs."""
        return max(0, gross_edge_cents - self.round_trip_cost_cents(price_cents))


@dataclass
class DynamicCostModel(CostModel):
    """Order-book-aware cost model.

    Estimates slippage from the order book rather than using a fixed value.
    Slippage = half_spread + market_impact(depth, quantity).

    Falls back to parent CostModel when no order book is available.
    """

    impact_coefficient: float = 0.5  # Linear impact: coeff * quantity / depth
    min_depth_for_estimate: int = 5  # Need at least this many contracts on near side

    def estimate_slippage(self, orderbook: OrderBook, side: Side, quantity: int) -> int:
        """Estimate slippage in cents from order book state.

        Components:
        1. Half-spread: (ask - bid) / 2 — crossing the spread costs this
        2. Market impact: linear function of quantity relative to near-side depth

        Returns estimated slippage in cents (>= 1).
        """
        spread = orderbook.spread_cents
        if spread is None:
            return self.slippage_cents  # Fallback to fixed

        half_spread = max(1, spread // 2)

        # Compute near-side depth (sum of quantities at top N levels).
        # For prediction markets: YES buys hit asks, NO buys hit bids.
        # For equities: BUY (mapped to YES) hits asks, SELL (mapped to
        # NO) hits bids — same mapping, so this is correct for both.
        if side == Side.YES:
            levels = orderbook.yes_asks[:5]  # Top 5 ask levels
        else:
            levels = orderbook.yes_bids[:5]  # Top 5 bid levels

        near_depth = sum(lvl.quantity for lvl in levels)

        if near_depth < self.min_depth_for_estimate:
            # Thin book — use fixed slippage (conservative)
            return self.slippage_cents

        # Linear market impact: how much our order eats into depth
        impact = self.impact_coefficient * quantity / near_depth
        impact_cents = max(0, round(impact))

        return max(1, half_spread + impact_cents)

    def per_side_cost_with_book(
        self,
        price_cents: int,
        orderbook: OrderBook,
        side: Side,
        quantity: int,
    ) -> int:
        """Per-side cost using order book estimate instead of fixed slippage."""
        estimated_slip = self.estimate_slippage(orderbook, side, quantity)
        pct_fee = math.ceil(price_cents * self.exchange_fee_pct)
        return estimated_slip + self.exchange_fee_cents + pct_fee

    def net_edge_with_book(
        self,
        gross_edge_cents: int,
        price_cents: int,
        orderbook: OrderBook,
        side: Side,
        quantity: int,
    ) -> int:
        """Edge after deducting dynamic round-trip costs."""
        entry_cost = self.per_side_cost_with_book(price_cents, orderbook, side, quantity)
        # Exit cost: assume similar book conditions (conservative)
        exit_cost = self.per_side_cost_with_book(price_cents, orderbook, side, quantity)
        return max(0, gross_edge_cents - entry_cost - exit_cost)


# ---------------------------------------------------------------------------
# Kalshi variable fee model: taker fee = 0.07 × P × (1-P) per side
# ---------------------------------------------------------------------------


@dataclass
class KalshiCostModel(CostModel):
    """Kalshi variable fee: taker = 0.07 × P × (1-P) per side.

    At 50¢ contracts the fee is 1.75¢/side (max). At 95¢ it's 0.33¢/side.
    This replaces the old flat 1¢/side approximation.
    """

    taker_rate: float = 0.07

    def _variable_fee_cents(self, price_cents: int) -> float:
        """Raw variable fee in cents (not rounded) for one side."""
        p = price_cents / 100.0
        return self.taker_rate * p * (1.0 - p) * 100.0

    def per_side_cost_cents(self, price_cents: int) -> int:
        """Total cost per side: slippage + the venue's one-contract taker fee.

        Uses the SAME canonical fee as :meth:`fee_cents`. Two fee conventions on
        one class would be worse than either alone: this method feeds
        ``round_trip_cost_cents`` -> ``directional.py``'s live EDGE GATE, while
        ``fee_cents`` books the FILL. A divergence lets a trade clear the gate on
        one cost and settle against another, on the only live-capital venue.

        The previous form, ``round(slippage + variable_fee)``, absorbed the fee
        entirely at the tails: at 5c the variable fee is 0.3325c, so
        ``round(1 + 0.3325) == 1`` — the fee contributed EXACTLY ZERO to the edge
        threshold at precisely the prices ADR-027 measures it at 10-20% of
        premium. Adding integers instead of rounding a float sum removes that
        absorption by construction.

        Per-CONTRACT, not per-order: an edge threshold is a per-contract quantity
        and the order size does not exist when the gate runs. That is also the
        conservative direction — a per-contract ceiling over-, never under-,
        counts against the aggregate the fill actually pays.
        """
        from sibyl.learning.alpha_event_ledger import kalshi_fee_cents

        return self.slippage_cents + kalshi_fee_cents(price_cents, 1)

    def round_trip_cost_cents(self, price_cents: int) -> int:
        """Round-trip cost: sum of per-side costs (entry + exit).

        Uses per_side_cost_cents to avoid double-rounding inconsistency
        where round(2 * raw) != 2 * round(raw).
        """
        return 2 * self.per_side_cost_cents(price_cents)

    def fee_cents(self, fill_price_cents: int, quantity: int) -> int:
        """Total fee for a fill — ``ceil(0.07·C·P·(1−P))`` on the ORDER aggregate.

        Delegates to :func:`sibyl.learning.alpha_event_ledger.kalshi_fee_cents`,
        the single home for Kalshi's fee (exact integer arithmetic, no float
        artifact). Two things the previous ``round()``-per-contract form got
        wrong, both on the live paper-fill path:

        * **Round → ceil.** ``round(0.07·P·(1−P)·100)`` is EXACTLY 0 for
          ``price_cents <= 7`` or ``>= 93``, so the cheap tails — where ADR-027
          measures the fee at 10-20% of premium, the most heavily taxed band on
          the venue — were modelled as free trades. Kalshi rounds UP.
        * **Ceil once, on the aggregate.** Ceiling per contract and multiplying
          over-charges by up to ~2.2x in the tails (100 contracts at 7¢ is 46¢,
          not 100¢), so the fix for the first must not introduce the second.

        The import is function-local: ``alpha_event_ledger`` pulls in no sibyl
        module at import time, but keeping it here keeps ``trade_executor``'s
        module-level import graph unchanged.
        """
        from sibyl.learning.alpha_event_ledger import kalshi_fee_cents

        return kalshi_fee_cents(fill_price_cents, quantity)


# Pre-configured cost models for known exchanges
KALSHI_COSTS = KalshiCostModel(slippage_cents=1, exchange_fee_cents=0, exchange_fee_pct=0.0)
POLYMARKET_COSTS = CostModel(slippage_cents=1, exchange_fee_cents=0, exchange_fee_pct=0.001)
ALPACA_COSTS = CostModel(slippage_cents=1, exchange_fee_cents=0, exchange_fee_pct=0.0)
KRAKEN_COSTS = CostModel(slippage_cents=2, exchange_fee_cents=0, exchange_fee_pct=0.0026)
IBKR_EQUITY_COSTS = CostModel(slippage_cents=1, exchange_fee_cents=1, exchange_fee_pct=0.0)
IBKR_FUTURES_COSTS = CostModel(slippage_cents=2, exchange_fee_cents=4, exchange_fee_pct=0.0)
FORECASTEX_COSTS = CostModel(slippage_cents=1, exchange_fee_cents=1, exchange_fee_pct=0.0)

# Alpaca options: $0.65/contract commission (equities/ETFs are commission-free
# → ALPACA_COSTS with exchange_fee_cents=0). Options are a distinct product.
ALPACA_OPTIONS_COSTS = CostModel(slippage_cents=1, exchange_fee_cents=65, exchange_fee_pct=0.0)


def cost_model_for_exchange(exchange: str, *, product: str | None = None) -> CostModel:
    """Resolve the per-fill cost model for a venue (and product where it matters).

    Used by the paper client (forward fee accrual) and the fee-audit re-fold.
    Defaults to Kalshi's variable model — the dominant paper venue — for any
    unrecognised exchange so an unknown book over-, never under-, counts fees.
    """
    ex = (exchange or "").lower()
    prod = (product or "").lower()
    if ex == "alpaca":
        return ALPACA_OPTIONS_COSTS if prod == "options" else ALPACA_COSTS
    if ex == "ibkr":
        return IBKR_FUTURES_COSTS if prod == "futures" else IBKR_EQUITY_COSTS
    return {
        "kalshi": KALSHI_COSTS,
        "polymarket": POLYMARKET_COSTS,
        "kraken": KRAKEN_COSTS,
        "public": ALPACA_COSTS,  # commission-free equities
        "forecastex": FORECASTEX_COSTS,
    }.get(ex, KALSHI_COSTS)


# Dynamic (order-book-aware) cost models for known exchanges
KALSHI_DYNAMIC_COSTS = DynamicCostModel(
    slippage_cents=1,
    exchange_fee_cents=0,
    exchange_fee_pct=0.0,
    impact_coefficient=0.5,
    min_depth_for_estimate=5,
)
POLYMARKET_DYNAMIC_COSTS = DynamicCostModel(
    slippage_cents=1,
    exchange_fee_cents=0,
    exchange_fee_pct=0.001,
    impact_coefficient=0.3,
    min_depth_for_estimate=10,
)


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
    order_timeout_seconds: float = 10.0  # Per-request place_order timeout
    cancel_timeout_seconds: float = 5.0  # Per-request cancel_order timeout
    max_pending_signals: int = 20  # Backpressure: skip signals above this

    # Circuit breaker: auto-halt per-contract after N consecutive rejects
    circuit_breaker_max_rejects: int = 5
    circuit_breaker_cooldown_s: float = 300.0  # 5 minutes

    # Exit cancel-and-replace: a resting exit is REPLACED (cancel + fresh
    # submit) when the incoming exit's limit price has moved at least this
    # many cents from the resting order's price — otherwise the duplicate
    # is skipped and the resting exit keeps working the book. Prevents an
    # exit from resting at a stale price forever while the market walks
    # away (the NYMPHI 315x rested @54¢ as mid moved). Values < 1 are
    # clamped to 1 at use — 0 would replace on every cycle.
    exit_requote_min_move_cents: int = 2
    # Minimum seconds between cancel-and-replace operations per contract —
    # an oscillating price otherwise cancels/resubmits every ~35s cycle,
    # resetting queue position and burning API calls.
    exit_requote_min_interval_s: float = 120.0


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
    requote_count: int = 0
    max_age_seconds: float = 0.0  # 0 = not a managed maker order
    max_requotes: int = 0
    requote_aggression_cents: int = 1


# ---------------------------------------------------------------------------
# Trade executor
# ---------------------------------------------------------------------------


def _allows(gate: Callable[[Signal], bool], signal: Signal) -> bool:
    """A requote gate's answer; a gate that raises allows nothing (no new order)."""
    try:
        return bool(gate(signal))
    except Exception:  # noqa: BLE001 — a requote that cannot be judged is not placed
        logger.warning("requote gate failed for %s; not requoted", signal.contract_id)
        return False


class TradeExecutor:
    """Manages order submission from signals to exchange orders.

    The executor is the final step before orders hit the exchange. It
    handles retry logic, batching, and order lifecycle tracking.
    """

    def __init__(
        self,
        client: MarketClient,
        config: ExecutorConfig | None = None,
        queue_position_model: object | None = None,
    ):
        self._client = client
        self._config = config or ExecutorConfig()
        self._cost_model = self._config.cost_model
        self._queue_model = queue_position_model  # QueuePositionModel or None

        # Active order tracking
        self._tracked: dict[str, TrackedOrder] = {}  # order_id → TrackedOrder
        self._submitted_count = 0
        self._filled_count = 0
        self._rejected_count = 0
        self._total_fees_cents = 0

        # Circuit breaker: per-contract consecutive reject counter
        self._circuit_reject_counts: dict[str, int] = {}
        self._circuit_open_until: dict[str, float] = {}  # contract → monotonic deadline
        # Exit requote anti-churn: contract → monotonic time of the last
        # cancel-and-replace, so an oscillating price can't burn a cancel+
        # submit pair (and the resting order's queue position) every cycle.
        self._last_exit_requote_at: dict[str, float] = {}

        # Callbacks
        self.on_fill: Callable[[Order, Signal], None] | None = None
        self.on_reject: Callable[[Order, Signal, str], None] | None = None

        # Concurrency control
        self._semaphore = asyncio.Semaphore(self._config.max_concurrent_orders)

    def _is_binary(self, contract_id: str) -> bool:
        """Whether ``contract_id`` prices as a 1-99¢ binary contract.

        Read from the client's own price model for the contract: the paper client's
        ``real_dollar`` registration, the fact the boot restore seed also keys on
        (``factory._restore_checkpoint``). A client that carries no price model is
        treated as a binary venue, which is what every order was clamped as before.
        Only a literal ``True`` counts, so a mock client cannot lift the cap.
        """
        is_real_dollar = getattr(self._client, "is_real_dollar", None)
        return not (callable(is_real_dollar) and is_real_dollar(contract_id) is True)

    # -------------------------------------------------------------------
    # Backpressure
    # -------------------------------------------------------------------

    @property
    def pending_count(self) -> int:
        """Number of tracked orders that are still active (open/pending)."""
        return sum(1 for t in self._tracked.values() if t.order.is_active)

    @property
    def queue_full(self) -> bool:
        """True when pending orders >= max_pending_signals threshold."""
        return self.pending_count >= self._config.max_pending_signals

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

        # Circuit breaker: skip contracts with open circuits
        import time as _time

        now = _time.monotonic()
        filtered: list[Signal] = []
        for sig in signals:
            cid = sig.contract_id
            deadline = self._circuit_open_until.get(cid, 0)
            if now < deadline:
                logger.info(
                    "Circuit breaker OPEN for %s — skipping (%.0fs remaining)",
                    cid[:20],
                    deadline - now,
                )
                continue
            elif deadline > 0:
                # Cooldown expired — close the circuit
                self._circuit_open_until.pop(cid, None)
                self._circuit_reject_counts.pop(cid, None)
            filtered.append(sig)

        if not filtered:
            return []
        signals = filtered

        # Duplicate-exit guard: exits skip the strategy entry cooldown by
        # design ("exits should be immediate"), so while an exit order RESTS
        # unfilled the strategy re-emits the same full-size exit every cycle.
        # Each duplicate that later sweep-fills first closes the position,
        # then FLIPS it into a growing opposite-side entry (2026-07-16 MLB
        # NYMPHI: 6 stacked 87x exits flipped a 118x NO book into 315x YES =
        # 17% of bankroll). One live exit order per contract is the correct
        # maximum — an exit targets the full remaining position. Sweep fills
        # bypass the executor, so a filled resting exit can linger OPEN in
        # _tracked (≤24h TTL); that only suppresses re-exits of a position
        # the fill already closed.
        deduped: list[Signal] = []
        batch_exit_contracts: set[str] = set()
        for sig in signals:
            if is_exit_signal(sig):
                cid = sig.contract_id
                if cid in batch_exit_contracts or not await self._clear_way_for_exit(sig):
                    logger.info(
                        "duplicate_exit_skip: %s — an exit order is already live",
                        cid[:24],
                    )
                    continue
                batch_exit_contracts.add(cid)
            deduped.append(sig)

        if not deduped:
            return []
        signals = deduped

        # Convert signals to orders (with slippage adjustment)
        orders = []
        for sig in signals:
            order = sig.to_order()
            if self._cost_model is not None:
                order.price_cents = self._cost_model.adjusted_price(
                    order.price_cents,
                    order.side,
                    binary=self._is_binary(order.contract_id),
                )
            orders.append(order)

        # Track each order
        for sig, order in zip(signals, orders):
            tracked = TrackedOrder(signal=sig, order=order)
            # Populate maker management fields from signal metadata
            if sig.metadata.get("execution_style") == "maker":
                tracked.max_age_seconds = sig.metadata.get(
                    "maker_max_wait_seconds",
                    0.0,
                )
                tracked.max_requotes = sig.metadata.get(
                    "maker_max_requotes",
                    0,
                )
                tracked.requote_aggression_cents = sig.metadata.get(
                    "maker_requote_aggression_cents",
                    1,
                )
            self._tracked[order.order_id] = tracked

        # Submit
        if self._config.use_batch_api and len(orders) > 1:
            results = await self._submit_batch(orders, signals)
        else:
            results = await self._submit_individual(orders, signals)

        return results

    async def submit_signal(self, signal: Signal) -> Order | None:
        """Submit a single signal. Convenience wrapper.

        Returns the resulting Order, or ``None`` when the signal was skipped
        before submission (a legitimate no-op) by the circuit breaker or the
        duplicate-exit guard.

        CONTRACT: the only empty-list paths from ``submit_signals`` for a
        single signal are the pre-submission skips above; a real submit failure
        returns a REJECTED Order (non-empty — ``_submit_individual`` returns
        exactly one Order per accepted signal). Returning ``None`` here is a
        legitimate no-op, not an error — raising would abort the poll cycle
        (dropping every remaining signal that cycle) and, lacking a ``.transient``
        attr, inflate the API-error counter toward a kill-switch trip.
        """
        results = await self.submit_signals([signal])
        if not results:
            # Skipped pre-submission (circuit breaker or duplicate-exit guard —
            # the specific cause was logged where it was decided).
            logger.info(
                "submit_signal no-op for %s — skipped pre-submission, order not sent",
                signal.contract_id[:24],
            )
            return None
        return results[0]

    async def _clear_way_for_exit(self, signal: Signal) -> bool:
        """Resolve a live exit-order conflict for an incoming exit signal.

        Returns True when the way is clear to submit ``signal``.

        PENDING/OPEN/PARTIAL orders all count as live: each represents an
        exit that can still (fully) fill. Statuses in ``_tracked`` can go
        STALE when a resting order fills inside the client without an
        executor round-trip (paper sweep fills — the incident's own
        mechanics), so each candidate is refreshed from the exchange first
        and entries that come back terminal are evicted on the spot. Without
        the refresh, a lingering swept exit could suppress the NEXT
        position's exit on the same contract for up to the 24h tracked-order
        TTL (panel review 2026-07-16).

        A live exit that is still CURRENT (price within
        ``exit_requote_min_move_cents`` of the incoming exit and covering at
        least its quantity) suppresses the duplicate. A STALE one — price
        walked away, or the position grew past the resting order's remaining
        cover — is cancel-and-REPLACED: cancel first, verify the cancel, and
        only then let the fresh exit through. If the cancel fails, keep the
        resting order and skip: one live exit per contract is an invariant
        (two could over-fill and flip the position). A failed refresh falls
        back to the stale status — conservative: suppressing one cycle beats
        re-stacking exits.
        """
        live = (OrderStatus.PENDING, OrderStatus.OPEN, OrderStatus.PARTIAL)
        for order_id, tracked in list(self._tracked.items()):
            if tracked.signal.contract_id != signal.contract_id or not is_exit_signal(
                tracked.signal
            ):
                continue
            if tracked.order.status not in live:
                continue
            refreshed = await self.refresh_order(order_id)
            order = refreshed or tracked.order
            if order.status in self._TERMINAL_STATUSES:
                self._tracked.pop(order_id, None)
                continue
            if order.status not in live:
                continue
            min_move = max(1, self._config.exit_requote_min_move_cents)
            price_moved = abs(order.price_cents - signal.price_cents) >= min_move
            qty_grown = signal.quantity > order.remaining_quantity
            if not (price_moved or qty_grown):
                return False  # resting exit is still current — duplicate skip

            # Anti-churn: at most one cancel-and-replace per contract per
            # exit_requote_min_interval_s — an oscillating price otherwise
            # resets the resting order's queue position every cycle.
            import time as _time

            now = _time.monotonic()
            # None sentinel, NOT 0.0: monotonic() is seconds-since-BOOT, so a 0.0
            # default made "never requoted" indistinguishable from "requoted at
            # boot" — for the first interval_s of machine uptime the FIRST requote
            # per contract was wrongly suppressed (surfaced as a deterministic CI
            # failure on freshly-rebooted runners, 2026-07-21).
            last = self._last_exit_requote_at.get(signal.contract_id)
            if last is not None and now - last < self._config.exit_requote_min_interval_s:
                logger.debug(
                    "exit_requote_cooldown: %s — replaced %.0fs ago, keeping resting exit",
                    signal.contract_id[:24],
                    now - last,
                )
                return False

            cancelled = await self.cancel_order(order_id)
            if cancelled is not None and cancelled.status == OrderStatus.CANCELLED:
                self._last_exit_requote_at[signal.contract_id] = now
                self._tracked.pop(order_id, None)
                if (cancelled.filled_quantity or 0) > 0:
                    # The old exit made progress before the cancel landed —
                    # ``signal.quantity`` was risk-clamped against a position
                    # snapshot that may predate those fills, so submitting it
                    # now can over-exit and FLIP the position (the #1371
                    # incident class). Defer one cycle: the next signal is
                    # re-clamped against fresh positions and the way is clear.
                    logger.info(
                        "exit_requote_deferred: %s — old exit had fills "
                        "(%d filled), waiting for a re-clamped signal",
                        signal.contract_id[:24],
                        cancelled.filled_quantity,
                    )
                    return False
                logger.info(
                    "exit_requote: cancelled stale exit %s @%d¢ (new @%d¢ qty %d)",
                    signal.contract_id[:24],
                    order.price_cents,
                    signal.price_cents,
                    signal.quantity,
                )
                continue  # way may now be clear — keep scanning for others

            # Cancel failed — often because the order went terminal (e.g.
            # filled) in the race window. Re-check once: a terminal order is
            # evicted so it can't suppress exits forever; a genuinely live
            # one is kept (one live exit per contract is the invariant).
            recheck = await self.refresh_order(order_id)
            final = recheck or order
            if final.status in self._TERMINAL_STATUSES:
                self._tracked.pop(order_id, None)
                if (final.filled_quantity or 0) > 0:
                    logger.info(
                        "exit_requote_deferred: %s — exit filled during the "
                        "cancel race, waiting for a re-clamped signal",
                        signal.contract_id[:24],
                    )
                    return False
                continue
            logger.warning(
                "exit_requote_cancel_failed: %s — keeping resting exit, "
                "skipping replacement this cycle",
                signal.contract_id[:24],
            )
            return False
        return True

    # -------------------------------------------------------------------
    # Order management
    # -------------------------------------------------------------------

    async def cancel_order(self, order_id: str) -> Order | None:
        """Cancel a tracked order (with timeout)."""
        tracked = self._tracked.get(order_id)
        if not tracked:
            logger.warning("Order %s not tracked by executor", order_id)
            return None

        try:
            async with asyncio.timeout(self._config.cancel_timeout_seconds):
                result = await self._client.cancel_order(order_id)
            tracked.order = result
            logger.info("Cancelled order %s", order_id[:8])
            return result
        except TimeoutError:
            logger.warning(
                "Cancel timed out for order %s after %.1fs",
                order_id[:8],
                self._config.cancel_timeout_seconds,
            )
            return None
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
    # Stale maker order management
    # -------------------------------------------------------------------

    def _build_requote_signal(self, tracked: TrackedOrder) -> Signal | None:
        """Build an improved-price signal from a stale maker order.

        Moves the price toward the aggressive side by requote_aggression_cents.
        For BUY/YES: increment price (willing to pay more).
        For SELL/NO: decrement price (willing to accept less).

        Returns None if improved price would be out of bounds: [1, 99] for a
        binary contract, >= 1 for a real-dollar one.
        """
        increment = tracked.requote_aggression_cents * (tracked.requote_count + 1)
        # For sells, "more aggressive" means lowering the price
        side_val = tracked.signal.side
        is_sell = side_val in ("no", "NO", "SELL", "sell") or (
            hasattr(side_val, "value") and side_val.value in ("no", "NO")
        )
        if is_sell:
            new_price = tracked.signal.price_cents - increment
        else:
            new_price = tracked.signal.price_cents + increment

        if new_price < 1 or (
            new_price > BINARY_MAX_PRICE_CENTS and self._is_binary(tracked.signal.contract_id)
        ):
            return None

        # Build a new signal with improved price, stripping maker metadata
        # so the requote is submitted as a normal order.
        new_metadata = {k: v for k, v in tracked.signal.metadata.items() if k != "execution_style"}

        return Signal(
            contract_id=tracked.signal.contract_id,
            side=tracked.signal.side,
            quantity=tracked.signal.quantity,
            price_cents=new_price,
            edge_cents=tracked.signal.edge_cents,
            model_prob=tracked.signal.model_prob,
            confidence=tracked.signal.confidence,
            strategy=tracked.signal.strategy,
            market_id=tracked.signal.market_id,
            domain=tracked.signal.domain,
            meta_prob=tracked.signal.meta_prob,
            kelly_fraction=tracked.signal.kelly_fraction,
            metadata=new_metadata,
        )

    async def sweep_stale_orders(
        self,
        orderbooks: dict[str, OrderBook] | None = None,
        *,
        entry_allowed: Callable[[Signal], bool] | None = None,
        must_cancel: Callable[[Signal], bool] | None = None,
    ) -> list[Order]:
        """Cancel and requote stale maker orders.

        RSI S3, the weather book's θ serving state (both ``None``: no such gate):

        - ``must_cancel``: every ACTIVE tracked order it names is cancelled now, stale or
          not (:meth:`cancel_refused`), and is left out of the stale pass, so it is never
          requoted, even when its cancel failed.
        - ``entry_allowed``: a stale order is requoted only if it allows it. A requote is
          a new order, so it must clear the same serving state a new entry does.

        Iterates tracked orders. For active orders with max_age_seconds > 0,
        checks if they've exceeded their timeout. When a
        :class:`QueuePositionModel` is attached and an order book is
        available, the model is consulted: if it advises *against*
        requoting (good queue position), the order is kept alive even
        though it exceeded its age threshold.

        Args:
            orderbooks: Optional mapping of ``contract_id`` to
                :class:`OrderBook`. Used by the queue position model
                to evaluate whether an aged order still has a good
                queue position.

        Returns list of replacement orders submitted.
        """
        now = datetime.now(UTC)
        replacements: list[Order] = []

        refused: set[str] = (
            set(await self.cancel_refused(must_cancel)) if must_cancel is not None else set()
        )

        # Collect stale order IDs first to avoid mutating dict during iteration
        stale_ids: list[str] = []
        for order_id, tracked in self._tracked.items():
            if (
                order_id not in refused
                and tracked.order.is_active
                and tracked.max_age_seconds > 0
                and (now - tracked.submitted_at).total_seconds() > tracked.max_age_seconds
            ):
                stale_ids.append(order_id)

        for order_id in stale_ids:
            stale = self._tracked.get(order_id)
            if stale is None:
                continue

            # When a queue model is available and we have an order book
            # for this contract, check whether the order has a good
            # queue position.  If so, skip the requote -- the order is
            # likely to fill soon despite exceeding its age threshold.
            if self._queue_model is not None and orderbooks is not None:
                contract_id = stale.signal.contract_id
                ob = orderbooks.get(contract_id)
                if ob is not None:
                    try:
                        from sibyl.execution.queue_position import QueuePositionModel

                        if isinstance(self._queue_model, QueuePositionModel):
                            qpos = self._queue_model.estimate(
                                ob,
                                stale.order.price_cents,
                                stale.order.remaining_quantity,
                                stale.order.side,
                            )
                            if not self._queue_model.should_requote(qpos, stale):
                                logger.info(
                                    "Queue model says keep order %s (depth_ratio=%.1f, "
                                    "est_wait=%.0fs)",
                                    order_id[:8],
                                    qpos.depth_ratio,
                                    qpos.estimated_wait_seconds,
                                )
                                continue
                    except Exception:
                        logger.debug(
                            "Queue position check failed for %s",
                            order_id[:8],
                            exc_info=True,
                        )

            cancelled = await self.cancel_order(order_id)
            if cancelled is None:
                continue

            # Race condition: order filled between staleness check and cancel
            if cancelled.status == OrderStatus.FILLED:
                logger.info(
                    "Stale order %s filled before cancel (race condition)",
                    order_id[:8],
                )
                continue

            if entry_allowed is not None and not _allows(entry_allowed, stale.signal):
                logger.warning(
                    "Stale order %s on %s: not requoted (the serving state allows no new "
                    "order on it)",
                    order_id[:8],
                    stale.signal.contract_id,
                )
                continue
            if stale.requote_count < stale.max_requotes:
                requote_signal = self._build_requote_signal(stale)
                if requote_signal is not None:
                    new_order = await self.submit_signal(requote_signal)
                    if new_order is None:
                        # Requote skipped by the circuit breaker (no-op). The
                        # stale order is already cancelled; leave it unreplaced.
                        logger.info(
                            "Stale order %s: requote skipped (circuit breaker open)",
                            order_id[:8],
                        )
                        continue
                    # Transfer maker management fields to the new tracked order
                    new_tracked = self._tracked.get(new_order.order_id)
                    if new_tracked is not None:
                        new_tracked.requote_count = stale.requote_count + 1
                        new_tracked.max_age_seconds = stale.max_age_seconds
                        new_tracked.max_requotes = stale.max_requotes
                        new_tracked.requote_aggression_cents = stale.requote_aggression_cents
                    replacements.append(new_order)
                    logger.info(
                        "Requoted stale order %s → %s (requote %d/%d, price %d→%d¢)",
                        order_id[:8],
                        new_order.order_id[:8],
                        stale.requote_count + 1,
                        stale.max_requotes,
                        stale.signal.price_cents,
                        requote_signal.price_cents,
                    )
                else:
                    logger.info(
                        "Stale order %s: requote price out of bounds, giving up",
                        order_id[:8],
                    )
            else:
                logger.info(
                    "Stale order %s: max requotes (%d) exhausted",
                    order_id[:8],
                    stale.max_requotes,
                )

        return replacements

    async def cancel_refused(
        self,
        must_cancel: Callable[[Signal], bool],
        *,
        contract_id: str | None = None,
    ) -> list[str]:
        """Cancel every ACTIVE tracked order ``must_cancel`` names (all contracts, or
        ``contract_id``'s only). Returns the named order ids, whether or not the venue
        confirmed the cancel. Nothing is requoted. RSI S3: the weather book runs it the
        moment its serving state is read (top of cycle) and again before a leg's own price
        sync, so a held θ entry cannot fill within the cycle; the sweep runs it too. A
        predicate that raises names nothing: an order is cancelled here only when it is
        positively one to cancel (an unknown one may be an exit)."""
        named: list[str] = []
        for order_id, tracked in list(self._tracked.items()):
            if not tracked.order.is_active:
                continue
            if contract_id is not None and tracked.signal.contract_id != contract_id:
                continue
            try:
                cancel = bool(must_cancel(tracked.signal))
            except Exception:  # noqa: BLE001 — not positively named: kept, and said so
                logger.warning("Order %s: the serving state could not judge it; kept", order_id[:8])
                cancel = False
            if not cancel:
                continue
            named.append(order_id)
            result = await self.cancel_order(order_id)
            if result is not None:
                logger.warning(
                    "Order %s on %s no longer allowed by the serving state: cancelled, never "
                    "requoted",
                    order_id[:8],
                    tracked.signal.contract_id,
                )
            else:
                logger.warning(
                    "Order %s on %s no longer allowed by the serving state: cancel FAILED, "
                    "retried at the next check, never requoted",
                    order_id[:8],
                    tracked.signal.contract_id,
                )
        return named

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
                except OrderStateUnknownError as e:
                    # The venue may hold any order of this chunk: never re-send it. Each stays
                    # PENDING and flagged for reconciliation (#2473 PR-1, F2/F3).
                    logger.error(
                        "Batch of %d: possible phantom orders, not retried: %s",
                        len(chunk_orders),
                        e,
                    )
                    for order, sig in zip(chunk_orders, chunk_signals):
                        order.status = OrderStatus.PENDING
                        tracked = self._tracked.get(order.order_id)
                        if tracked:
                            tracked.last_error = f"possible phantom order, reconcile: {e}"
                        self._handle_result(order, sig)
                    results.extend(chunk_orders)
                    break
                except RateLimitError:
                    if attempt < self._config.max_retries:
                        backoff = self._backoff_ms(attempt, base_ms=500)
                        logger.warning(
                            "Rate limited on batch (attempt %d), backing off %dms",
                            attempt + 1,
                            backoff,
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
                            attempt + 1,
                            backoff,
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
        timeout_s = self._config.order_timeout_seconds

        for attempt in range(self._config.max_retries + 1):
            if tracked:
                tracked.attempts = attempt + 1

            try:
                with log_timing(logger, "order_submit", contract_id=signal.contract_id):
                    async with asyncio.timeout(timeout_s):
                        result = await self._client.place_order(order)
                self._handle_result(result, signal)
                return result

            except TimeoutError:
                logger.warning(
                    "Order timed out after %.1fs (attempt %d), cancelling",
                    timeout_s,
                    attempt + 1,
                )
                cancel_ok = False
                try:
                    async with asyncio.timeout(self._config.cancel_timeout_seconds):
                        await self._client.cancel_order(order.order_id)
                    cancel_ok = True
                except Exception:
                    logger.warning(
                        "Cancel after timeout FAILED — order may be live at "
                        "exchange. NOT retrying to avoid duplicate.",
                        exc_info=True,
                    )
                if not cancel_ok:
                    # Cancel failed: original order may be live. Do NOT retry.
                    # Mark as rejected locally; reconciliation will detect
                    # the discrepancy if the order actually filled.
                    order.status = OrderStatus.REJECTED
                    if tracked:
                        tracked.last_error = "Timeout + cancel failure — possible phantom order"
                    self._handle_result(order, signal)
                    return order
                if attempt < self._config.max_retries:
                    backoff = self._backoff_ms(attempt)
                    await asyncio.sleep(backoff / 1000)
                else:
                    order.status = OrderStatus.REJECTED
                    if tracked:
                        tracked.last_error = f"Timed out after {timeout_s}s"
                    self._handle_result(order, signal)

            except RateLimitError:
                if attempt < self._config.max_retries:
                    backoff = self._backoff_ms(attempt, base_ms=500)
                    logger.warning(
                        "Rate limited (attempt %d), backing off %dms",
                        attempt + 1,
                        backoff,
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

            except OrderStateUnknownError as e:
                # The venue may have acted on the write (an unreadable 2xx, or a timeout, 5xx
                # or 409 on it): the order may be LIVE. Never retry (a re-POST duplicates it,
                # or 409s and was then recorded REJECTED while the venue held it). Keep it
                # non-terminal with the venue's id when salvaged, and flag it for
                # reconciliation (#2473 PR-1, P1/F2/F3).
                order.status = OrderStatus.PENDING
                order.exchange_order_id = e.exchange_order_id or ""
                if tracked:
                    tracked.last_error = f"possible phantom order, reconcile: {e}"
                logger.error(
                    "Order %s: possible phantom order (venue order_id %r), not retried: %s",
                    order.order_id[:8],
                    e.exchange_order_id,
                    e,
                )
                self._handle_result(order, signal)
                return order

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

    _TERMINAL_STATUSES = frozenset(
        {
            OrderStatus.FILLED,
            OrderStatus.CANCELLED,
            OrderStatus.REJECTED,
        }
    )

    def _handle_result(self, order: Order, signal: Signal) -> None:
        """Process order result — update stats, track fees, invoke callbacks."""
        self._submitted_count += 1

        if order.status == OrderStatus.FILLED:
            self._filled_count += 1
            # Circuit breaker: reset reject count on fill (circuit closes)
            self._circuit_reject_counts.pop(signal.contract_id, None)
            # Track exchange fees
            if self._cost_model is not None:
                fill_price = order.avg_fill_price_cents or order.price_cents
                fee = self._cost_model.fee_cents(fill_price, order.filled_quantity)
                self._total_fees_cents += fee
            if self.on_fill:
                self.on_fill(order, signal)
            logger.info(
                "order_filled: %s %dx %s @%d¢ (edge=%d¢)",
                signal.side.value,
                order.filled_quantity,
                signal.contract_id[:20],
                order.avg_fill_price_cents,
                signal.edge_cents,
                extra={
                    "order_id": order.order_id,
                    "contract_id": signal.contract_id,
                    "side": signal.side.value,
                    "fill_qty": order.filled_quantity,
                    "fill_price": order.avg_fill_price_cents,
                    "edge_cents": signal.edge_cents,
                },
            )

        elif order.status == OrderStatus.REJECTED:
            self._rejected_count += 1
            # Circuit breaker: track consecutive rejects per contract
            import time as _time

            cid = signal.contract_id
            count = self._circuit_reject_counts.get(cid, 0) + 1
            self._circuit_reject_counts[cid] = count
            if count >= self._config.circuit_breaker_max_rejects:
                self._circuit_open_until[cid] = (
                    _time.monotonic() + self._config.circuit_breaker_cooldown_s
                )
                logger.warning(
                    "Circuit breaker OPEN for %s: %d consecutive rejects, cooldown %.0fs",
                    cid[:20],
                    count,
                    self._config.circuit_breaker_cooldown_s,
                )
            tracked = self._tracked.get(order.order_id)
            reason = tracked.last_error if tracked else "unknown"
            if self.on_reject:
                self.on_reject(order, signal, reason)
            logger.warning(
                "order_rejected: %s %dx %s @%d¢ — %s",
                signal.side.value,
                signal.quantity,
                signal.contract_id[:20],
                signal.price_cents,
                reason,
                extra={
                    "order_id": order.order_id,
                    "contract_id": signal.contract_id,
                    "side": signal.side.value,
                    "qty": signal.quantity,
                    "price": signal.price_cents,
                    "reason": reason,
                },
            )

        elif order.status in (OrderStatus.OPEN, OrderStatus.PARTIAL):
            logger.info(
                "order_resting: %s %dx %s @%d¢",
                signal.side.value,
                signal.quantity,
                signal.contract_id[:20],
                signal.price_cents,
            )

        # Evict terminal orders to prevent unbounded memory growth
        if order.status in self._TERMINAL_STATUSES:
            self._tracked.pop(order.order_id, None)

    def _backoff_ms(self, attempt: int, base_ms: int | None = None) -> int:
        """Exponential backoff with jitter."""
        import random

        base = base_ms or self._config.initial_backoff_ms
        delay = base * (2**attempt)
        jitter = random.randint(0, delay // 2)
        return int(delay + jitter)

    # -------------------------------------------------------------------
    # TTL eviction for stale tracked orders
    # -------------------------------------------------------------------

    _MAX_TRACKED_AGE_SECONDS = 86400.0  # 24 hours — evict orders older than this

    def evict_stale_tracked(self) -> int:
        """Evict tracked orders older than _MAX_TRACKED_AGE_SECONDS.

        Prevents unbounded memory growth from partial/open orders that
        were never resolved (e.g., exchange filled them but we missed the update).

        Returns count of evicted entries.
        """
        now = datetime.now(UTC)
        stale_ids = [
            oid
            for oid, tracked in self._tracked.items()
            if (now - tracked.submitted_at).total_seconds() > self._MAX_TRACKED_AGE_SECONDS
        ]
        for oid in stale_ids:
            logger.info(
                "Evicting stale tracked order %s (age > %ds)",
                oid[:8],
                int(self._MAX_TRACKED_AGE_SECONDS),
            )
            self._tracked.pop(oid, None)
        return len(stale_ids)

    # -------------------------------------------------------------------
    # Diagnostics
    # -------------------------------------------------------------------

    @property
    def stats(self) -> dict:
        """Executor statistics."""
        active = sum(1 for t in self._tracked.values() if t.order.is_active)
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

    # -------------------------------------------------------------------
    # Checkpoint persistence
    # -------------------------------------------------------------------

    def snapshot_tracked_orders(self) -> list[dict]:
        """Serialize active tracked orders for crash-recovery checkpointing."""
        result = []
        for order_id, tracked in self._tracked.items():
            if not tracked.order.is_active:
                continue
            result.append(
                {
                    "order_id": order_id,
                    "contract_id": tracked.signal.contract_id,
                    "side": tracked.signal.side.value,
                    "price_cents": tracked.signal.price_cents,
                    "quantity": tracked.signal.quantity,
                    "edge_cents": getattr(tracked.signal, "edge_cents", 0),
                    "model_prob": getattr(tracked.signal, "model_prob", None),
                    "strategy": getattr(tracked.signal, "strategy", ""),
                    "status": tracked.order.status.value,
                    "submitted_at": tracked.submitted_at.isoformat(),
                    "attempts": tracked.attempts,
                }
            )
        return result

    def restore_tracked_orders(self, data: list[dict]) -> int:
        """Rebuild minimal TrackedOrder entries from checkpoint data.

        Returns number of orders restored.
        """
        restored = 0
        for entry in data:
            order_id = entry.get("order_id", "")
            if not order_id or order_id in self._tracked:
                continue

            signal = Signal(
                contract_id=entry.get("contract_id", ""),
                side=Side(entry.get("side", "yes")),
                quantity=entry.get("quantity", 0),
                price_cents=entry.get("price_cents", 0),
                edge_cents=entry.get("edge_cents", 0),
                model_prob=entry.get("model_prob", 0.5),
                confidence=0.0,
                strategy=entry.get("strategy", "restored"),
            )
            order = Order(
                order_id=order_id,
                contract_id=entry.get("contract_id", ""),
                side=Side(entry.get("side", "yes")),
                price_cents=entry.get("price_cents", 0),
                quantity=entry.get("quantity", 0),
                status=OrderStatus(entry.get("status", "open")),
            )
            submitted_at_str = entry.get("submitted_at")
            submitted_at = (
                datetime.fromisoformat(submitted_at_str) if submitted_at_str else datetime.now(UTC)
            )
            self._tracked[order_id] = TrackedOrder(
                signal=signal,
                order=order,
                submitted_at=submitted_at,
                attempts=entry.get("attempts", 0),
            )
            restored += 1

        if restored:
            logger.info("Restored %d tracked orders from checkpoint", restored)
        return restored
