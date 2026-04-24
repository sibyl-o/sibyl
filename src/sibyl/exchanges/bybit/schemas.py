"""Bybit v5 API response schemas.

Shapes minimal subset needed for funding-rate arbitrage:
- Ticker (mark price, last, funding rate + next-funding time)
- Instrument info (symbol meta + min/step qty)
- Order (submit + position response)
- Position (open position state)

Reference: https://bybit-exchange.github.io/docs/v5/market/tickers
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BybitTicker:
    """Linear-perp ticker with funding fields.

    funding_rate: next funding rate (8h). Positive = longs pay shorts.
    next_funding_time_ms: epoch ms of next funding settlement.
    """

    symbol: str
    last_price: float
    mark_price: float
    index_price: float
    bid: float
    ask: float
    funding_rate: float
    next_funding_time_ms: int

    @classmethod
    def from_api(cls, data: dict) -> BybitTicker:
        return cls(
            symbol=data["symbol"],
            last_price=float(data.get("lastPrice", 0.0)),
            mark_price=float(data.get("markPrice", 0.0)),
            index_price=float(data.get("indexPrice", 0.0)),
            bid=float(data.get("bid1Price", 0.0)),
            ask=float(data.get("ask1Price", 0.0)),
            funding_rate=float(data.get("fundingRate", 0.0)),
            next_funding_time_ms=int(data.get("nextFundingTime", 0)),
        )


@dataclass(frozen=True)
class BybitPosition:
    """Linear-perp position."""

    symbol: str
    side: str  # "Buy" (long), "Sell" (short), "" (flat)
    size: float
    avg_price: float
    unrealised_pnl: float
    position_value: float
    leverage: float

    @classmethod
    def from_api(cls, data: dict) -> BybitPosition:
        return cls(
            symbol=data["symbol"],
            side=data.get("side", ""),
            size=float(data.get("size", 0.0)),
            avg_price=float(data.get("avgPrice", 0.0)),
            unrealised_pnl=float(data.get("unrealisedPnl", 0.0)),
            position_value=float(data.get("positionValue", 0.0)),
            leverage=float(data.get("leverage", 0.0)),
        )


@dataclass(frozen=True)
class BybitOrderResponse:
    """Response from POST /v5/order/create."""

    order_id: str
    order_link_id: str

    @classmethod
    def from_api(cls, data: dict) -> BybitOrderResponse:
        return cls(
            order_id=data.get("orderId", ""),
            order_link_id=data.get("orderLinkId", ""),
        )


@dataclass(frozen=True)
class BybitInstrumentInfo:
    """Linear-perp metadata used for order sizing + tick validation."""

    symbol: str
    status: str
    min_order_qty: float
    max_order_qty: float
    qty_step: float
    price_tick: float

    @classmethod
    def from_api(cls, data: dict) -> BybitInstrumentInfo:
        lot = data.get("lotSizeFilter", {})
        price = data.get("priceFilter", {})
        return cls(
            symbol=data["symbol"],
            status=data.get("status", ""),
            min_order_qty=float(lot.get("minOrderQty", 0.0)),
            max_order_qty=float(lot.get("maxOrderQty", 0.0)),
            qty_step=float(lot.get("qtyStep", 0.0)),
            price_tick=float(price.get("tickSize", 0.0)),
        )
