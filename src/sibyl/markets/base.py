"""
Market abstraction layer for prediction market trading.

Defines the MarketClient ABC and core dataclasses used across all market
implementations (Kalshi, Polymarket, paper trading). All monetary values
are stored in cents to avoid floating-point rounding.

Kalshi contract pricing:
    - Price range: 1-99 cents (1¢ = 1% implied probability)
    - Buy YES at X¢ = pay X¢, receive 100¢ if event occurs
    - Buy NO at X¢ = pay X¢, receive 100¢ if event doesn't occur
    - YES bid at X = NO ask at (100-X), and vice versa
    - Edge = model_prob_cents - contract_price_cents

Usage:
    from sibyl.markets.base import MarketClient, Order, Side, OrderStatus

    class KalshiClient(MarketClient):
        async def place_order(self, order: Order) -> Order:
            ...
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from sibyl.markets.instruments import (
        FutureInstrument,
        Instrument,
        PerpInstrument,
    )

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class Side(StrEnum):
    """Order side.

    Prediction markets: YES = event happens, NO = event doesn't happen.
    Equities/spot: BUY = purchase asset, SELL = sell asset.
    """

    YES = "yes"
    NO = "no"
    BUY = "buy"
    SELL = "sell"


class OrderType(StrEnum):
    """Order type. Kalshi supports limit orders only (no market orders)."""

    LIMIT = "limit"


class OrderStatus(StrEnum):
    """Lifecycle of an order on the exchange."""

    PENDING = "pending"  # Submitted, not yet on book
    OPEN = "open"  # Resting on order book
    PARTIAL = "partial"  # Partially filled
    FILLED = "filled"  # Fully filled
    CANCELLED = "cancelled"  # Cancelled by user or system
    REJECTED = "rejected"  # Rejected by exchange


class ContractType(StrEnum):
    """Types of prediction market contracts and tradeable assets."""

    SPREAD = "spread"
    MONEYLINE = "moneyline"
    TOTAL = "total"
    PLAYER_PROP = "player_prop"
    FUTURES = "futures"
    CUSTOM = "custom"
    EQUITY = "equity"
    ETF = "etf"
    EQUITY_OPTION = "equity_option"


# ---------------------------------------------------------------------------
# Core dataclasses — all prices in cents (1-99)
# ---------------------------------------------------------------------------


@dataclass
class Order:
    """A single order on a prediction market.

    Prices are in cents (1-99). Quantity is number of contracts.
    cost = price_cents * quantity (in cents).
    """

    order_id: str
    contract_id: str
    side: Side
    price_cents: int  # 1-99, limit price
    quantity: int  # Number of contracts
    order_type: OrderType = OrderType.LIMIT
    status: OrderStatus = OrderStatus.PENDING
    filled_quantity: int = 0
    avg_fill_price_cents: int = 0
    fee_cents: int = 0  # Cumulative exchange fee across this order's fills
    strategy: str = ""  # Which strategy placed this order
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    exchange_order_id: str = ""  # Exchange-assigned ID

    @property
    def remaining_quantity(self) -> int:
        return self.quantity - self.filled_quantity

    @property
    def is_active(self) -> bool:
        return self.status in (OrderStatus.OPEN, OrderStatus.PARTIAL, OrderStatus.PENDING)

    @property
    def cost_cents(self) -> int:
        """Total cost if fully filled at limit price."""
        return self.price_cents * self.quantity

    @property
    def cost_dollars(self) -> float:
        """Total cost in dollars (display only)."""
        return self.cost_cents / 100.0

    def __post_init__(self):
        if self.side in (Side.BUY, Side.SELL):
            # Equity orders: price_cents is share price in cents (no upper bound)
            if self.price_cents < 1:
                raise ValueError(f"price_cents must be >= 1, got {self.price_cents}")
        else:
            # Prediction market orders: price_cents is probability in 1-99
            if not 1 <= self.price_cents <= 99:
                raise ValueError(f"price_cents must be 1-99, got {self.price_cents}")
        if self.quantity < 1:
            raise ValueError(f"quantity must be >= 1, got {self.quantity}")


@dataclass
class Fill:
    """An executed trade (immutable record of a fill)."""

    fill_id: str
    order_id: str
    contract_id: str
    side: Side
    price_cents: int  # Execution price
    quantity: int  # Filled quantity
    fee_cents: int = 0  # Exchange fee
    executed_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def net_cost_cents(self) -> int:
        """Cost including fees."""
        return self.price_cents * self.quantity + self.fee_cents


@dataclass
class Position:
    """An open position in a contract.

    Tracks average entry price and unrealized P&L based on current market.

    The ``multiplier`` field scales (price - entry) when computing P&L. Defaults
    to 1, which is correct for prediction-market and equity positions where one
    point of price movement equals one unit of quote currency. For futures, set
    multiplier to the contract point value (e.g. ES = 50 because $50/index point).
    """

    contract_id: str
    side: Side
    quantity: int
    avg_entry_cents: int  # Volume-weighted average entry price
    market_id: str = ""
    domain: str = ""  # Domain that owns this position (e.g., "nfl", "crypto")
    # Asset class — used by Festina's portfolio gates and downstream OCaml-DX
    # consumers (Greeks library, deep hedger). Default "" so tests + legacy
    # callsites that don't care still construct cleanly. Per-exchange parsers
    # set the appropriate value: Alpaca → us_equity/us_option/crypto,
    # Public → us_equity, Kraken → crypto, Kalshi/Polymarket → prediction_market,
    # IBKR → us_equity/us_option/crypto_futures via sec_type+exchange.
    asset_class: str = ""
    multiplier: int = 1  # Contract point-value multiplier (1 for spot/prediction; ES=50, ZN=10)
    # Current per-unit mark (mid/last) in cents, when the broker's positions API
    # returns it (e.g. Alpaca current_price). None when unavailable — the
    # positions reconciler then leaves the ledger row unmarked rather than
    # fabricating a value (dashboard audit C1).
    current_price_cents: int | None = None

    @property
    def cost_basis_cents(self) -> int:
        """Total cost basis."""
        return self.avg_entry_cents * self.quantity

    def unrealized_pnl_cents(self, current_price_cents: int) -> int:
        """Unrealized P&L in cents given current market price.

        For YES positions: profit when price rises above entry.
        For NO positions: profit when price falls below entry (i.e., NO price rises).
        For BUY positions: profit when price rises above entry.
        For SELL (short) positions: profit when price falls below entry.

        The price delta is scaled by ``self.multiplier`` so futures positions
        with non-unit point values compute correct P&L. With the default
        multiplier=1, behavior is bit-identical to the prior formula.
        """
        if self.side == Side.BUY:
            delta = current_price_cents - self.avg_entry_cents
        elif self.side == Side.YES:
            delta = current_price_cents - self.avg_entry_cents
        elif self.side == Side.SELL:
            delta = self.avg_entry_cents - current_price_cents
        else:
            # NO position: entry is NO price paid, current is YES market price
            # P&L = (current_NO - entry_NO) * qty = ((100 - YES_current) - entry) * qty
            delta = (100 - current_price_cents) - self.avg_entry_cents
        return delta * self.quantity * self.multiplier

    def update_from_fill(self, fill: Fill) -> None:
        """Update position from a new fill (same side adds, opposite closes)."""
        if fill.side == self.side:
            # Adding to position — update average entry
            total_cost = self.avg_entry_cents * self.quantity + fill.price_cents * fill.quantity
            self.quantity += fill.quantity
            self.avg_entry_cents = total_cost // self.quantity
        else:
            # Reducing position
            self.quantity -= fill.quantity
            if self.quantity < 0:
                # Flipped sides — reset
                self.side = fill.side
                self.quantity = abs(self.quantity)
                self.avg_entry_cents = fill.price_cents


@dataclass(frozen=True)
class DroppedPosition:
    """A holding the broker listed that the ``int``-quantity parse could not represent.

    ``Position.quantity`` is an ``int``, so a client drops a holding below one
    whole unit (Public's ``0.9`` share, Alpaca's ``0.5`` rounding to 0). The broker
    still HOLDS it: a caller that judges what the broker no longer holds must count
    a dropped holding as held (#2508). ``raw_quantity`` is the broker's own value.
    """

    contract_id: str
    side: Side
    raw_quantity: str
    reason: str = "sub_share"


@dataclass(frozen=True)
class BrokerHolding:
    """One holding as the broker itself reports it, before the ``int``-quantity parse
    (#2509 round 3): what the doctor's positions_vs_broker identity sums.

    ``raw_quantity`` is the broker's own quantity, ``kept_quantity`` the ``int`` the
    parse kept (0 when it dropped the holding), and ``market_value_cents`` the broker's
    own value of it IN THE BROKER'S OWN SIGN (an Alpaca short's is negative), never
    re-signed by the parse; None when the broker reported none that parses. ``side`` is
    the parse's.
    """

    contract_id: str
    side: Side
    raw_quantity: str
    kept_quantity: int
    market_value_cents: int | None


@dataclass(frozen=True)
class PositionsSnapshot:
    """ONE positions read: what parsed, what the parse dropped, and how many the broker listed.

    ``raw_count`` is the length of the broker's own list, counted before the parse.
    Every listed entry is parsed, dropped, or ``flat``: listed at quantity 0, which
    is not a holding (only ``0 < |qty| < 1`` is a dropped sub-share). A parse path
    that skipped one without saying so fails here, at construction, rather than
    letting the holding look absent at the broker (#2508).

    ``holdings`` is every holding the broker listed (kept and dropped, never flat) as it
    reported it (:class:`BrokerHolding`), or empty when the client reports none: never a
    part of them, which would make the broker's own sum a wrong number (#2509 round 3).
    """

    positions: tuple[Position, ...]
    dropped: tuple[DroppedPosition, ...]
    raw_count: int
    flat: tuple[str, ...] = ()
    holdings: tuple[BrokerHolding, ...] = ()

    def __post_init__(self) -> None:
        if self.raw_count != len(self.positions) + len(self.dropped) + len(self.flat):
            raise ValueError(
                f"positions snapshot lost holdings: the broker listed {self.raw_count}, "
                f"parsed {len(self.positions)} + dropped {len(self.dropped)} "
                f"+ flat {len(self.flat)}"
            )
        if self.holdings and len(self.holdings) != len(self.positions) + len(self.dropped):
            raise ValueError(
                f"positions snapshot holdings cover {len(self.holdings)} of the "
                f"{len(self.positions) + len(self.dropped)} holdings it lists"
            )


@dataclass
class OrderBookLevel:
    """A single price level in the order book."""

    price_cents: int
    quantity: int


@dataclass
class OrderBook:
    """Order book snapshot for a contract.

    yes_bids: Sorted descending by price (best bid first).
    yes_asks: Sorted ascending by price (best ask first).

    On Kalshi, YES bid at X = NO ask at (100-X).
    """

    contract_id: str
    yes_bids: list[OrderBookLevel] = field(default_factory=list)
    yes_asks: list[OrderBookLevel] = field(default_factory=list)
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def best_bid_cents(self) -> int | None:
        """Best YES bid price."""
        return self.yes_bids[0].price_cents if self.yes_bids else None

    @property
    def best_ask_cents(self) -> int | None:
        """Best YES ask price."""
        return self.yes_asks[0].price_cents if self.yes_asks else None

    @property
    def mid_price_cents(self) -> float | None:
        """Midpoint between best bid and ask."""
        if self.best_bid_cents is not None and self.best_ask_cents is not None:
            return (self.best_bid_cents + self.best_ask_cents) / 2.0
        return None

    @property
    def spread_cents(self) -> int | None:
        """Bid-ask spread in cents."""
        if self.best_bid_cents is not None and self.best_ask_cents is not None:
            return self.best_ask_cents - self.best_bid_cents
        return None

    @property
    def is_crossed(self) -> bool:
        """True if bid >= ask (should trigger immediate fill)."""
        if self.best_bid_cents is not None and self.best_ask_cents is not None:
            return self.best_bid_cents >= self.best_ask_cents
        return False


@dataclass
class Contract:
    """A tradeable contract — prediction market or equity.

    For prediction markets: contract_id is the exchange-assigned ID (e.g., KXBTC-...).
    For equities: contract_id is the ticker symbol (e.g., AAPL).
    """

    contract_id: str
    event_id: str
    title: str
    contract_type: ContractType
    domain: str = ""  # Domain this contract belongs to (e.g., "nfl", "crypto", "equities")
    asset_class: str = "prediction_market"  # "prediction_market", "equity", "etf"
    strike: float | None = None  # For spreads/totals
    expiry: datetime | None = None
    # None: the venue did not send a readable value (Kalshi parse_contract, #2473). A
    # reader that uses these must treat None as unknown, never as 0.
    last_price_cents: int | None = 0
    volume: int | None = 0
    open_interest: int | None = 0
    is_active: bool = True
    # Scalar-bracket geometry (Kalshi crypto/economics scalar markets). For a
    # "between" bracket the contract resolves YES iff floor_strike <= settle <=
    # cap_strike; "greater" is an open-top tail (>= floor_strike, cap None) and
    # "less" an open-bottom tail (<= cap_strike, floor None). Optional + None so
    # threshold/binary contracts and legacy callers are unaffected.
    strike_type: str | None = None  # "greater" | "less" | "between" | "custom"
    floor_strike: float | None = None
    cap_strike: float | None = None
    result: str | None = None  # settled outcome on a finalized market: "yes"|"no"|""


@dataclass
class MarketData:
    """Real-time market data snapshot for a contract."""

    contract_id: str
    last_price_cents: int
    yes_bid_cents: int
    yes_ask_cents: int
    volume_24h: int
    open_interest: int
    expiration: datetime | None = None
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
    #: Whether `yes_bid_cents`/`yes_ask_cents` are a REAL venue touch.
    #:
    #: They always carry a value: a paper book falls back to a synthetic
    #: `mid ± half_spread` when no fresh quote is installed. Without this flag a
    #: consumer cannot tell the two apart, and one that records the touch as
    #: provenance would stamp invented numbers into columns whose whole contract
    #: is "this decision priced against a real market".
    #:
    #: Tri-state, and the `None` is load-bearing. `MarketData` is built in ten
    #: places — the paper book and nine exchange adapters — and only the paper
    #: book has any notion of quote freshness to report. A `False` default would
    #: put the words "synthetic, stale" in the mouth of an adapter that never
    #: spoke: a real venue quote from a real client would be recorded as invented.
    #: `None` means "this producer asserts nothing", which a consumer must treat
    #: as un-provenanced (it is still not a real-touch claim) but must not report
    #: as a positive finding of staleness.
    quote_fresh: bool | None = None
    #: When that touch was observed — from the SAME snapshot as the prices, so a
    #: later re-read cannot splice a fresh timestamp onto stale cents.
    quote_observed_at: datetime | None = None

    @property
    def mid_cents(self) -> float:
        return (self.yes_bid_cents + self.yes_ask_cents) / 2.0

    @property
    def spread_cents(self) -> int:
        return self.yes_ask_cents - self.yes_bid_cents

    @property
    def implied_prob(self) -> float:
        """Implied probability from midpoint (0.0 to 1.0)."""
        return self.mid_cents / 100.0


# ---------------------------------------------------------------------------
# MarketClient ABC
# ---------------------------------------------------------------------------


class MarketClient(ABC):
    """Abstract base class for prediction market exchange clients.

    All implementations (Kalshi, Polymarket, paper) must implement these
    methods. Strategies code against this interface, never against a specific
    exchange.

    Design principle: if it works with PaperMarketClient, it works live.
    """

    @abstractmethod
    async def place_order(self, order: Order) -> Order:
        """Submit an order to the exchange.

        Returns the order with updated status and exchange_order_id.
        Raises MarketError on failure.
        """

    @abstractmethod
    async def cancel_order(self, order_id: str) -> Order:
        """Cancel a resting order. Returns updated order."""

    @abstractmethod
    async def get_order(self, order_id: str) -> Order:
        """Get current state of an order."""

    @abstractmethod
    async def get_positions(self) -> list[Position]:
        """Get all open positions."""

    @abstractmethod
    async def get_balance_cents(self) -> int:
        """Get account balance in cents."""

    @abstractmethod
    async def get_orderbook(self, contract_id: str) -> OrderBook:
        """Get current order book for a contract."""

    @abstractmethod
    async def get_market_data(self, contract_id: str) -> MarketData:
        """Get latest market data for a contract."""

    @abstractmethod
    async def get_contract(self, contract_id: str) -> Contract:
        """Get contract metadata."""

    @abstractmethod
    async def get_fills(self, order_id: str | None = None) -> list[Fill]:
        """Get fills, optionally filtered by order_id."""

    async def batch_place_orders(self, orders: list[Order]) -> list[Order]:
        """Place multiple orders (default: sequential, override for batch API).

        Kalshi supports batch orders (up to 20 per request).
        """
        results = []
        for order in orders:
            results.append(await self.place_order(order))
        return results

    async def cancel_all_orders(self, contract_id: str | None = None) -> int:
        """Cancel all open orders, optionally filtered by contract.

        Returns count of cancelled orders.
        """
        # Default: get all orders and cancel individually
        # Override for exchanges with bulk cancel API
        cancelled = 0
        # Subclasses should override with exchange-specific bulk cancel
        return cancelled


# ---------------------------------------------------------------------------
# Capability Protocols (Phase 1 of futures expansion, ADR-003)
# ---------------------------------------------------------------------------
#
# Adding methods like ``get_settlement_price`` directly to MarketClient and
# defaulting them to ``raise NotImplementedError`` would pollute the ABC for
# the seven prediction-market clients that will never implement them. The
# alternative — capability flags on the base class — is easy to misuse (a
# True flag with a no-op implementation is a runtime trap).
#
# The cleaner pattern is structural typing via ``runtime_checkable`` Protocols
# (PEP 544): futures-capable clients declare conformance by *implementing the
# methods*, not by inheriting an ABC. Existing clients (KalshiClient,
# PolymarketClient, AlpacaClient, KrakenClient, PaperMarketClient,
# PublicClient, ForecastEx wiring) need zero changes; they simply don't
# satisfy these Protocols and ``isinstance(client, FuturesMarketClient)``
# returns False. Code paths that need futures behavior do an explicit
# isinstance check before calling the methods.
#
# These dataclasses are imported by MarginManager, MarkToMarketSettler, and
# the Phase 2+ multi-venue executor. The IBKR client extension (chunk D.4c)
# is the first implementation.


@dataclass(frozen=True)
class AccountSummary:
    """Snapshot of broker-reported account state — used by MarginManager
    to reconcile its in-memory view against the broker truth."""

    total_equity_cents: int
    available_cents: int
    initial_margin_used_cents: int
    maintenance_margin_used_cents: int
    open_pnl_cents: int
    realized_pnl_today_cents: int
    currency: str = "USD"
    captured_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True)
class FundingRate:
    """Current funding rate snapshot for a perpetual swap."""

    instrument_id: str
    rate: float  # signed; +0.0001 = +1bp paid by longs to shorts
    interval_seconds: int  # typical: 28_800 = 8h on Bybit
    next_funding_at: datetime
    captured_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@runtime_checkable
class LeveragedMarketClient(Protocol):
    """Capability mixin for any venue that supports margin / leverage.

    Conformance is structural (PEP 544). A client implementing all three
    methods automatically satisfies isinstance() checks; no inheritance.
    """

    async def get_account_summary(self) -> AccountSummary: ...

    async def get_margin_requirements(
        self,
        instrument: Instrument,
        quantity: int,
    ) -> int:
        """Return initial margin requirement in cents for the proposed position."""

    async def set_leverage(
        self,
        instrument: Instrument,
        leverage: int,
    ) -> None:
        """Set per-instrument leverage (perp venues only). No-op for futures."""


@runtime_checkable
class FuturesMarketClient(LeveragedMarketClient, Protocol):
    """Capability for venues offering dated futures contracts (CME, CBOT, ICE).

    Composes the LeveragedMarketClient surface with futures-specific
    queries: daily settlement price (for MarkToMarketSettler) and active
    contract enumeration (for RollScheduler back-month resolution and for
    operator dashboards listing tradeable contracts per family).
    """

    async def get_settlement_price(
        self,
        instrument: FutureInstrument,
        settlement_date: date,
    ) -> int | None:
        """Return the official daily settlement price in cents, or None if
        the exchange has not yet published it for that date."""

    async def get_active_contracts(self, root: str) -> list[FutureInstrument]:
        """Enumerate active contracts in a futures family (e.g. all listed
        ES contracts as of today)."""


@runtime_checkable
class PerpetualMarketClient(LeveragedMarketClient, Protocol):
    """Capability for venues offering perpetual swaps (Bybit, Deribit)."""

    async def get_funding_rate(self, instrument: PerpInstrument) -> FundingRate: ...

    async def get_funding_history(
        self,
        instrument: PerpInstrument,
        lookback_hours: int = 168,
    ) -> list[FundingRate]:
        """Return historical funding rate snapshots over the lookback window."""


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class MarketError(Exception):
    """Base exception for market operations."""

    transient: bool = False


class OrderRejectedError(MarketError):
    """Order was rejected by the exchange."""

    transient: bool = False


class InsufficientBalanceError(MarketError):
    """Not enough balance to place order."""

    transient: bool = False


class RateLimitError(MarketError):
    """Rate limit exceeded (Kalshi: 20 orders/sec)."""

    transient: bool = True

    def __init__(self, retry_after_ms: int = 1000):
        self.retry_after_ms = retry_after_ms
        super().__init__(f"Rate limited, retry after {retry_after_ms}ms")


class ContractNotFoundError(MarketError):
    """Contract ID not found on exchange."""

    transient: bool = False


class MarketConnectionError(MarketError):
    """Lost connection to exchange."""

    transient: bool = True


class OrderStateUnknownError(MarketError):
    """The venue may have ACTED on this write, but its outcome could not be read.

    A 2xx whose body we cannot parse, or a timeout, transport failure, 5xx or 409 on the
    write: the order (or cancel) may be live there. Re-sending can duplicate it, so this is
    never retried: the caller keeps the order as possibly live, with the venue's order id
    when the response carried one, and reconciliation decides (#2473 PR-1, P1/F2/F3).
    """

    transient: bool = False

    def __init__(self, message: str, *, exchange_order_id: str | None = None):
        self.exchange_order_id = exchange_order_id
        super().__init__(message)


# Backward-compat alias — deprecated, use MarketConnectionError directly.
ConnectionError = MarketConnectionError  # noqa: A001
