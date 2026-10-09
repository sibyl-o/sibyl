"""
Public.com API response -> Sibyl dataclass converters.

Maps the official SDK's Pydantic models (``public_api_sdk.models``) to Sibyl's
MarketClient dataclasses. This is the only module that understands the SDK's
response format — everything else works with the generic dataclasses from
``sibyl.markets.base``.

Public.com conventions:
    - Prices in dollars (``Decimal``, e.g. ``Decimal("150.25")``)
    - Quantities as ``Decimal`` (supports fractional shares)
    - Order status: NEW, PARTIALLY_FILLED, FILLED, CANCELLED, etc.
    - Sides: BUY / SELL (``OrderSide`` enum)
    - Order types: MARKET, LIMIT, STOP, STOP_LIMIT

All monetary values are converted to cents internally.
"""

# mypy: disable-error-code="call-arg"
# SDK (publicdotcom-py) constructor signatures differ from type stubs.
from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from uuid import uuid4

from public_api_sdk.models.instrument_type import InstrumentType as SdkInstrumentType
from public_api_sdk.models.order import (
    EquityMarketSession as SdkEquityMarketSession,
)
from public_api_sdk.models.order import (
    Order as SdkOrder,
)
from public_api_sdk.models.order import (
    OrderExpirationRequest,
    OrderInstrument,
    OrderRequest,
    TimeInForce,
)
from public_api_sdk.models.order import (
    OrderSide as SdkOrderSide,
)
from public_api_sdk.models.order import (
    OrderStatus as SdkOrderStatus,
)
from public_api_sdk.models.order import (
    OrderType as SdkOrderType,
)
from public_api_sdk.models.portfolio import PortfolioPosition
from public_api_sdk.models.quote import Quote as SdkQuote

from sibyl.markets.base import (
    Contract,
    ContractType,
    DroppedPosition,
    MarketData,
    Order,
    OrderBook,
    OrderBookLevel,
    OrderStatus,
    OrderType,
    Position,
    PositionsSnapshot,
    Side,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _dollars_to_cents(d: Decimal | str | float | int | None) -> int:
    """Convert a dollar amount to cents.

    Examples:
        _dollars_to_cents(Decimal("150.25")) -> 15025
        _dollars_to_cents("150.25") -> 15025
        _dollars_to_cents(None) -> 0
    """
    if d is None:
        return 0
    try:
        dec = Decimal(str(d))
        return int((dec * 100).to_integral_value(rounding=ROUND_HALF_UP))
    except Exception:
        return 0


def _cents_to_decimal(cents: int) -> Decimal:
    """Convert cents to a dollar Decimal.

    Examples:
        _cents_to_decimal(15025) -> Decimal("150.25")
    """
    return Decimal(cents) / Decimal(100)


# ---------------------------------------------------------------------------
# Status mapping
# ---------------------------------------------------------------------------

_PUBLIC_STATUS_MAP: dict[SdkOrderStatus, OrderStatus] = {
    SdkOrderStatus.NEW: OrderStatus.PENDING,
    SdkOrderStatus.PARTIALLY_FILLED: OrderStatus.PARTIAL,
    SdkOrderStatus.FILLED: OrderStatus.FILLED,
    SdkOrderStatus.CANCELLED: OrderStatus.CANCELLED,
    SdkOrderStatus.QUEUED_CANCELLED: OrderStatus.CANCELLED,
    SdkOrderStatus.REJECTED: OrderStatus.REJECTED,
    SdkOrderStatus.PENDING_REPLACE: OrderStatus.OPEN,
    SdkOrderStatus.PENDING_CANCEL: OrderStatus.OPEN,
    SdkOrderStatus.EXPIRED: OrderStatus.CANCELLED,
    SdkOrderStatus.REPLACED: OrderStatus.CANCELLED,
    SdkOrderStatus.UNKNOWN: OrderStatus.PENDING,
}


def _map_status(sdk_status: SdkOrderStatus) -> OrderStatus:
    """Map Public.com order status to Sibyl order status."""
    return _PUBLIC_STATUS_MAP.get(sdk_status, OrderStatus.PENDING)


# ---------------------------------------------------------------------------
# Side mapping
# ---------------------------------------------------------------------------

_SIDE_TO_SDK: dict[Side, SdkOrderSide] = {
    Side.BUY: SdkOrderSide.BUY,
    Side.YES: SdkOrderSide.BUY,
    Side.SELL: SdkOrderSide.SELL,
    Side.NO: SdkOrderSide.SELL,
}

_SDK_SIDE_TO_SIBYL: dict[SdkOrderSide, Side] = {
    SdkOrderSide.BUY: Side.BUY,
    SdkOrderSide.SELL: Side.SELL,
}


def _side_to_sdk(side: Side) -> SdkOrderSide:
    """Convert Sibyl side to SDK OrderSide."""
    return _SIDE_TO_SDK[side]


def _sdk_side_to_sibyl(sdk_side: SdkOrderSide) -> Side:
    """Convert SDK OrderSide to Sibyl side."""
    return _SDK_SIDE_TO_SIBYL.get(sdk_side, Side.BUY)


# ---------------------------------------------------------------------------
# Instrument type mapping
# ---------------------------------------------------------------------------

_SDK_TYPE_TO_CONTRACT: dict[SdkInstrumentType, ContractType] = {
    SdkInstrumentType.EQUITY: ContractType.EQUITY,
    SdkInstrumentType.OPTION: ContractType.EQUITY_OPTION,
    SdkInstrumentType.INDEX: ContractType.EQUITY,
    SdkInstrumentType.CRYPTO: ContractType.CUSTOM,
    SdkInstrumentType.BOND: ContractType.CUSTOM,
    SdkInstrumentType.TREASURY: ContractType.CUSTOM,
    SdkInstrumentType.ALT: ContractType.CUSTOM,
}


# ---------------------------------------------------------------------------
# SDK -> Sibyl converters
# ---------------------------------------------------------------------------


def sdk_order_to_sibyl(sdk_order: SdkOrder, strategy: str = "") -> Order:
    """Convert a Public.com SDK Order to a Sibyl Order.

    Args:
        sdk_order: The SDK Order model from ``get_order()`` or portfolio.
        strategy: Optional strategy tag for the order.

    Returns:
        Sibyl Order with prices in cents.
    """
    # Price: use limit_price if available, else average_price, else 0
    price_dec = sdk_order.limit_price or sdk_order.average_price or Decimal(0)
    price_cents = _dollars_to_cents(price_dec)
    # Equity prices can exceed 99 cents — only clamp to >= 1
    if price_cents < 1:
        price_cents = 1

    # Notional orders may have quantity=None until fill; clamp to 1 to
    # satisfy Order.__post_init__ (quantity >= 1) and log the anomaly.
    quantity = int(sdk_order.quantity or 0)
    if quantity < 1:
        logger.warning(
            "SDK order %s has quantity=%s; clamping to 1",
            sdk_order.order_id,
            sdk_order.quantity,
        )
        quantity = 1

    filled_qty = int(sdk_order.filled_quantity or 0)
    avg_fill = _dollars_to_cents(sdk_order.average_price)

    created = sdk_order.created_at or datetime.now(UTC)
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)

    return Order(
        order_id=sdk_order.order_id,
        contract_id=sdk_order.instrument.symbol,
        side=_sdk_side_to_sibyl(sdk_order.side),
        price_cents=price_cents,
        quantity=quantity,
        order_type=OrderType.LIMIT,
        status=_map_status(sdk_order.status),
        filled_quantity=filled_qty,
        avg_fill_price_cents=avg_fill,
        strategy=strategy,
        created_at=created,
        updated_at=datetime.now(UTC),
        exchange_order_id=sdk_order.order_id,
    )


def sdk_position_to_sibyl(pos: PortfolioPosition) -> Position | None:
    """Convert a Public.com portfolio position to a Sibyl Position.

    Returns None for fractional positions (|qty| < 1) that can't be
    represented in the MarketClient ABC's ``int`` quantity.
    Whole-share short positions (negative quantities) are returned
    with Side.SELL.
    """
    qty_dec = pos.quantity
    qty_int = int(abs(qty_dec))

    # Filter fractional positions (|qty| < 1) — both long and short
    if qty_int < 1:
        return None

    # Use unit_cost from cost_basis if available
    avg_entry_cents = 0
    if pos.cost_basis and pos.cost_basis.unit_cost is not None:
        avg_entry_cents = _dollars_to_cents(pos.cost_basis.unit_cost)

    side = Side.SELL if qty_dec < 0 else Side.BUY

    # Current per-share mark for PublicReconciler MTM (dashboard audit C1
    # follow-up). pos.last_price is a SDK ``Price`` wrapper, NOT a Decimal — the
    # actual per-share value is the nested ``.last_price``. (#611 used the wrapper
    # directly → _dollars_to_cents failed → a false 0 mark; the test skips without
    # the SDK so it wasn't caught.) None-safe — a missing price leaves the ledger
    # row unmarked rather than fabricating a value.
    _last = getattr(pos.last_price, "last_price", None) if pos.last_price is not None else None
    current_price_cents = _dollars_to_cents(_last) if _last is not None else None

    return Position(
        contract_id=pos.instrument.symbol,
        side=side,
        quantity=qty_int,
        avg_entry_cents=avg_entry_cents,
        domain="equities",
        asset_class="us_equity",
        current_price_cents=current_price_cents,
    )


def sdk_positions_snapshot(sdk_positions: Sequence[PortfolioPosition]) -> PositionsSnapshot:
    """A portfolio's positions through :func:`sdk_position_to_sibyl`, with what it dropped.

    A sub-share holding (0 < |qty| < 1) is not a ``Position``, but Public holds it, so
    it is returned in ``dropped`` with its own quantity (#2508: the positions
    reconciler must not read a dropped holding as absent at the broker). A position
    listed at quantity 0 is not a holding: its symbol is in ``flat``.
    """
    positions: list[Position] = []
    dropped: list[DroppedPosition] = []
    flat: list[str] = []
    for pos in sdk_positions:
        if pos.quantity == 0:
            flat.append(pos.instrument.symbol)
            continue
        sibyl_pos = sdk_position_to_sibyl(pos)
        if sibyl_pos is not None:
            positions.append(sibyl_pos)
            continue
        dropped.append(
            DroppedPosition(
                contract_id=pos.instrument.symbol,
                side=Side.SELL if pos.quantity < 0 else Side.BUY,
                raw_quantity=str(pos.quantity),
            )
        )
    return PositionsSnapshot(
        positions=tuple(positions),
        dropped=tuple(dropped),
        raw_count=len(sdk_positions),
        flat=tuple(flat),
    )


def sdk_quote_to_orderbook(quote: SdkQuote, contract_id: str) -> OrderBook:
    """Convert a Public.com Quote to a single-level Sibyl OrderBook."""
    bids: list[OrderBookLevel] = []
    asks: list[OrderBookLevel] = []

    if quote.bid is not None:
        bids.append(
            OrderBookLevel(
                price_cents=_dollars_to_cents(quote.bid),
                quantity=quote.bid_size or 0,
            )
        )
    if quote.ask is not None:
        asks.append(
            OrderBookLevel(
                price_cents=_dollars_to_cents(quote.ask),
                quantity=quote.ask_size or 0,
            )
        )

    return OrderBook(
        contract_id=contract_id,
        yes_bids=bids,
        yes_asks=asks,
    )


def sdk_quote_to_market_data(quote: SdkQuote, contract_id: str) -> MarketData:
    """Convert a Public.com Quote to Sibyl MarketData."""
    return MarketData(
        contract_id=contract_id,
        last_price_cents=_dollars_to_cents(quote.last),
        yes_bid_cents=_dollars_to_cents(quote.bid),
        yes_ask_cents=_dollars_to_cents(quote.ask),
        volume_24h=quote.volume or 0,
        open_interest=quote.open_interest or 0,
    )


def build_order_request(
    order: Order,
    *,
    extended_hours: bool = False,
) -> OrderRequest:
    """Build a Public.com SDK OrderRequest from a Sibyl Order.

    Generates a UUID4 for the SDK's required order_id field (which serves
    as a deduplication key). The Sibyl order's ``order_id`` is separate.

    Args:
        order: Sibyl Order to convert.
        extended_hours: If True, place order in EXTENDED session (pre-market
            4:00 AM and after-hours until 8:00 PM ET). Default is CORE
            (regular hours 9:30 AM - 4:00 PM ET).
    """
    sdk_order_id = str(uuid4())

    session = SdkEquityMarketSession.EXTENDED if extended_hours else SdkEquityMarketSession.CORE

    return OrderRequest(
        order_id=sdk_order_id,
        instrument=OrderInstrument(
            symbol=order.contract_id,
            type=SdkInstrumentType.EQUITY,
        ),
        order_side=_side_to_sdk(order.side),
        order_type=SdkOrderType.LIMIT,
        expiration=OrderExpirationRequest(
            time_in_force=TimeInForce.DAY,
        ),
        quantity=Decimal(order.quantity),
        limit_price=_cents_to_decimal(order.price_cents),
        equity_market_session=session,
    )


def sdk_instrument_to_contract(symbol: str, instrument_type: SdkInstrumentType) -> Contract:
    """Build a Sibyl Contract from instrument metadata."""
    contract_type = _SDK_TYPE_TO_CONTRACT.get(instrument_type, ContractType.CUSTOM)
    asset_class = "equity"
    if instrument_type == SdkInstrumentType.OPTION:
        asset_class = "option"
    elif instrument_type == SdkInstrumentType.CRYPTO:
        asset_class = "crypto"
    elif instrument_type in (SdkInstrumentType.BOND, SdkInstrumentType.TREASURY):
        asset_class = "fixed_income"

    return Contract(
        contract_id=symbol,
        event_id=symbol,
        title=symbol,
        contract_type=contract_type,
        domain="equities",
        asset_class=asset_class,
        is_active=True,
    )
