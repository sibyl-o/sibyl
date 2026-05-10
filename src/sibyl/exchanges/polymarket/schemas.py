"""
Polymarket CLOB API response → internal dataclass converters.

Maps Polymarket's JSON field names and conventions to our MarketClient
dataclasses. This is the only module that understands Polymarket's response
format — everything else works with the generic dataclasses from base.py.

Polymarket conventions:
    - Prices in dollars (float, 0.01-0.99 range)
    - Token IDs (ERC-1155) instead of tickers
    - Order statuses: "matched", "live", "delayed", "unmatched"
    - Sides: "BUY" / "SELL"
    - Order types: "GTC", "GTD", "FOK"
    - Orderbook: {"bids": [...], "asks": [...]} with {price, size}

Usage:
    from sibyl.exchanges.polymarket.schemas import parse_order, parse_fill

    order = parse_order(polymarket_json)
    fills = [parse_fill(f) for f in polymarket_json["trades"]]
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from sibyl.markets.base import (
    Contract,
    ContractType,
    Fill,
    MarketData,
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
# Price conversion: Polymarket dollars ↔ Sibyl cents
# ---------------------------------------------------------------------------


def _dollars_to_cents(dollars: float | str) -> int:
    """Convert Polymarket dollar price (0.01-0.99) to cents (1-99).

    Polymarket uses 0.00-1.00 decimal dollars. We round to nearest cent
    and clamp to valid range.
    """
    try:
        val = float(dollars)
    except (ValueError, TypeError):
        return 0
    cents = round(val * 100)
    return max(0, min(100, cents))


def _cents_to_dollars(cents: int) -> str:
    """Convert Sibyl cents (1-99) to Polymarket dollar price string (2dp)."""
    return f"{cents / 100:.2f}"


# ---------------------------------------------------------------------------
# Status mapping
# ---------------------------------------------------------------------------

_POLY_STATUS_MAP: dict[str, OrderStatus] = {
    "live": OrderStatus.OPEN,
    "matched": OrderStatus.FILLED,
    "delayed": OrderStatus.PENDING,
    "unmatched": OrderStatus.CANCELLED,
    "canceled": OrderStatus.CANCELLED,
}


def _parse_status(poly_status: str) -> OrderStatus:
    """Map Polymarket order status to our OrderStatus enum."""
    return _POLY_STATUS_MAP.get(poly_status.lower(), OrderStatus.PENDING)


def _parse_side(side_str: str) -> Side:
    """Parse Polymarket side string to our Side enum.

    Polymarket uses BUY/SELL against a specific token. BUY on an outcome
    token = YES. We map BUY → YES, SELL → NO.
    """
    return Side.YES if side_str.upper() == "BUY" else Side.NO


def _parse_timestamp(ts: str | int | float | None) -> datetime:
    """Parse Polymarket timestamp (ISO 8601 string or unix seconds)."""
    if ts is None:
        return datetime.now(UTC)
    if isinstance(ts, (int, float)):
        return datetime.fromtimestamp(float(ts), tz=UTC)
    if isinstance(ts, str):
        try:
            ts_clean = ts.replace("Z", "+00:00")
            return datetime.fromisoformat(ts_clean)
        except ValueError:
            try:
                return datetime.fromtimestamp(float(ts), tz=UTC)
            except (ValueError, TypeError):
                return datetime.now(UTC)
    return datetime.now(UTC)


# ---------------------------------------------------------------------------
# Order parsing
# ---------------------------------------------------------------------------


def parse_order(data: dict) -> Order:
    """Convert Polymarket order JSON to our Order dataclass.

    Polymarket fields → our fields:
        id / orderId   → order_id
        asset_id       → contract_id (token ID)
        side           → side (BUY→YES, SELL→NO)
        price          → price_cents (dollars → cents)
        original_size  → quantity
        size_matched   → filled_quantity
        status         → status (mapped)
    """
    order_id = data.get("id", data.get("orderId", data.get("order_id", "")))
    contract_id = data.get("asset_id", data.get("market", ""))

    side = _parse_side(data.get("side", "BUY"))

    # Price: Polymarket uses dollar format (e.g., "0.55" or 0.55)
    price_cents = _dollars_to_cents(data.get("price", 0.5))

    # Quantity
    quantity = int(float(data.get("original_size", data.get("size", 0))))
    filled = int(float(data.get("size_matched", 0)))

    status = _parse_status(data.get("status", "live"))

    # Partially filled
    if filled > 0 and 0 < filled < quantity:
        status = OrderStatus.PARTIAL

    # Average fill price from cost
    avg_fill_price = 0
    if filled > 0:
        associate_trades = data.get("associate_trades", [])
        if associate_trades:
            total_cost = sum(
                float(t.get("price", 0)) * float(t.get("size", 0)) for t in associate_trades
            )
            avg_fill_price = round(total_cost / filled * 100)
        else:
            avg_fill_price = price_cents

    return Order(
        order_id=order_id,
        contract_id=contract_id,
        side=side,
        price_cents=max(1, min(99, price_cents)),
        quantity=quantity,
        order_type=OrderType.LIMIT,
        status=status,
        filled_quantity=filled,
        avg_fill_price_cents=avg_fill_price,
        strategy=data.get("_strategy", ""),
        created_at=_parse_timestamp(data.get("created_at")),
        updated_at=_parse_timestamp(data.get("updated_at", data.get("created_at"))),
        exchange_order_id=data.get("id", ""),
    )


# ---------------------------------------------------------------------------
# Fill parsing
# ---------------------------------------------------------------------------


def parse_fill(data: dict) -> Fill:
    """Convert Polymarket trade/fill JSON to our Fill dataclass."""
    side = _parse_side(data.get("side", "BUY"))
    price_cents = _dollars_to_cents(data.get("price", 0.5))

    return Fill(
        fill_id=data.get("id", data.get("trade_id", "")),
        order_id=data.get("order_id", data.get("orderId", "")),
        contract_id=data.get("asset_id", data.get("market", "")),
        side=side,
        price_cents=max(1, min(99, price_cents)),
        quantity=int(float(data.get("size", data.get("matchSize", 0)))),
        fee_cents=_dollars_to_cents(data.get("fee", 0)),
        executed_at=_parse_timestamp(data.get("created_at", data.get("match_time"))),
    )


# ---------------------------------------------------------------------------
# Position parsing
# ---------------------------------------------------------------------------


def parse_position(data: dict) -> Position:
    """Convert Polymarket position JSON to our Position dataclass.

    Polymarket returns positions per token with size and avg_price.
    """
    size = int(float(data.get("size", 0)))
    side = _parse_side(data.get("side", "BUY")) if "side" in data else Side.YES

    avg_price = _dollars_to_cents(data.get("avg_price", data.get("avgPrice", 0.5)))

    return Position(
        contract_id=data.get("asset_id", data.get("asset", "")),
        side=side,
        quantity=size,
        avg_entry_cents=avg_price,
        asset_class="prediction_market",
    )


# ---------------------------------------------------------------------------
# OrderBook parsing
# ---------------------------------------------------------------------------


def parse_orderbook(data: dict, contract_id: str) -> OrderBook:
    """Convert Polymarket orderbook JSON to our OrderBook dataclass.

    Polymarket format:
        {"bids": [{"price": "0.55", "size": "100"}, ...],
         "asks": [{"price": "0.60", "size": "50"}, ...]}
    """
    bids_raw = data.get("bids", [])
    asks_raw = data.get("asks", [])

    # YES bids: sorted descending (best bid first)
    yes_bids = sorted(
        [
            OrderBookLevel(
                price_cents=_dollars_to_cents(b.get("price", 0)),
                quantity=int(float(b.get("size", 0))),
            )
            for b in bids_raw
            if float(b.get("size", 0)) > 0
        ],
        key=lambda x: x.price_cents,
        reverse=True,
    )

    # YES asks: sorted ascending (best ask first)
    yes_asks = sorted(
        [
            OrderBookLevel(
                price_cents=_dollars_to_cents(a.get("price", 0)),
                quantity=int(float(a.get("size", 0))),
            )
            for a in asks_raw
            if float(a.get("size", 0)) > 0
        ],
        key=lambda x: x.price_cents,
    )

    return OrderBook(
        contract_id=contract_id,
        yes_bids=yes_bids,
        yes_asks=yes_asks,
    )


# ---------------------------------------------------------------------------
# Market data parsing
# ---------------------------------------------------------------------------


def parse_market_data(data: dict) -> MarketData:
    """Convert Polymarket market/ticker JSON to our MarketData dataclass."""
    last_price = _dollars_to_cents(
        data.get("last_trade_price", data.get("price", data.get("lastTradePrice", 0)))
    )

    # Best bid/ask from nested or flat data
    best_bid = _dollars_to_cents(data.get("best_bid", data.get("bestBid", 0)))
    best_ask = _dollars_to_cents(data.get("best_ask", data.get("bestAsk", 0)))

    volume = int(float(data.get("volume", data.get("volume_num", 0))))
    oi = int(float(data.get("open_interest", data.get("openInterest", 0))))

    token_id = data.get("token_id", data.get("asset_id", data.get("condition_id", "")))

    return MarketData(
        contract_id=token_id,
        last_price_cents=last_price,
        yes_bid_cents=best_bid,
        yes_ask_cents=best_ask,
        volume_24h=volume,
        open_interest=oi,
    )


def parse_ticker_message(msg: dict) -> MarketData:
    """Parse WebSocket ticker/price_change message into MarketData."""
    return parse_market_data(msg)


# ---------------------------------------------------------------------------
# Contract parsing
# ---------------------------------------------------------------------------


def parse_contract(data: dict) -> Contract:
    """Convert Polymarket market JSON to our Contract dataclass."""
    token_id = data.get("condition_id", data.get("token_id", ""))
    question = data.get("question", data.get("title", token_id))
    if "active" in data:
        active = bool(data["active"])
    else:
        active = not data.get("closed", False)

    return Contract(
        contract_id=token_id,
        event_id=data.get("condition_id", ""),
        title=question,
        contract_type=ContractType.CUSTOM,
        domain="",
        strike=None,
        expiry=_parse_timestamp(data.get("end_date_iso")) if data.get("end_date_iso") else None,
        last_price_cents=_dollars_to_cents(data.get("last_trade_price", 0)),
        volume=int(float(data.get("volume", 0))),
        open_interest=int(float(data.get("open_interest", 0))),
        is_active=active if isinstance(active, bool) else True,
    )


# ---------------------------------------------------------------------------
# Request builders (internal → Polymarket JSON)
# ---------------------------------------------------------------------------


def build_create_order_body(order: Order) -> dict:
    """Build Polymarket create-order request body from our Order dataclass.

    Note: This builds the outer request body. The actual signed order
    (EIP-712) must be constructed separately by the client.

    Side mapping:
        - Side.YES  -> "BUY"  (buying the YES outcome token)
        - Side.NO   -> "SELL" (selling / closing a YES position)

    IMPORTANT: "SELL" on the YES token means *closing* an existing YES
    position — it does NOT open a new NO position. To take the NO side,
    you must BUY the complementary NO outcome token (separate token ID).

    TODO: Add NO token support — requires looking up the complementary
    token ID from the Gamma API condition_id → tokens mapping.
    """
    return {
        "tokenID": order.contract_id,
        "price": _cents_to_dollars(order.price_cents),
        "size": str(order.quantity),
        "side": "BUY" if order.side == Side.YES else "SELL",
    }


def build_batch_create_body(orders: list[Order]) -> list[dict]:
    """Build Polymarket batch create-orders request body."""
    return [build_create_order_body(o) for o in orders]
