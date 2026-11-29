"""
Kalshi API response → internal dataclass converters.

Maps Kalshi's JSON field names and conventions to our MarketClient
dataclasses. This is the only module that understands Kalshi's response
format — everything else works with the generic dataclasses from base.py.

Kalshi conventions (since 2026-03-12, when the venue removed every integer cents and
integer count field from REST and WS payloads; #2473):
    - Prices only as ``*_dollars`` strings, up to 6 decimal places
    - Counts only as ``*_fp`` strings, 2 decimal places, fractional allowed
    - Order status: "resting" / "executed" / "canceled"
    - Direction: ``outcome_side`` ("yes"/"no") or ``book_side`` ("bid"/"ask");
      ``side``/``action`` are deprecated
    - Orderbook: ``orderbook_fp.yes_dollars`` / ``no_dollars``, [[price, count], ...]

Usage:
    from sibyl.exchanges.kalshi.schemas import parse_order, parse_fill, parse_orderbook

    order = parse_order(kalshi_json["order"])
    fills = [parse_fill(f) for f in kalshi_json["fills"]]
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import (
    ROUND_CEILING,
    ROUND_FLOOR,
    ROUND_HALF_UP,
    Decimal,
    DecimalException,
    InvalidOperation,
)
from typing import Any

from sibyl.markets.base import (
    Contract,
    ContractType,
    Fill,
    MarketData,
    MarketError,
    Order,
    OrderBook,
    OrderBookLevel,
    OrderStatus,
    OrderType,
    Position,
    Side,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Status mapping
# ---------------------------------------------------------------------------

_KALSHI_STATUS_MAP: dict[str, OrderStatus] = {
    "resting": OrderStatus.OPEN,
    "executed": OrderStatus.FILLED,
    "canceled": OrderStatus.CANCELLED,
}


def _parse_status(kalshi_status: str) -> OrderStatus:
    """Map Kalshi order status to our OrderStatus enum."""
    return _KALSHI_STATUS_MAP.get(kalshi_status, OrderStatus.PENDING)


def _parse_timestamp(ts: str | int | None) -> datetime:
    """Parse Kalshi timestamp (ISO 8601 string or unix seconds); unreadable raises."""
    if ts is None:
        return datetime.now(UTC)
    try:
        if isinstance(ts, int):
            return datetime.fromtimestamp(ts, tz=UTC)
        if isinstance(ts, str):
            # Kalshi uses ISO 8601: "2024-01-01T00:00:00Z"
            return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, OverflowError, OSError) as exc:
        raise KalshiPayloadError(f"unreadable timestamp {ts!r}") from exc
    return datetime.now(UTC)


# ---------------------------------------------------------------------------
# Fixed-point fields: the only price and count encoding the venue sends
# ---------------------------------------------------------------------------
#
# PRICES. ``*_dollars`` -> whole cents by Decimal arithmetic, ROUND_HALF_UP. The float
# expression this replaces, int(float(x) * 100), read "0.29", "0.57" and "0.58" one cent
# LOW. A whole-cent price is exact. A sub-cent price (a market whose
# price_level_structure is finer than a cent) is ROUNDED to the nearest cent, half up:
# never floored. A complement (a NO price as a YES price, 1 - p) is taken in Decimal
# BEFORE rounding, so "0.5650" NO and "0.4350" YES both read 44. ORDER-BOOK levels are the
# one exception: they round CONSERVATIVELY (a YES bid down, a YES ask up), so a sub-cent
# book never reads better than, or crossed against, the venue; whole cents are unchanged
# (book_from_levels). The domain model is
# integer-cent; carrying centicents would be a model change, not this parser's. A fee is
# a cost, so it rounds UP (ROUND_CEILING): a sub-cent fee is never dropped to 0.
#
# COUNTS. The domain model is integer-quantity, and stays so here.
# - Market-wide counts (book depth, volume, open interest, touch sizes) FLOOR to whole
#   contracts: fractional counts are normal there ("1918.24"), and flooring never
#   overstates liquidity. A book level under one whole contract keeps its PRICE in the
#   touch (it is the venue's best price: Market.yes_bid_dollars counts it) with quantity
#   0, the whole contracts it offers; sizing must read the quantity.
# - Our own counts (order sizes, fills, positions) must be WHOLE and, except a signed
#   position, non-negative. The venue DOCUMENTS fractional counts ("Even if you are not
#   placing fractional orders, you will encounter fractional values elsewhere in the API
#   (for example, fills)", getting_started/fixed_point_migration.md), so a fraction is
#   venue-normal, not unexplained. It RAISES because sibyl's quantity model is integer:
#   a known limit, tracked for the quantity-model widening (#2473), to fix before any live
#   step.
#
# MISSING FIELDS RAISE where the payload is the object's identity (an order, a fill, a
# position, a book, a market's prices): a defaulted 0, 50 or [] is indistinguishable from
# a real one downstream (it fed VPIN, the liquidity filters and the positions ledger). A
# field a consumer may never read is None instead: the listing's counts, and the
# contract's last price and counts (settle readers read only ``result``).


class KalshiPayloadError(MarketError, ValueError):
    """A Kalshi payload lacks a field the current API requires, or carries one we cannot read.

    A MarketError, so every exchange-error handler isolates it per call (live_trader's
    per-contract handler, trade_executor's per-order cancel, the kill-switch escalation),
    and a ValueError for callers that catch bad values.
    """


_CENTS_PER_DOLLAR = Decimal(100)
_WHOLE = Decimal(1)
# The largest magnitude a venue fixed-point value may have: below 1e16. No price, fee or
# count comes near it, and past it the arithmetic stops being safe: "1e999999" made
# int() run for over 20 s and fee * 100 raise a bare decimal.Overflow (#2473 PR-1, F4).
_MAX_ADJUSTED_EXPONENT = 15


def _fixed_point(raw: object, *, field: str) -> Decimal:
    """A venue fixed-point string as a finite Decimal below 1e16; anything else raises."""
    if not isinstance(raw, str) or not raw.strip():
        raise KalshiPayloadError(f"{field}: expected a fixed-point string, got {raw!r}")
    try:
        value = Decimal(raw.strip())
    except InvalidOperation as exc:
        raise KalshiPayloadError(f"{field}: not a number: {raw!r}") from exc
    if not value.is_finite():
        raise KalshiPayloadError(f"{field}: not finite: {raw!r}")
    if value.adjusted() > _MAX_ADJUSTED_EXPONENT:
        raise KalshiPayloadError(f"{field}: magnitude out of range: {raw!r}")
    return value


def _quantize_cents(dollars: Decimal, *, field: str, rounding: str) -> int:
    try:
        return int((dollars * _CENTS_PER_DOLLAR).quantize(_WHOLE, rounding=rounding))
    except DecimalException as exc:
        raise KalshiPayloadError(f"{field}: cannot be read as cents: {dollars!r}") from exc


def dollars_to_cents(raw: object, *, field: str, rounding: str = ROUND_HALF_UP) -> int:
    """A ``*_dollars`` PRICE in [0, 1] -> whole cents, rounded by ``rounding`` (half up)."""
    return _quantize_cents(price_dollars(raw, field=field), field=field, rounding=rounding)


def _fee_cents(raw: object, *, field: str) -> int:
    """A fee in dollars (up to 6 dp) -> whole cents, rounded UP; non-negative, no upper
    bound: a fill's fee can exceed $1, so the price range does not apply."""
    fee = _fixed_point(raw, field=field)
    if fee < 0:
        raise KalshiPayloadError(f"{field}: a fee cannot be negative: {raw!r}")
    return _quantize_cents(fee, field=field, rounding=ROUND_CEILING)


def price_dollars(raw: object, *, field: str) -> Decimal:
    """A ``*_dollars`` price as an exact Decimal in [0, 1]; anything else raises.

    For a price that may still be complemented (a NO price read as a YES price): take
    ``1 - p`` on this, then round once with :func:`_cents`.
    """
    price = _fixed_point(raw, field=field)
    if not 0 <= price <= 1:
        raise KalshiPayloadError(f"{field}: a price outside [0, 1] dollars: {raw!r}")
    return price


def fp_count(raw: object, *, field: str) -> Decimal:
    """A ``*_fp`` count string as an exact (possibly fractional, possibly signed) Decimal."""
    return _fixed_point(raw, field=field)


def market_count(raw: object, *, field: str) -> int:
    """A market-wide count (depth, volume, open interest) FLOORED to whole contracts."""
    value = fp_count(raw, field=field)
    if value < 0:
        raise KalshiPayloadError(f"{field}: a market-wide count cannot be negative: {raw!r}")
    return int(value.to_integral_value(rounding=ROUND_FLOOR))


def whole_count(raw: object, *, field: str, signed: bool = False) -> int:
    """One of OUR counts: whole contracts, and non-negative unless ``signed``, or it raises.

    ``signed`` is for a position (negative means NO contracts). A fraction is
    venue-normal but the quantity model is integer: see the COUNTS policy above.
    """
    value = fp_count(raw, field=field)
    if value != value.to_integral_value():
        raise KalshiPayloadError(
            f"{field}: {raw!r} is a fractional count; the venue documents fractional counts "
            "but sibyl's quantity model is whole-contract (#2473 known limit)"
        )
    if value < 0 and not signed:
        raise KalshiPayloadError(
            f"{field}: a count of our own contracts cannot be negative: {raw!r}"
        )
    return int(value)


def _required(data: dict, *keys: str, what: str) -> object:
    """The first of ``keys`` present (and not None) in ``data``; raises if none is."""
    for key in keys:
        value = data.get(key)
        if value is not None:
            return value
    raise KalshiPayloadError(f"{what}: none of {list(keys)} in payload (keys: {sorted(data)})")


def market_count_field(data: dict, field: str) -> int:
    """A required market-wide count field, floored (raw venue market JSON)."""
    return market_count(_required(data, field, what=field), field=field)


def _price_field(data: dict, field: str) -> int:
    return dollars_to_cents(_required(data, field, what=field), field=field)


def _optional_count(data: dict, field: str) -> int | None:
    """A market-wide count field, floored, or None when the venue sent no readable one.

    For a field its consumers may never read (the listing's counts, the contract's): a
    raise there would gate a consumer on a value it does not use. None is not 0: a
    consumer that uses the count must treat it as unknown. An unreadable value is logged.
    """
    raw = data.get(field)
    if raw is None:
        return None
    try:
        return market_count(raw, field=field)
    except KalshiPayloadError:
        logger.warning("%s: unreadable %s %r -> None", data.get("ticker", "?"), field, raw)
        return None


def _optional_price(data: dict, field: str) -> int | None:
    """A price field in cents (half up), or None when the venue sent no readable one."""
    raw = data.get(field)
    if raw is None:
        return None
    try:
        return dollars_to_cents(raw, field=field)
    except KalshiPayloadError:
        logger.warning("%s: unreadable %s %r -> None", data.get("ticker", "?"), field, raw)
        return None


def _parse_direction(data: dict, *, what: str) -> Side:
    """The outcome side an order or fill is positioned for.

    ``outcome_side`` first ("yes"/"no"), then ``book_side`` ("bid" is YES, "ask" is NO).
    Both are required by the current spec; when both are present they must agree. Only
    when neither is present does the deprecated ``side`` decide, inverted by a "sell"
    ``action`` (selling YES positions you for NO). A payload with none of the three raises.
    """
    by_outcome = {"yes": Side.YES, "no": Side.NO}.get(str(data.get("outcome_side", "")).lower())
    by_book = {"bid": Side.YES, "ask": Side.NO}.get(str(data.get("book_side", "")).lower())
    if by_outcome is not None and by_book is not None and by_outcome != by_book:
        raise KalshiPayloadError(
            f"{what}: outcome_side {data.get('outcome_side')!r} contradicts "
            f"book_side {data.get('book_side')!r}"
        )
    if by_outcome is not None:
        return by_outcome
    if by_book is not None:
        return by_book
    legacy = {"yes": Side.YES, "no": Side.NO}.get(str(data.get("side", "")).lower())
    if legacy is None:
        raise KalshiPayloadError(f"{what}: no outcome_side, book_side or side in payload")
    if str(data.get("action", "")).lower().startswith("sell"):
        return Side.NO if legacy == Side.YES else Side.YES
    return legacy


# ---------------------------------------------------------------------------
# Order parsing
# ---------------------------------------------------------------------------


def parse_order(data: dict) -> Order:
    """Convert Kalshi order JSON to our Order dataclass.

    Kalshi fields → our fields:
        order_id          → exchange_order_id (and order_id when no client id)
        client_order_id   → order_id if present (our internal ID)
        ticker            → contract_id
        outcome_side / book_side (deprecated: side) → side (YES/NO)
        yes_price_dollars / no_price_dollars → price_cents (the order's own side)
        initial_count_fp  → quantity (whole contracts)
        fill_count_fp     → filled_quantity (whole contracts)
        status            → status (mapped)
        taker_/maker_fill_cost_dollars → avg_fill_price_cents
    """
    exchange_order_id = str(_required(data, "order_id", what="order"))
    our_order_id = data.get("client_order_id") or exchange_order_id

    side = _parse_direction(data, what="order")
    price_cents = _price_field(
        data, "yes_price_dollars" if side == Side.YES else "no_price_dollars"
    )

    quantity = whole_count(
        _required(data, "initial_count_fp", what="order"), field="initial_count_fp"
    )
    filled = whole_count(_required(data, "fill_count_fp", what="order"), field="fill_count_fp")

    status = _parse_status(str(_required(data, "status", what="order")))

    # If partially filled, mark as PARTIAL
    if filled > 0 and status == OrderStatus.OPEN:
        status = OrderStatus.PARTIAL

    # Average fill price: the order's fill cost over its filled contracts, half up.
    avg_fill_price = 0
    if filled > 0:
        cost = fp_count(
            _required(data, "taker_fill_cost_dollars", what="order"),
            field="taker_fill_cost_dollars",
        ) + fp_count(
            _required(data, "maker_fill_cost_dollars", what="order"),
            field="maker_fill_cost_dollars",
        )
        # An average fill price is a price: outside [0, 1] dollars the costs are unreadable.
        avg_dollars = cost / filled
        if not 0 <= avg_dollars <= 1:
            raise KalshiPayloadError(
                f"order: fill cost {cost!r} over {filled} contracts is an average price "
                "outside [0, 1] dollars"
            )
        avg_fill_price = _quantize_cents(
            avg_dollars, field="fill_cost_dollars", rounding=ROUND_HALF_UP
        )

    return Order(
        order_id=our_order_id,
        contract_id=str(_required(data, "ticker", what="order")),
        side=side,
        price_cents=price_cents,
        quantity=quantity,
        order_type=OrderType.LIMIT,
        status=status,
        filled_quantity=filled,
        avg_fill_price_cents=avg_fill_price,
        strategy=data.get("_strategy", ""),  # Not in Kalshi response; set externally
        created_at=_parse_timestamp(data.get("created_time")),
        updated_at=_parse_timestamp(data.get("last_update_time")),
        exchange_order_id=exchange_order_id,
    )


# ---------------------------------------------------------------------------
# Fill parsing
# ---------------------------------------------------------------------------


def parse_fill(data: dict) -> Fill:
    """Convert a Kalshi fill (REST ``Fill`` or the WS ``fill`` msg) to our Fill dataclass.

    The price is the fill's own side: ``yes_price_dollars`` for a YES fill; for a NO fill
    ``no_price_dollars`` (REST), or 1 - ``yes_price_dollars`` (the WS fill carries the YES
    price only). The fee (``fee_cost``, up to 6 dp) rounds UP to a whole cent.
    """
    side = _parse_direction(data, what="fill")
    if side == Side.NO and data.get("no_price_dollars") is not None:
        price = _price_field(data, "no_price_dollars")
    else:
        yes = price_dollars(
            _required(data, "yes_price_dollars", what="fill"), field="yes_price_dollars"
        )
        dollars = yes if side == Side.YES else _WHOLE - yes
        price = _quantize_cents(dollars, field="yes_price_dollars", rounding=ROUND_HALF_UP)

    return Fill(
        fill_id=str(_required(data, "fill_id", "trade_id", what="fill")),
        order_id=str(_required(data, "order_id", what="fill")),
        contract_id=str(_required(data, "ticker", "market_ticker", what="fill")),
        side=side,
        price_cents=price,
        quantity=whole_count(_required(data, "count_fp", what="fill"), field="count_fp"),
        fee_cents=_fee_cents(_required(data, "fee_cost", what="fill"), field="fee_cost"),
        executed_at=_fill_time(data),
    )


def _fill_time(data: dict) -> datetime:
    """REST fills carry ``created_time``; WS fills carry ``ts_ms`` (and deprecated ``ts``)."""
    if data.get("created_time"):
        return _parse_timestamp(data["created_time"])
    ts_ms = data.get("ts_ms")
    if isinstance(ts_ms, int):
        try:
            return datetime.fromtimestamp(ts_ms / 1000, tz=UTC)
        except (ValueError, OverflowError, OSError) as exc:
            raise KalshiPayloadError(f"fill: unreadable ts_ms {ts_ms!r}") from exc
    return _parse_timestamp(data.get("ts"))


# ---------------------------------------------------------------------------
# Position parsing
# ---------------------------------------------------------------------------


def parse_position(data: dict) -> Position:
    """Convert Kalshi position JSON to our Position dataclass.

    Kalshi returns ``position_fp`` ("Negative means NO contracts and positive means YES
    contracts") and ``market_exposure_dollars`` (the cost of the aggregate position). The
    position must be whole contracts; a row with neither field raises.
    """
    ticker = str(_required(data, "ticker", what="position"))
    raw_position = whole_count(
        _required(data, "position_fp", what="position"), field="position_fp", signed=True
    )

    if raw_position >= 0:
        side = Side.YES
        quantity = raw_position
    else:
        side = Side.NO
        quantity = abs(raw_position)

    # Average entry: the position's cost over its contracts, half up.
    exposure = fp_count(
        _required(data, "market_exposure_dollars", what="position"),
        field="market_exposure_dollars",
    )
    avg_entry = (
        int((exposure * _CENTS_PER_DOLLAR / quantity).quantize(_WHOLE, rounding=ROUND_HALF_UP))
        if quantity > 0
        else 0
    )

    return Position(
        contract_id=ticker,
        side=side,
        quantity=quantity,
        avg_entry_cents=avg_entry,
        domain=_infer_domain(ticker),
        asset_class="prediction_market",
    )


# ---------------------------------------------------------------------------
# OrderBook parsing
# ---------------------------------------------------------------------------


#: The book shape the venue removed on 2026-03-12. Seeing it is a payload error, never an
#: empty book (the old parser read it and returned an empty book for every live market).
_REMOVED_BOOK_KEYS = ("orderbook", "yes", "no")


def book_levels(levels: object, *, field: str) -> dict[Decimal, Decimal]:
    """``[[price_dollars, count_fp], ...]`` -> {exact price in dollars: exact count}.

    Prices stay exact here: a NO price becomes a YES ask by a complement that must be taken
    BEFORE rounding (:func:`book_from_levels`). Repeated prices are summed. An empty side
    may arrive as ``[]``, ``null`` or an absent key, and each reads as empty; any other
    non-list raises. The venue's array ORDER is never used: it sends levels ascending
    while the endpoint doc says "best to worst".
    """
    if levels is None:
        return {}
    if not isinstance(levels, list):
        raise KalshiPayloadError(f"{field}: expected a list of levels, got {levels!r}")
    out: dict[Decimal, Decimal] = {}
    for level in levels:
        if not isinstance(level, (list, tuple)) or len(level) != 2:
            raise KalshiPayloadError(f"{field}: a level is [price, count], got {level!r}")
        price = price_dollars(level[0], field=field)
        count = fp_count(level[1], field=field)
        if count < 0:
            raise KalshiPayloadError(f"{field}: negative resting count {level!r}")
        out[price] = out.get(price, Decimal(0)) + count
    return out


def _cents(dollars: Decimal, rounding: str = ROUND_HALF_UP) -> int:
    """Exact dollars -> whole cents (half up unless told otherwise)."""
    return _quantize_cents(dollars, field="price", rounding=rounding)


def book_from_levels(
    contract_id: str,
    yes: dict[Decimal, Decimal],
    no: dict[Decimal, Decimal],
    *,
    no_side_in_yes_price: bool,
) -> OrderBook:
    """YES bids and NO bids -> an OrderBook of YES bids (best first) and YES asks (best first).

    A NO bid is a YES ask. In no-leg pricing (the REST book, and a WS book subscribed with
    ``use_yes_price=false``) a NO bid at q is a YES ask at 1 - q, the complement taken in
    Decimal and THEN rounded; in yes-leg pricing it is already the YES ask price.

    A book level rounds CONSERVATIVELY, never better than the venue (tau's ruling,
    2026-10-03): a YES bid rounds DOWN, a YES ask rounds UP. A sub-cent book can therefore
    never read as crossed, and a 0c ask or a 100c bid cannot appear from rounding.
    Whole-cent levels are unchanged. Fills, costs and the market record keep half up.
    Levels are summed per resulting cent. A level under one whole contract keeps its price
    with quantity 0 (the module's COUNT policy); only a zero count is dropped.
    """
    bids: dict[int, Decimal] = {}
    for price, count in yes.items():
        if count > 0:
            cents = _cents(price, ROUND_FLOOR)
            bids[cents] = bids.get(cents, Decimal(0)) + count
    asks: dict[int, Decimal] = {}
    for price, count in no.items():
        if count > 0:
            cents = _cents(price if no_side_in_yes_price else _WHOLE - price, ROUND_CEILING)
            asks[cents] = asks.get(cents, Decimal(0)) + count
    return OrderBook(
        contract_id=contract_id,
        yes_bids=[
            OrderBookLevel(price_cents=p, quantity=_floor(c))
            for p, c in sorted(bids.items(), reverse=True)
        ],
        yes_asks=[
            OrderBookLevel(price_cents=p, quantity=_floor(c)) for p, c in sorted(asks.items())
        ],
    )


def _floor(count: Decimal) -> int:
    return int(count.to_integral_value(rounding=ROUND_FLOOR))


def parse_orderbook(data: dict, contract_id: str) -> OrderBook:
    """Convert a Kalshi REST orderbook (``GetMarketOrderbookResponse``) to an OrderBook.

    The venue wraps the book in ``orderbook_fp`` with ``yes_dollars`` (YES bids) and
    ``no_dollars`` (NO bids), each ``[[price_dollars, count_fp], ...]``, NO prices in
    no-leg pricing. A body without ``orderbook_fp`` raises. An empty side may be ``[]``,
    ``null`` or absent (no empty-side REST book has been captured, so all three are read
    as empty).
    """
    book = data.get("orderbook_fp")
    if not isinstance(book, dict):
        removed = [k for k in _REMOVED_BOOK_KEYS if k in data]
        raise KalshiPayloadError(
            f"orderbook for {contract_id}: no orderbook_fp object"
            + (f" (carries the removed shape {removed})" if removed else "")
        )
    yes = book_levels(book.get("yes_dollars"), field="orderbook_fp.yes_dollars")
    no = book_levels(book.get("no_dollars"), field="orderbook_fp.no_dollars")
    return book_from_levels(contract_id, yes, no, no_side_in_yes_price=False)


def snapshot_levels(msg: dict) -> tuple[dict[Decimal, Decimal], dict[Decimal, Decimal]]:
    """A WS ``orderbook_snapshot`` msg -> (YES bids, NO bids) as {exact price: exact count}.

    ``yes_dollars_fp`` / ``no_dollars_fp`` are each absent when that side has no offers
    ("This key will not exist if there are no Yes offers"), so an absent side is empty.
    The removed integer shape (``yes`` / ``no``) raises rather than reading as empty.
    """
    removed = [k for k in ("yes", "no") if k in msg]
    if removed:
        raise KalshiPayloadError(f"orderbook_snapshot carries the removed shape {removed}")
    yes = book_levels(msg.get("yes_dollars_fp"), field="yes_dollars_fp")
    no = book_levels(msg.get("no_dollars_fp"), field="no_dollars_fp")
    return yes, no


# ---------------------------------------------------------------------------
# Market data parsing
# ---------------------------------------------------------------------------


def parse_market_data(data: dict) -> MarketData:
    """Convert a Kalshi REST market, or a WS ``ticker`` msg, to our MarketData dataclass.

    Last price: ``last_price_dollars`` (REST) or ``price_dollars`` (WS ticker). Volume:
    ``volume_24h_fp`` (REST), else ``volume_fp`` (the WS ticker carries only the total).
    Open interest: ``open_interest_fp``. Counts floor to whole contracts. A value whose
    every source field is absent raises: a 0 that means "missing" fed VPIN and the
    liquidity filters as a real 0.
    """
    last_key = (
        "last_price_dollars" if data.get("last_price_dollars") is not None else "price_dollars"
    )
    volume_key = "volume_24h_fp" if data.get("volume_24h_fp") is not None else "volume_fp"
    return MarketData(
        contract_id=str(_required(data, "ticker", "market_ticker", what="market")),
        last_price_cents=dollars_to_cents(
            _required(data, "last_price_dollars", "price_dollars", what="market"), field=last_key
        ),
        yes_bid_cents=_price_field(data, "yes_bid_dollars"),
        yes_ask_cents=_price_field(data, "yes_ask_dollars"),
        volume_24h=market_count(
            _required(data, "volume_24h_fp", "volume_fp", what="market"), field=volume_key
        ),
        open_interest=market_count_field(data, "open_interest_fp"),
    )


def parse_ticker_message(msg: dict) -> MarketData:
    """Parse WebSocket ticker message into MarketData."""
    return parse_market_data(msg)


# ---------------------------------------------------------------------------
# Contract parsing
# ---------------------------------------------------------------------------

_CONTRACT_TYPE_MAP = {
    "binary": ContractType.CUSTOM,
    "scalar": ContractType.CUSTOM,
}

_DOMAIN_FROM_TICKER: dict[str, str] = {
    "NFL": "nfl",
    "NBA": "nba",
    "MLB": "mlb",
    "NHL": "nhl",
}


def _infer_domain(ticker: str) -> str:
    """Infer domain from contract ticker prefix."""
    upper = ticker.upper()
    for prefix, domain in _DOMAIN_FROM_TICKER.items():
        if prefix in upper:
            return domain
    return ""  # Unknown domain


def _opt_float(data: dict, key: str) -> float | None:
    """Coerce an optional numeric field (Kalshi strike bounds) to float or None.

    Kalshi returns ``floor_strike``/``cap_strike`` as plain numbers (e.g.
    2060, 2099.99). Open-ended tails carry one bound and ``None`` for the other
    (``greater`` has floor only, ``less`` has cap only).
    """
    v = data.get(key)
    if v is None:
        return None
    try:
        return float(v)
    except (ValueError, TypeError):
        return None


def parse_contract(data: dict) -> Contract:
    """Convert Kalshi market/contract JSON to our Contract dataclass."""
    ticker = data.get("ticker", "")
    status = data.get("status", "active")

    return Contract(
        contract_id=ticker,
        event_id=data.get("event_ticker", ""),
        title=data.get("title", data.get("subtitle", ticker)),
        contract_type=_CONTRACT_TYPE_MAP.get(data.get("market_type", ""), ContractType.CUSTOM),
        domain=_infer_domain(ticker),
        strike=None,
        expiry=(
            _parse_timestamp(data.get("expected_expiration_time"))
            if data.get("expected_expiration_time")
            else None
        ),
        # None when absent or unreadable, never a raise: the settle readers that reach
        # this parse (factory._kalshi_results_detailed, crypto settlement_poller) read
        # only ``result``, and a raise there was swallowed as "pending" (#2473 K4).
        last_price_cents=_optional_price(data, "last_price_dollars"),
        volume=_optional_count(data, "volume_fp"),
        open_interest=_optional_count(data, "open_interest_fp"),
        is_active=status in ("active", "initialized", "open"),
        # Scalar-bracket geometry (previously discarded — root of the crypto
        # bracket mis-spec). strike_type is "greater"/"less"/"between"/"custom".
        strike_type=data.get("strike_type") or None,
        floor_strike=_opt_float(data, "floor_strike"),
        cap_strike=_opt_float(data, "cap_strike"),
        result=data.get("result") or None,
    )


# ---------------------------------------------------------------------------
# Event parsing
# ---------------------------------------------------------------------------


def parse_event(data: dict) -> dict:
    """Convert Kalshi event JSON to a lightweight dict.

    Returns:
        Dict with keys: event_ticker, series_ticker, title, category,
        market_count, status.
    """
    return {
        "event_ticker": data.get("event_ticker", ""),
        "series_ticker": data.get("series_ticker", ""),
        "title": data.get("title", ""),
        "category": data.get("category", ""),
        "market_count": len(data.get("markets", [])),
        "status": data.get("status", ""),
    }


def _listing_count(data: dict, field: str) -> int | None:
    """A listing's count field: :func:`_optional_count`, None when absent or unreadable.

    NOT a raise (tau's ruling, 2026-10-02, #2473). Weather discovery reads only ``ticker``
    from a listing, under one ``except`` per series, so a raise on a count it never reads
    would skip the rest of that series' events, a new failure mode on the weather v3 path
    before look-1.
    """
    return _optional_count(data, field)


def legacy_listing_price_cents(data: dict, field: str) -> Any:
    """LEGACY listing price conversion, kept BYTE-IDENTICAL through weather v3 look-1
    (about 2026-10-31; see #2473). Do not "fix" it before then.

    This is origin/main's conversion before #2473, verbatim: the integer ``field`` first,
    else ``int(float(field_dollars) * 100)``, else 0, never raising. The float expression
    reads "0.29", "0.57" and "0.58" one cent LOW (28, 56, 57); every other parser in this
    module uses :func:`dollars_to_cents` and is exact.

    WHY IT IS KEPT. The weather v3 challenger family takes ``logit(mid_yes)`` as a scored
    input (research/weather_predictor.py:317), and ``mid_yes`` is the quote these fields
    install on the paper book (execution/quote_feed.py, the bracket-scan cache). The family
    was fit on these truncated mids, so changing them mid-look would move a scored input,
    and the switch is a train/serve change. PR-1b (after look-1) routes these three fields
    through dollars_to_cents with a refit/disclosure note for the family. Until then crypto
    listing quotes stay one cent low at those three levels (tau's ruling, 2026-10-02).
    """
    val = data.get(field, 0)
    if val == 0 and f"{field}_dollars" in data:
        try:
            val = int(float(data[f"{field}_dollars"]) * 100)
        except (ValueError, TypeError):
            pass
    return val


def _opt_text(data: dict, field: str) -> str | None:
    """The venue's string value, verbatim; ``None`` when the key is absent or not a string.

    ``""`` stays ``""``: an empty string is something the venue sent, not an absence.
    """
    val = data.get(field)
    return val if isinstance(val, str) else None


def parse_market_listing(
    data: dict, *, with_rules: bool = False, with_custom_strike: bool = False
) -> dict:
    """Convert Kalshi market JSON to a lightweight dict for scanning.

    ``with_custom_strike=True`` adds ``custom_strike``: the venue's own outcome terms for
    a ``custom`` strike (``KXFEDDECISION-…-H25`` -> ``{"Hike": "25"}``), a copy of the
    dict, or ``None`` when absent or not an object. OPT-IN for the same reason as
    ``with_rules``; only the economics universe discovery asks for it.

    ``with_rules=True`` adds ``rules_primary`` and ``rules_secondary``, verbatim (see
    :func:`_opt_text`). It is OPT-IN, and the default output is pinned byte-identical to
    the pre-``with_rules`` shape (``test_fixed_point.py``): ``scripts/kalshi_reindex.py``,
    on a live gmk timer, hashes ``market.get("rules_primary", "")`` of this dict into its
    content hash, so a default that started carrying the text would move every stored
    hash at once. Only the NFL prop capture opts in.

    Includes key fields for contract discovery without full Contract parsing. Counts come
    from ``*_fp`` (``volume`` is the total ``volume_fp``), floored; an absent or unreadable
    count is ``None``, explicitly unknown, never 0 and never a raise (see
    :func:`_listing_count`). The three PRICE fields (``yes_bid``, ``yes_ask``,
    ``last_price``) keep the legacy conversion until weather v3 look-1: see
    :func:`legacy_listing_price_cents`.
    """
    ticker = data.get("ticker", "")

    listing = {
        "ticker": ticker,
        "event_ticker": data.get("event_ticker", ""),
        "title": data.get("title", data.get("subtitle", "")),
        "status": data.get("status", ""),
        "market_type": data.get("market_type", ""),
        "yes_bid": legacy_listing_price_cents(data, "yes_bid"),
        "yes_ask": legacy_listing_price_cents(data, "yes_ask"),
        "yes_bid_size": _listing_count(data, "yes_bid_size_fp"),
        "yes_ask_size": _listing_count(data, "yes_ask_size_fp"),
        "last_price": legacy_listing_price_cents(data, "last_price"),
        "volume": _listing_count(data, "volume_fp"),
        "open_interest": _listing_count(data, "open_interest_fp"),
        "expiry": data.get("expected_expiration_time"),
        "domain": _infer_domain(ticker),
        # Scalar-bracket geometry for bracket-aware discovery (Kalshi crypto =
        # scalar markets: greater/less tails + between brackets). Previously
        # dropped, forcing downstream to (wrongly) re-derive from the ticker.
        "strike_type": data.get("strike_type") or None,
        "floor_strike": _opt_float(data, "floor_strike"),
        "cap_strike": _opt_float(data, "cap_strike"),
        "result": data.get("result") or None,
        # Settlement/lifecycle passthroughs (live-verified field names; there
        # is NO settled_time field on Kalshi markets — do not add one).
        "open_time": data.get("open_time"),
        "close_time": data.get("close_time"),
        "expiration_value": data.get("expiration_value"),
        "settlement_ts": data.get("settlement_ts"),
        "settlement_value": data.get("settlement_value_dollars"),
    }
    if with_rules:
        listing["rules_primary"] = _opt_text(data, "rules_primary")
        listing["rules_secondary"] = _opt_text(data, "rules_secondary")
    if with_custom_strike:
        custom = data.get("custom_strike")
        listing["custom_strike"] = dict(custom) if isinstance(custom, dict) else None
    return listing


# ---------------------------------------------------------------------------
# Request builders (internal → Kalshi JSON)
# ---------------------------------------------------------------------------


def build_create_order_body(order: Order) -> dict:
    """Build Kalshi create-order request body from our Order dataclass.

    Maps our Order fields to Kalshi's expected JSON format.
    """
    body: dict = {
        "ticker": order.contract_id,
        "action": "buy",  # We always buy (YES or NO side)
        "side": order.side.value,
        "count": order.quantity,
        "type": "limit",
        "client_order_id": order.order_id,
    }

    # Set price on the correct side
    if order.side == Side.YES:
        body["yes_price"] = order.price_cents
    else:
        body["no_price"] = order.price_cents

    return body


def build_batch_create_body(orders: list[Order]) -> dict:
    """Build Kalshi batch create-orders request body."""
    return {
        "orders": [build_create_order_body(o) for o in orders],
    }


def build_batch_cancel_body(order_ids: list[str]) -> dict:
    """Build Kalshi batch cancel-orders request body."""
    return {
        "orders": [{"order_id": oid} for oid in order_ids],
    }
