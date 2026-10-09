"""
Paper trading client that mirrors live exchange behavior.

Simulates a prediction market order book with realistic fill logic:
- Limit orders only fill when price crosses the spread
- Configurable latency and fill probability
- Maintains positions, balances, and fill history in memory
- Identical interface to KalshiClient via MarketClient ABC

Design principle: if it works in paper, it works live.

Usage:
    from sibyl.markets.paper_client import PaperMarketClient

    client = PaperMarketClient(initial_balance_cents=100_000)  # $1,000

    order = Order(
        order_id="test-1",
        contract_id="KXNFL-26-AFC-KC",
        side=Side.YES,
        price_cents=55,
        quantity=10,
    )
    result = await client.place_order(order)
    print(result.status)  # OrderStatus.OPEN or OrderStatus.FILLED
"""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from sibyl.execution.trade_executor import CostModel

from sibyl.markets.base import (
    Contract,
    ContractNotFoundError,
    ContractType,
    Fill,
    InsufficientBalanceError,
    MarketClient,
    MarketData,
    Order,
    OrderBook,
    OrderBookLevel,
    OrderRejectedError,
    OrderStatus,
    Position,
    Side,
)

logger = logging.getLogger(__name__)


#: Quote provenance markers (quote-fix, 2026-07). ``kalshi_live`` = a real
#: two-sided Kalshi quote (scan harvest or public-endpoint sweep);
#: ``model_seed`` = the model's own prediction used as a bootstrap price
#: (edge vs it is tautologically ~0); ``default`` = the 50¢ placeholder
#: (edge vs it is fantasy). Only ``kalshi_live`` quotes are trustworthy for
#: edge computation — the [trader.quote_quality] gate keys off this.
QUOTE_SOURCE_KALSHI_LIVE = "kalshi_live"
QUOTE_SOURCE_MODEL_SEED = "model_seed"
QUOTE_SOURCE_DEFAULT = "default"


def two_sided_quote_ok(bid_cents: object, ask_cents: object) -> bool:
    """True iff (bid, ask) is a sane two-sided binary quote: both present,
    integral, and 1 <= bid <= ask <= 99. One-sided (None/0), crossed
    (bid > ask), or out-of-range quotes are NOT usable — a degenerate fetch
    must never displace a good quote.
    """
    if isinstance(bid_cents, bool) or isinstance(ask_cents, bool):
        return False
    if not isinstance(bid_cents, int) or not isinstance(ask_cents, int):
        return False
    return 1 <= bid_cents <= ask_cents <= 99


@dataclass
class SimulatedMarket:
    """A simulated market for a single contract.

    Maintains a synthetic order book with configurable spread around
    a "true" mid price. External orders interact with this book.

    When a REAL two-sided quote has been installed via
    ``PaperMarketClient.update_quote`` the explicit ``quote_bid_cents`` /
    ``quote_ask_cents`` take precedence over the synthetic mid±half_spread
    book, so paper fills happen against actual Kalshi touch prices.
    """

    contract_id: str
    mid_price_cents: int = 50  # Current "true" mid price
    half_spread_cents: int = 2  # Half the bid-ask spread
    volume: int = 0
    open_interest: int = 0
    # Binary (Kalshi-style) contracts price in 1-99¢ = probability; real_dollar
    # contracts (futures) price in real cents (NG ~322¢, ES ~754950¢), so the 99¢
    # ceiling that floors/inverts a binary book must be lifted for them.
    real_dollar: bool = False
    # Explicit two-sided quote (real venue data). None = synthetic book.
    quote_bid_cents: int | None = None
    quote_ask_cents: int | None = None
    # Provenance + staleness for the quote-quality gate.
    quote_source: str = QUOTE_SOURCE_DEFAULT
    quote_updated_at: datetime | None = None

    @property
    def _ceiling_cents(self) -> int:
        # ~$100k/contract — generous headroom for index futures (ES ~$7.5k),
        # while keeping a real ceiling so a runaway price can't overflow.
        return 100_000_000 if self.real_dollar else 99

    @property
    def quote_is_fresh(self) -> bool:
        """Is the installed two-sided quote recent enough to be authoritative?

        Nothing used to expire a quote, and two things keyed off its mere
        EXISTENCE: these touch properties, and ``set_price``'s refusal to move a
        ``kalshi_live`` contract. So one successful ``update_quote`` froze the
        whole book for that contract at that instant — touch pinned and mid no
        longer tracking the venue's last trade.

        That is reachable on a HEALTHY sweep, not just a dead one: the feed calls
        ``update_quote`` only on sane two-sided data, and books go one-sided
        routinely near resolution, so every skipped update leaves the old quote
        installed and authoritative.

        Crypto survived it because its quote-quality gate reads the age and
        refuses to trade. A domain whose gate is inert has no such protection,
        which is why this belongs in the BOOK rather than in the gate.
        """
        if self.quote_bid_cents is None or self.quote_ask_cents is None:
            return False
        if self.quote_updated_at is None:
            return False
        age_s = (datetime.now(UTC) - self.quote_updated_at).total_seconds()
        return age_s <= QUOTE_MAX_AGE_S

    @property
    def best_bid_cents(self) -> int:
        if self.quote_bid_cents is not None and self.quote_is_fresh:
            return self.quote_bid_cents
        return max(1, self.mid_price_cents - self.half_spread_cents)

    @property
    def best_ask_cents(self) -> int:
        if self.quote_ask_cents is not None and self.quote_is_fresh:
            return self.quote_ask_cents
        return min(self._ceiling_cents, self.mid_price_cents + self.half_spread_cents)

    def to_orderbook(self) -> OrderBook:
        """Generate a synthetic order book snapshot."""
        # Create 5 levels of depth on each side
        bids = []
        asks = []
        ceiling = self._ceiling_cents
        for i in range(5):
            bid_price = max(1, self.best_bid_cents - i)
            ask_price = min(ceiling, self.best_ask_cents + i)
            # Deeper levels have more quantity (realistic shape)
            qty = 50 + i * 20
            if bid_price >= 1:
                bids.append(OrderBookLevel(price_cents=bid_price, quantity=qty))
            if ask_price <= ceiling:
                asks.append(OrderBookLevel(price_cents=ask_price, quantity=qty))
        return OrderBook(
            contract_id=self.contract_id,
            yes_bids=bids,
            yes_asks=asks,
        )

    def to_market_data(self) -> MarketData:
        # Sample freshness ONCE. `best_bid_cents`, `best_ask_cents` and the two
        # provenance fields each consulted `quote_is_fresh` independently — five
        # `datetime.now()` calls describing up to five different instants. The
        # dangerous divergence is a quote landing mid-construction: the prices
        # come back as the synthetic fallback while the flag reads fresh, and the
        # consumer then stamps invented numbers as a real touch. One snapshot has
        # to mean one instant.
        fresh = self.quote_is_fresh
        if fresh and self.quote_bid_cents is not None and self.quote_ask_cents is not None:
            bid, ask = self.quote_bid_cents, self.quote_ask_cents
        else:
            bid = max(1, self.mid_price_cents - self.half_spread_cents)
            ask = min(self._ceiling_cents, self.mid_price_cents + self.half_spread_cents)
        return MarketData(
            contract_id=self.contract_id,
            last_price_cents=self.mid_price_cents,
            yes_bid_cents=bid,
            yes_ask_cents=ask,
            volume_24h=self.volume,
            open_interest=self.open_interest,
            # Provenance travels WITH the prices. `best_bid_cents` silently
            # substitutes a synthetic touch once the quote is stale, so a
            # consumer that reads the prices without this flag cannot tell a
            # market from an invention.
            quote_fresh=fresh,
            quote_observed_at=self.quote_updated_at if fresh else None,
        )


#: How long an installed two-sided quote stays authoritative.
#:
#: `KalshiQuoteFeed`'s full sweep is floored at 120s and it retries with backoff,
#: so a quote older than this means several sweeps in a row failed to refresh it
#: — or the venue stopped quoting both sides. Past that point the touch is not a
#: market, and the synthetic spread around a live mid is at least honest about
#: being derived. Deliberately generous relative to the sweep floor so ordinary
#: jitter never flaps the book.
QUOTE_MAX_AGE_S: float = 900.0


class PaperMarketClient(MarketClient):
    """Paper trading client with realistic order book simulation.

    Fills logic:
    - YES buy at price >= best ask → immediate fill at ask price
    - YES buy at price < best ask → rests on book, fills on price tick
    - NO buy at price >= (100 - best bid) → immediate fill
    - Partial fills when order quantity > available depth

    The client tracks:
    - Account balance (decremented on fills, credited on settlements)
    - Open orders (can be cancelled)
    - Positions (updated on fills)
    - Fill history (immutable trade log)
    """

    def __init__(
        self,
        initial_balance_cents: int = 100_000,
        default_spread_cents: int = 4,
        fee_per_contract_cents: int = 0,
        fee_model: CostModel | None = None,
        ioc_mode: bool = True,
        conservative_fill: bool = False,  # Item 5.3: require trade-through
        trade_through_ticks: int = 1,  # Price must move N ticks beyond limit
        latency_ms: int = 0,  # Simulated latency (0 = instant)
    ):
        self._balance_cents = initial_balance_cents
        self._initial_balance_cents = initial_balance_cents
        self._default_half_spread = default_spread_cents // 2
        self._fee_cents = fee_per_contract_cents
        self._fee_model = fee_model
        self._ioc_mode = ioc_mode
        self._conservative_fill = conservative_fill
        self._trade_through_ticks = trade_through_ticks
        self._latency_ms = latency_ms

        # State
        self._orders: dict[str, Order] = {}
        self._fills: list[Fill] = []
        self._positions: dict[str, Position] = {}  # contract_id → Position
        self._markets: dict[str, SimulatedMarket] = {}  # contract_id → market
        self._contracts: dict[str, Contract] = {}  # contract_id → metadata
        self._resting_orders: dict[str, list[str]] = defaultdict(list)  # contract_id → [order_ids]
        self._halted: set[str] = set()  # contracts no order may fill on (halt_contract)

    # -------------------------------------------------------------------
    # Market setup
    # -------------------------------------------------------------------

    def register_contract(
        self,
        contract_id: str,
        mid_price_cents: int = 50,
        title: str = "",
        contract_type: ContractType = ContractType.MONEYLINE,
        domain: str = "",
        event_id: str = "",
        real_dollar: bool = False,
        half_spread_cents: int | None = None,
        quote_source: str = QUOTE_SOURCE_DEFAULT,
    ) -> None:
        """Register a contract for paper trading.

        Must be called before placing orders on a contract.

        ``real_dollar`` lifts the 1-99¢ binary-contract price bounds for
        contracts that trade in real cents (futures). ``half_spread_cents``
        overrides the client default (futures use a tight spread so an order at
        the mark fills rather than resting forever against a 99¢-capped book).
        ``quote_source`` records the provenance of the seed price (``default`` /
        ``model_seed``); a real venue quote is installed via ``update_quote``
        which stamps ``kalshi_live`` + a freshness timestamp.
        """
        half_spread = (
            half_spread_cents if half_spread_cents is not None else self._default_half_spread
        )
        self._markets[contract_id] = SimulatedMarket(
            contract_id=contract_id,
            mid_price_cents=mid_price_cents,
            half_spread_cents=half_spread,
            real_dollar=real_dollar,
            quote_source=quote_source,
        )
        self._contracts[contract_id] = Contract(
            contract_id=contract_id,
            event_id=event_id or f"evt-{contract_id}",
            title=title or contract_id,
            contract_type=contract_type,
            domain=domain,
            last_price_cents=mid_price_cents,
            is_active=True,
        )
        logger.info(
            "Registered contract %s mid=%d¢ spread=%d¢%s",
            contract_id,
            mid_price_cents,
            half_spread * 2,
            " real_dollar" if real_dollar else "",
        )

    def is_real_dollar(self, contract_id: str) -> bool:
        """True if ``contract_id`` is registered under the real-dollar price model.

        Lets a price feed decide register-vs-update off the client's actual state
        rather than an out-of-band cache — so a contract re-registered as binary
        (e.g. a 50¢ refresh seed) is re-registered real_dollar instead of having its
        real price silently clamped to 99¢ by ``set_price``.
        """
        market = self._markets.get(contract_id)
        return bool(market and market.real_dollar)

    def current_mark_cents(self, contract_id: str) -> int | None:
        """Current simulated mid (mark-to-market price) for a registered contract.

        None when the contract isn't registered. Lets the LiveTrader mark every open
        position at the client's real price — including a futures front-month the
        price feed registered but the static contract_ids never scanned, which would
        otherwise be skipped by the mark-to-market step.
        """
        market = self._markets.get(contract_id)
        return market.mid_price_cents if market else None

    def close_position_at(self, contract_id: str, price_cents: int) -> None:
        """Drop a settled real-dollar (futures) position to keep the client's positions
        in sync with the tracker at expiry.

        Futures settle to a PRICE, not a binary 0/100¢ payout, so they don't go through
        ``settle_contract``; ``PnLTracker.close_position_at`` realizes the price-based
        P&L (the cash source of truth). This is position-sync only — without it the
        client's ``self._positions`` would keep quantity>0 and the next reconciliation
        would flag a phantom (the AU-FOLLOWUP-4 mirror, for the futures close path).
        """
        self._positions.pop(contract_id, None)
        self._markets.pop(contract_id, None)

    def halt_contract(self, contract_id: str) -> None:
        """Stop ``contract_id`` trading, as a futures month past its last trading day does.

        Its resting orders are cancelled (reserved funds refunded), and from here on no
        order on it fills, at placement or on a price move. Its mark can still move: the
        futures feed carries a held expired month at cost, valuation only (#2479 D2).
        """
        self._halted.add(contract_id)
        for order_id in self._resting_orders.pop(contract_id, []):
            order = self._orders.get(order_id)
            if order is not None and order.is_active:
                self._balance_cents += order.price_cents * order.remaining_quantity
                order.status = OrderStatus.CANCELLED
                order.updated_at = datetime.now(UTC)

    def is_halted(self, contract_id: str) -> bool:
        """True once :meth:`halt_contract` has stopped ``contract_id`` trading."""
        return contract_id in self._halted

    def set_price(self, contract_id: str, mid_price_cents: int) -> list[Fill]:
        """Update the simulated mid price and check resting orders for fills.

        Returns any fills triggered by the price movement.

        A contract carrying a REAL ``kalshi_live`` quote is protected: a
        synthetic price (BS feed / 50¢ refresh seed) must never displace real
        venue data — the quote is retained and AGE degrades it instead (the
        [trader.quote_quality] staleness gate blocks trading on it; the quote
        sweep refreshes it). No-op + debug log in that case.
        """
        if contract_id not in self._markets:
            raise ContractNotFoundError(f"Contract {contract_id} not registered")

        market = self._markets[contract_id]
        if market.quote_source == QUOTE_SOURCE_KALSHI_LIVE and market.quote_is_fresh:
            logger.debug(
                "set_price(%s, %d¢) ignored — contract carries a kalshi_live quote",
                contract_id,
                mid_price_cents,
            )
            return []
        old_mid = market.mid_price_cents
        # Binary contracts clamp to 1-99¢ (probability); real_dollar (futures)
        # clamp only to the much higher ceiling so a 322¢ NG price survives.
        market.mid_price_cents = max(1, min(market._ceiling_cents, mid_price_cents))

        triggered_fills = self._sweep_resting_orders(contract_id, market)
        if triggered_fills:
            logger.info(
                "Price move %d→%d¢ on %s triggered %d fills",
                old_mid,
                mid_price_cents,
                contract_id,
                len(triggered_fills),
            )

        return triggered_fills

    def update_quote(
        self,
        contract_id: str,
        yes_bid_cents: int | None,
        yes_ask_cents: int | None,
        *,
        source: str = QUOTE_SOURCE_KALSHI_LIVE,
    ) -> list[Fill]:
        """Install a REAL two-sided quote on a registered binary contract.

        Sanity contract (panel-mandated): the update is applied ONLY when both
        sides are present and ``1 <= bid <= ask <= 99``. A one-sided, crossed,
        or out-of-range fetch does NOT update — the previous quote (and its
        ``quote_updated_at``) is retained so age, not garbage, degrades it.
        Never raises for a bad quote; returns any fills triggered against the
        new touch prices. Wide spreads are accepted here (they are real) — the
        max_spread_cents knob is a TRADING gate, not an update filter.
        """
        if contract_id not in self._markets:
            raise ContractNotFoundError(f"Contract {contract_id} not registered")
        market = self._markets[contract_id]
        if market.real_dollar:
            logger.debug("update_quote(%s) ignored — real_dollar contract", contract_id)
            return []
        if not two_sided_quote_ok(yes_bid_cents, yes_ask_cents):
            logger.debug(
                "update_quote(%s) rejected — degenerate quote bid=%s ask=%s",
                contract_id,
                yes_bid_cents,
                yes_ask_cents,
            )
            return []
        assert yes_bid_cents is not None and yes_ask_cents is not None  # narrowed above
        market.quote_bid_cents = yes_bid_cents
        market.quote_ask_cents = yes_ask_cents
        market.mid_price_cents = max(1, min(99, round((yes_bid_cents + yes_ask_cents) / 2)))
        market.quote_source = source
        market.quote_updated_at = datetime.now(UTC)
        return self._sweep_resting_orders(contract_id, market)

    def quote_quality(self, contract_id: str) -> dict | None:
        """Quote provenance/staleness snapshot for the quote-quality gate.

        Returns ``None`` for an unregistered contract; otherwise a dict with
        ``source`` (kalshi_live/model_seed/default), ``updated_at``, ``age_s``
        (None when never updated with a real quote), ``bid_cents``/``ask_cents``
        (explicit quote only — None for a synthetic book) and ``spread_cents``.
        """
        market = self._markets.get(contract_id)
        if market is None:
            return None
        age_s: float | None = None
        if market.quote_updated_at is not None:
            age_s = max(0.0, (datetime.now(UTC) - market.quote_updated_at).total_seconds())
        spread: int | None = None
        if market.quote_bid_cents is not None and market.quote_ask_cents is not None:
            spread = market.quote_ask_cents - market.quote_bid_cents
        return {
            "source": market.quote_source,
            "updated_at": market.quote_updated_at,
            "age_s": age_s,
            "bid_cents": market.quote_bid_cents,
            "ask_cents": market.quote_ask_cents,
            "spread_cents": spread,
            # Whether this quote is still authoritative. Consumers that record
            # provenance need it: the bid/ask above are the INSTALLED quote,
            # which stops being what `best_bid_cents`/`best_ask_cents` return
            # once it ages past QUOTE_MAX_AGE_S.
            "fresh": market.quote_is_fresh,
        }

    def set_fill_listener(self, listener: Callable[[Fill, Order], None] | None) -> None:
        """Register a callback fired for every resting-order sweep fill.

        The 2026-07-11 crypto incident: resting (non-IOC) orders fill
        asynchronously inside this client on quote updates, but callers of
        ``update_quote``/``set_price`` discarded the returned fills — so those
        fills mutated the CLIENT book without ever reaching
        ``PnLTracker.record_fill``. The books diverged (client no×900 vs
        tracker no×100), exit sizing read the inflated client quantity, and the
        tracker's flip branch minted phantom opposite-side residuals.

        The listener closes that gap at the SOURCE (positions-ledger rule:
        every write site emits a ledger event) — no call site can drop a sweep
        fill again. ``LiveTrader`` wires this hasattr-gated (the cross-client
        mirror pattern); real exchange clients simply lack the method.
        """
        self._fill_listener = listener

    def _sweep_resting_orders(self, contract_id: str, market: SimulatedMarket) -> list[Fill]:
        """Re-check resting orders against the (updated) book; return new fills."""
        triggered_fills: list[Fill] = []
        remaining_order_ids: list[str] = []

        for order_id in self._resting_orders.get(contract_id, []):
            order = self._orders.get(order_id)
            if order is None or not order.is_active:
                continue

            fills = self._try_fill_order(order, market)
            triggered_fills.extend(fills)
            listener = getattr(self, "_fill_listener", None)
            if listener is not None:
                for fill in fills:
                    try:
                        listener(fill, order)
                    except Exception:  # noqa: BLE001 — a listener error must never break a quote update
                        logger.error(
                            "fill listener failed for sweep fill %s on %s — "
                            "LEDGER MAY DIVERGE from client book",
                            fill.fill_id[:8],
                            contract_id,
                            exc_info=True,
                        )

            if order.is_active:
                remaining_order_ids.append(order_id)

        self._resting_orders[contract_id] = remaining_order_ids
        return triggered_fills

    # -------------------------------------------------------------------
    # MarketClient ABC implementation
    # -------------------------------------------------------------------

    async def place_order(self, order: Order) -> Order:
        """Place an order on the simulated exchange.

        Immediately fills if the limit price crosses the current spread.
        Otherwise, the order rests on the book.
        """
        contract_id = order.contract_id
        if contract_id not in self._markets:
            raise ContractNotFoundError(f"Contract {contract_id} not registered")

        # Check balance. Reservation is full notional (price × qty) for every contract,
        # including real_dollar futures — i.e. futures are CASH-accounted, not margin-
        # accounted. This is conservative (over-reserves vs. true initial margin) but
        # internally consistent: the PnLTracker's open_cost_basis and this balance both
        # move by notional, so reconciliation agrees (gmk futures books reconcile at
        # residual 0). A margin model would have to change BOTH ledgers in lockstep or it
        # introduces tracker/client divergence for no P&L-correctness gain — deliberately
        # left as-is (#30). P&L itself is correct via the cents-aware tracker regardless.
        required_cents = order.price_cents * order.quantity
        if required_cents > self._balance_cents:
            order.status = OrderStatus.REJECTED
            raise InsufficientBalanceError(f"Need {required_cents}¢, have {self._balance_cents}¢")

        # Reserve funds
        self._balance_cents -= required_cents
        order.status = OrderStatus.OPEN
        order.updated_at = datetime.now(UTC)
        self._orders[order.order_id] = order

        # Try immediate fill
        market = self._markets[contract_id]
        logger.info(
            "paper_place: %s %s %d@%d¢ on %s (mid=%d bid=%d ask=%d ioc=%s)",
            order.order_id[:8],
            order.side.value,
            order.quantity,
            order.price_cents,
            contract_id[:25],
            market.mid_price_cents,
            market.best_bid_cents,
            market.best_ask_cents,
            self._ioc_mode,
        )
        fills = self._try_fill_order(order, market)

        if not fills and order.is_active:
            if self._ioc_mode:
                # IOC: cancel unfilled orders, return reserved funds
                refund = order.price_cents * order.remaining_quantity
                self._balance_cents += refund
                order.status = OrderStatus.CANCELLED
                order.updated_at = datetime.now(UTC)
                logger.debug(
                    "IOC cancel %s: %s %d@%d¢ on %s (refund %d¢)",
                    order.order_id[:8],
                    order.side.value,
                    order.quantity,
                    order.price_cents,
                    contract_id,
                    refund,
                )
            else:
                # Order rests on book
                self._resting_orders[contract_id].append(order.order_id)
                logger.debug(
                    "Order %s resting: %s %d@%d¢ on %s",
                    order.order_id[:8],
                    order.side.value,
                    order.quantity,
                    order.price_cents,
                    contract_id,
                )
        elif order.status == OrderStatus.FILLED:
            logger.debug(
                "Order %s filled immediately: %s %d@%d¢",
                order.order_id[:8],
                order.side.value,
                order.filled_quantity,
                order.avg_fill_price_cents,
            )

        return order

    async def cancel_order(self, order_id: str) -> Order:
        """Cancel a resting order and return reserved funds."""
        if order_id not in self._orders:
            raise OrderRejectedError(f"Order {order_id} not found")

        order = self._orders[order_id]
        if not order.is_active:
            raise OrderRejectedError(f"Order {order_id} is {order.status.value}, cannot cancel")

        # Return reserved funds for unfilled portion
        refund = order.price_cents * order.remaining_quantity
        self._balance_cents += refund

        order.status = OrderStatus.CANCELLED
        order.updated_at = datetime.now(UTC)

        # Remove from resting orders
        contract_resting = self._resting_orders.get(order.contract_id, [])
        if order_id in contract_resting:
            contract_resting.remove(order_id)

        logger.debug("Cancelled order %s, refunded %d¢", order_id[:8], refund)
        return order

    async def get_order(self, order_id: str) -> Order:
        if order_id not in self._orders:
            raise OrderRejectedError(f"Order {order_id} not found")
        return self._orders[order_id]

    async def get_positions(self) -> list[Position]:
        return [p for p in self._positions.values() if p.quantity > 0]

    def sync_positions_from_local(self, positions: list[Position]) -> None:
        """Seed paper-client positions from local PnLTracker checkpoint.

        Audit 2026-05-21 AU-FOLLOWUP-3: PaperMarketClient is in-memory only —
        every restart starts with ``_positions = {}``. PnLTracker, by
        contrast, reloads its positions from ``data/paper_<domain>_state.json``
        on each restart. A restart with a non-empty checkpoint therefore
        produces a "Phantom position" critical reconciliation discrepancy
        ("local has position, exchange does not") on the first cycle.

        PR #313 (AU-FOLLOWUP-2) auto-fixes the OPPOSITE direction
        (missing-position: exchange has, local doesn't) by adoption.
        Phantoms are intentionally NOT auto-fixed because deleting local
        state could mask partial-fill loss. So restart-with-positions
        needs to be prevented at startup rather than healed at runtime.

        This method is the prevention path: the factory calls it once after
        PnLTracker checkpoint loads, pushing the tracker's positions into
        ``_positions``. From then on, the paper client and tracker start
        the first reconciliation cycle in agreement.

        Replaces ``_positions`` entirely — any preexisting state is
        dropped. This is intentional because the call site is "factory
        startup, right after checkpoint load" — there is no other source
        of state to preserve.

        Args:
            positions: Snapshot from ``PnLTracker.open_positions`` after
                checkpoint reload. Zero-quantity positions are skipped.
        """
        self._positions.clear()
        for pos in positions:
            if pos.quantity <= 0:
                continue
            self._positions[pos.contract_id] = pos

    async def get_balance_cents(self) -> int:
        return self._balance_cents

    async def get_orderbook(self, contract_id: str) -> OrderBook:
        if contract_id not in self._markets:
            raise ContractNotFoundError(f"Contract {contract_id} not registered")
        return self._markets[contract_id].to_orderbook()

    async def get_market_data(self, contract_id: str) -> MarketData:
        if contract_id not in self._markets:
            raise ContractNotFoundError(f"Contract {contract_id} not registered")
        return self._markets[contract_id].to_market_data()

    async def get_contract(self, contract_id: str) -> Contract:
        if contract_id not in self._contracts:
            raise ContractNotFoundError(f"Contract {contract_id} not registered")
        return self._contracts[contract_id]

    async def get_fills(self, order_id: str | None = None) -> list[Fill]:
        if order_id is None:
            return list(self._fills)
        return [f for f in self._fills if f.order_id == order_id]

    async def cancel_all_orders(self, contract_id: str | None = None) -> int:
        cancelled = 0
        for oid, order in list(self._orders.items()):
            if not order.is_active:
                continue
            if contract_id and order.contract_id != contract_id:
                continue
            await self.cancel_order(oid)
            cancelled += 1
        return cancelled

    # -------------------------------------------------------------------
    # Settlement
    # -------------------------------------------------------------------

    def settle_contract(self, contract_id: str, outcome_yes: bool) -> list[tuple[str, int]]:
        """Settle a contract and pay out positions.

        Args:
            contract_id: The contract to settle.
            outcome_yes: True if YES outcome, False if NO.

        Returns:
            List of (position_key, payout_cents) for settled positions.
        """
        return self._settle_at(
            contract_id, 100 if outcome_yes else 0, "YES" if outcome_yes else "NO"
        )

    def settle_contract_at(self, contract_id: str, yes_payout_cents: int) -> list[tuple[str, int]]:
        """Settle a contract at the venue's PRICE, a "last fair price" (#2393): a YES
        contract is paid ``yes_payout_cents`` and a NO contract ``100 - yes_payout_cents``,
        whole cents. Mirrors ``PnLTracker.settle_contract_at`` so the two books agree."""
        if (
            isinstance(yes_payout_cents, bool)
            or not isinstance(yes_payout_cents, int)
            or not 0 <= yes_payout_cents <= 100
        ):
            raise ValueError(
                f"settle_contract_at: yes_payout_cents must be an int in [0, 100], "
                f"got {yes_payout_cents!r}"
            )
        return self._settle_at(contract_id, yes_payout_cents, f"{yes_payout_cents}¢ a YES contract")

    def _settle_at(
        self, contract_id: str, yes_payout_cents: int, outcome_label: str
    ) -> list[tuple[str, int]]:
        """Settle ``contract_id``: a YES contract is paid ``yes_payout_cents`` (100/0 for a
        yes/no market), a NO contract the rest of 100, any other side nothing."""
        payouts = []

        # Cancel any resting orders
        for order_id in list(self._resting_orders.get(contract_id, [])):
            order = self._orders.get(order_id)
            if order and order.is_active:
                refund = order.price_cents * order.remaining_quantity
                self._balance_cents += refund
                order.status = OrderStatus.CANCELLED
                order.updated_at = datetime.now(UTC)

        self._resting_orders.pop(contract_id, None)

        # Settle positions
        position = self._positions.get(contract_id)
        if position and position.quantity > 0:
            # YES is paid the YES payout, NO the rest of 100, any other side nothing (a
            # yes/no market: 100 to the winner, 0 to the loser, exactly as before).
            if position.side == Side.YES:
                per_contract = yes_payout_cents
            elif position.side == Side.NO:
                per_contract = 100 - yes_payout_cents
            else:
                per_contract = 0
            payout = per_contract * position.quantity

            self._balance_cents += payout
            payouts.append((contract_id, payout))
            logger.info(
                "Settled %s: %s %d contracts → %d¢ payout (outcome=%s)",
                contract_id,
                position.side.value,
                position.quantity,
                payout,
                outcome_label,
            )
            position.quantity = 0

        # Deactivate contract
        if contract_id in self._contracts:
            self._contracts[contract_id].is_active = False

        return payouts

    # -------------------------------------------------------------------
    # Internal fill logic
    # -------------------------------------------------------------------

    def _try_fill_order(self, order: Order, market: SimulatedMarket) -> list[Fill]:
        """Attempt to fill an order against the simulated market.

        Fill rules:
        - YES buy fills at ask when limit >= ask
        - NO buy fills at (100 - bid) when limit >= (100 - bid)
        - Partial fills when order qty > depth at price level
        """
        fills: list[Fill] = []
        if order.contract_id in self._halted:
            return fills  # a halted contract never fills (halt_contract)

        if order.side == Side.YES:
            fill_price = market.best_ask_cents
            can_fill = order.price_cents >= fill_price
        elif order.side == Side.BUY:
            # Equity/spot BUY: fill at the ask price
            fill_price = market.best_ask_cents
            can_fill = order.price_cents >= fill_price
        elif order.side == Side.SELL:
            # Equity/spot SELL: fill at the bid price
            fill_price = market.best_bid_cents
            can_fill = order.price_cents <= fill_price
        else:
            # NO buy: need to pay (100 - best_bid) to take the other side
            fill_price = 100 - market.best_bid_cents
            can_fill = order.price_cents >= fill_price

        if not can_fill:
            return fills

        # Item 5.3: Conservative fill — require trade-through
        if self._conservative_fill:
            if order.side == Side.YES:
                # Price must trade THROUGH: ask must be below limit - threshold
                if fill_price > order.price_cents - self._trade_through_ticks:
                    return fills
            elif order.side == Side.NO:
                # NO buy: complement price must trade through
                if fill_price > order.price_cents - self._trade_through_ticks:
                    return fills

        # Fill the full remaining quantity (simplified — no partial depth)
        fill_qty = order.remaining_quantity
        if self._fee_model is not None:
            fill_fee_cents = self._fee_model.fee_cents(fill_price, fill_qty)
        else:
            fill_fee_cents = self._fee_cents * fill_qty
        fill = Fill(
            fill_id=str(uuid.uuid4()),
            order_id=order.order_id,
            contract_id=order.contract_id,
            side=order.side,
            price_cents=fill_price,
            quantity=fill_qty,
            fee_cents=fill_fee_cents,
            executed_at=datetime.now(UTC),
        )

        # Update order
        order.filled_quantity += fill_qty
        order.avg_fill_price_cents = fill_price
        order.fee_cents += fill_fee_cents
        order.status = OrderStatus.FILLED
        order.updated_at = datetime.now(UTC)

        # Adjust balance: refund reserved amount, charge actual fill cost
        # Reserved: order.price_cents * fill_qty (already deducted)
        # Actual cost: fill_price * fill_qty + fees
        reserved = order.price_cents * fill_qty
        actual_cost = fill_price * fill_qty + fill.fee_cents
        balance_adjustment = reserved - actual_cost  # Positive = refund
        self._balance_cents += balance_adjustment

        # Update position
        self._update_position(fill, order.contract_id)

        # Update market volume
        market.volume += fill_qty
        market.open_interest += fill_qty

        # Record fill
        self._fills.append(fill)
        fills.append(fill)

        return fills

    def _update_position(self, fill: Fill, contract_id: str) -> None:
        """Update or create position from a fill.

        Pulls `domain` and `asset_class` from the registered Contract metadata
        when available (`self._contracts`) so paper positions carry the same
        tags as real-exchange positions for downstream Festina + portfolio
        gates. Falls back to defaults ("") when the contract isn't registered
        — legacy behavior for tests that bypass `add_market(...)`.
        """
        if contract_id in self._positions:
            self._positions[contract_id].update_from_fill(fill)
        else:
            contract = self._contracts.get(contract_id)
            domain = contract.domain if contract is not None else ""
            asset_class = contract.asset_class if contract is not None else ""
            self._positions[contract_id] = Position(
                contract_id=contract_id,
                side=fill.side,
                quantity=fill.quantity,
                avg_entry_cents=fill.price_cents,
                domain=domain,
                asset_class=asset_class,
            )

    # -------------------------------------------------------------------
    # Diagnostics
    # -------------------------------------------------------------------

    @property
    def total_pnl_cents(self) -> int:
        """Total realized + unrealized P&L in cents.

        Equity = cash_balance + sum(position_market_value); PnL = equity - initial.

        Binary (1-99¢) contracts: a YES is worth its mid, a NO is worth ``100 - mid``.
        Real-dollar (futures/equity) contracts settle to a PRICE, not a 0/100 payout, so
        the ``100 - mid`` NO formula would be nonsense for a futures BUY (e.g. NG at 322¢
        → ``100-322``). They're valued directionally instead. Because a fill debits cost
        for BOTH sides here (the binary-era cash model — see ``_apply_fill``), the equity
        identity needs ``mid×qty`` for a long and ``(2·entry − mid)×qty`` for a short to
        recover the correct (entry−mid)×qty short P&L. (The live futures P&L source of
        truth is the cents-aware PnLTracker, not this diagnostic property.)
        """
        position_value = 0
        for cid, pos in self._positions.items():
            if pos.quantity <= 0 or cid not in self._markets:
                continue
            market = self._markets[cid]
            mid = market.mid_price_cents
            if market.real_dollar:
                if pos.side == Side.SELL:
                    position_value += (2 * pos.avg_entry_cents - mid) * pos.quantity
                else:
                    position_value += mid * pos.quantity
            elif pos.side == Side.YES:
                position_value += mid * pos.quantity
            else:
                position_value += (100 - mid) * pos.quantity
        return (self._balance_cents + position_value) - self._initial_balance_cents

    @property
    def total_pnl_dollars(self) -> float:
        return self.total_pnl_cents / 100.0

    @property
    def open_order_count(self) -> int:
        return sum(1 for o in self._orders.values() if o.is_active)

    @property
    def total_fills(self) -> int:
        return len(self._fills)

    def summary(self) -> dict:
        """Get a summary of the paper trading state."""
        positions = [p for p in self._positions.values() if p.quantity > 0]
        return {
            "balance_cents": self._balance_cents,
            "balance_dollars": self._balance_cents / 100.0,
            "initial_balance_dollars": self._initial_balance_cents / 100.0,
            "total_pnl_dollars": self.total_pnl_dollars,
            "open_positions": len(positions),
            "open_orders": self.open_order_count,
            "total_fills": self.total_fills,
            "total_orders": len(self._orders),
        }
