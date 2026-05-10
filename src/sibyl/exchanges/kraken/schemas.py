"""
Kraken API response parsing and request building.

Converts between Kraken's JSON responses and Sibyl's canonical dataclasses.
Kraken uses decimal dollar pricing — multiply by 100 to get cents.

Key Kraken conventions:
  - Asset pairs: "XXBTZUSD" (XBT=BTC), "XETHZUSD", or "BTCUSD" (new-style)
  - Prices: decimal strings ("50123.40")
  - Volumes: decimal strings ("0.01000000")
  - Order types: "limit", "market"
  - Sides: "buy", "sell"
  - Statuses: "pending", "open", "closed", "canceled", "expired"
"""

from __future__ import annotations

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

# ---------------------------------------------------------------------------
# Price conversion
# ---------------------------------------------------------------------------

_STATUS_MAP: dict[str, OrderStatus] = {
    "pending": OrderStatus.PENDING,
    "open": OrderStatus.OPEN,
    "closed": OrderStatus.FILLED,
    "canceled": OrderStatus.CANCELLED,
    "expired": OrderStatus.CANCELLED,
    "partial": OrderStatus.PARTIAL,
}


def _dollars_to_cents(price_str: str) -> int:
    """Convert Kraken decimal dollar string to integer cents."""
    return round(float(price_str) * 100)


def _cents_to_dollars(cents: int) -> str:
    """Convert integer cents to decimal dollar string for Kraken."""
    return f"{cents / 100:.8f}"


# ---------------------------------------------------------------------------
# Request builders
# ---------------------------------------------------------------------------


def build_add_order_body(order: Order, pair: str) -> dict[str, str]:
    """Build POST body for Kraken AddOrder endpoint.

    Args:
        order: Sibyl Order to submit.
        pair: Kraken trading pair (e.g., "XXBTZUSD").

    Returns:
        URL-encoded form data dict for AddOrder.
    """
    side = "buy" if order.side in (Side.BUY, Side.YES) else "sell"
    return {
        "pair": pair,
        "type": side,
        "ordertype": "limit",
        "price": _cents_to_dollars(order.price_cents),
        "volume": str(order.quantity),
        "userref": order.order_id[:20] if order.order_id else "",
    }


# ---------------------------------------------------------------------------
# Response parsers
# ---------------------------------------------------------------------------


def parse_order(txid: str, order_data: dict, strategy: str = "") -> Order:
    """Parse a Kraken order info response into a Sibyl Order.

    Args:
        txid: Kraken transaction ID (exchange order ID).
        order_data: Order data dict from Kraken's QueryOrders/OpenOrders.
        strategy: Strategy name to attach.
    """
    descr = order_data.get("descr", {})
    side_str = descr.get("type", "buy")
    side = Side.BUY if side_str == "buy" else Side.SELL

    status_str = order_data.get("status", "pending")
    status = _STATUS_MAP.get(status_str, OrderStatus.PENDING)

    price_str = descr.get("price", "0")
    vol_str = order_data.get("vol", "0")
    vol_exec_str = order_data.get("vol_exec", "0")
    avg_price_str = order_data.get("price", "0")

    filled_qty = round(float(vol_exec_str))
    total_qty = round(float(vol_str))

    # Mark partial fills
    if 0 < filled_qty < total_qty and status == OrderStatus.OPEN:
        status = OrderStatus.PARTIAL

    return Order(
        order_id=txid,
        contract_id=descr.get("pair", ""),
        side=side,
        price_cents=_dollars_to_cents(price_str),
        quantity=total_qty,
        order_type=OrderType.LIMIT,
        status=status,
        filled_quantity=filled_qty,
        avg_fill_price_cents=_dollars_to_cents(avg_price_str),
        strategy=strategy,
        exchange_order_id=txid,
    )


def parse_position(pair: str, pos_data: dict) -> Position:
    """Parse a Kraken open position into a Sibyl Position."""
    side_str = pos_data.get("type", "buy")
    side = Side.BUY if side_str == "buy" else Side.SELL

    vol = round(float(pos_data.get("vol", "0")))
    cost = float(pos_data.get("cost", "0"))
    avg_entry = round(cost / vol * 100) if vol > 0 else 0

    return Position(
        contract_id=pair,
        side=side,
        quantity=vol,
        avg_entry_cents=avg_entry,
        domain="crypto",
        asset_class="crypto",
    )


def parse_orderbook(pair: str, book_data: dict) -> OrderBook:
    """Parse Kraken order book response.

    Kraken returns:
        {"asks": [["price", "volume", timestamp], ...],
         "bids": [["price", "volume", timestamp], ...]}
    """
    bids = [
        OrderBookLevel(
            price_cents=_dollars_to_cents(level[0]),
            quantity=round(float(level[1])),
        )
        for level in book_data.get("bids", [])
    ]
    asks = [
        OrderBookLevel(
            price_cents=_dollars_to_cents(level[0]),
            quantity=round(float(level[1])),
        )
        for level in book_data.get("asks", [])
    ]

    return OrderBook(
        contract_id=pair,
        yes_bids=bids,  # bids sorted desc by price (Kraken default)
        yes_asks=asks,  # asks sorted asc by price (Kraken default)
    )


def parse_market_data(pair: str, ticker_data: dict) -> MarketData:
    """Parse Kraken ticker response into MarketData.

    Ticker fields:
        a = ask [price, whole lot volume, lot volume]
        b = bid [price, whole lot volume, lot volume]
        c = last trade [price, lot volume]
        v = volume [today, last 24h]
    """
    ask_price = ticker_data.get("a", ["0"])[0]
    bid_price = ticker_data.get("b", ["0"])[0]
    last_price = ticker_data.get("c", ["0"])[0]
    volume_24h = ticker_data.get("v", ["0", "0"])[1]

    return MarketData(
        contract_id=pair,
        last_price_cents=_dollars_to_cents(last_price),
        yes_bid_cents=_dollars_to_cents(bid_price),
        yes_ask_cents=_dollars_to_cents(ask_price),
        volume_24h=round(float(volume_24h)),
        open_interest=0,  # Kraken spot doesn't have OI
    )


def parse_contract(pair: str, pair_data: dict) -> Contract:
    """Parse Kraken asset pair info into a Contract."""
    base = pair_data.get("base", pair[:3])
    quote = pair_data.get("quote", "ZUSD")

    return Contract(
        contract_id=pair,
        event_id=pair,
        title=f"{base}/{quote}",
        contract_type=ContractType.CUSTOM,
        domain="crypto",
        asset_class="crypto_spot",
    )


def parse_fill(trade_id: str, trade_data: dict) -> Fill:
    """Parse a Kraken trade (fill) from TradesHistory.

    Trade data fields:
        ordertxid = order transaction ID
        pair = asset pair
        type = buy/sell
        price = price
        vol = volume
        fee = fee
        time = unix timestamp
    """
    side_str = trade_data.get("type", "buy")
    side = Side.BUY if side_str == "buy" else Side.SELL

    return Fill(
        fill_id=trade_id,
        order_id=trade_data.get("ordertxid", ""),
        contract_id=trade_data.get("pair", ""),
        side=side,
        price_cents=_dollars_to_cents(str(trade_data.get("price", "0"))),
        quantity=round(float(trade_data.get("vol", "0"))),
        fee_cents=_dollars_to_cents(str(trade_data.get("fee", "0"))),
        executed_at=datetime.fromtimestamp(
            float(trade_data.get("time", 0)),
            tz=UTC,
        ),
    )
