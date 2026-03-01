"""
Alpaca API response -> internal dataclass converters.

Maps Alpaca's JSON field names and conventions to Sibyl's MarketClient
dataclasses. This is the only module that understands Alpaca's response
format -- everything else works with the generic dataclasses from base.py.

Alpaca conventions:
    - Prices in dollars (string with decimal, e.g. "150.25")
    - Quantities as strings (supports fractional shares)
    - Order status: "new", "partially_filled", "filled", "canceled", etc.
    - Sides: "buy" / "sell"
    - Order types: "market", "limit", "stop", "stop_limit"

All monetary values are converted to cents internally.

Usage:
    from sibyl.exchanges.alpaca.schemas import (
        AlpacaAccount, AlpacaOrder, AlpacaPosition, AlpacaQuote,
    )

    account = AlpacaAccount.from_api(response_json)
    balance_cents = account.equity_cents
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _dollars_to_cents(s: str | float | int | None) -> int:
    """Convert a dollar amount (string, float, or int) to cents.

    Examples:
        _dollars_to_cents("150.25") -> 15025
        _dollars_to_cents(150.25) -> 15025
        _dollars_to_cents(None) -> 0
    """
    if s is None:
        return 0
    try:
        return int(round(float(s) * 100))
    except (ValueError, TypeError):
        return 0


# ---------------------------------------------------------------------------
# Account
# ---------------------------------------------------------------------------


@dataclass
class AlpacaAccount:
    """Parsed Alpaca account response (GET /v2/account).

    All monetary fields stored in cents.
    """

    account_id: str
    equity_cents: int
    cash_cents: int
    buying_power_cents: int
    portfolio_value_cents: int
    pattern_day_trader: bool
    status: str

    @classmethod
    def from_api(cls, data: dict) -> AlpacaAccount:
        """Parse Alpaca account JSON into AlpacaAccount."""
        return cls(
            account_id=data.get("id", data.get("account_number", "")),
            equity_cents=_dollars_to_cents(data.get("equity")),
            cash_cents=_dollars_to_cents(data.get("cash")),
            buying_power_cents=_dollars_to_cents(data.get("buying_power")),
            portfolio_value_cents=_dollars_to_cents(data.get("portfolio_value")),
            pattern_day_trader=data.get("pattern_day_trader", False),
            status=data.get("status", ""),
        )


# ---------------------------------------------------------------------------
# Order
# ---------------------------------------------------------------------------


@dataclass
class AlpacaOrder:
    """Parsed Alpaca order response.

    Quantities are strings because Alpaca supports fractional shares.
    """

    order_id: str
    client_order_id: str
    symbol: str
    side: str  # "buy" or "sell"
    order_type: str  # "market", "limit", "stop", "stop_limit"
    qty: str  # can be fractional (e.g. "0.5")
    filled_qty: str
    filled_avg_price: str | None
    limit_price: str | None
    status: str  # "new", "partially_filled", "filled", "canceled", etc.
    created_at: str

    @classmethod
    def from_api(cls, data: dict) -> AlpacaOrder:
        """Parse Alpaca order JSON into AlpacaOrder."""
        return cls(
            order_id=data.get("id", ""),
            client_order_id=data.get("client_order_id", ""),
            symbol=data.get("symbol", ""),
            side=data.get("side", ""),
            order_type=data.get("type", "market"),
            qty=str(data.get("qty", data.get("notional", "0"))),
            filled_qty=str(data.get("filled_qty", "0")),
            filled_avg_price=data.get("filled_avg_price"),
            limit_price=data.get("limit_price"),
            status=data.get("status", "new"),
            created_at=data.get("created_at", ""),
        )


# ---------------------------------------------------------------------------
# Position
# ---------------------------------------------------------------------------


@dataclass
class AlpacaPosition:
    """Parsed Alpaca position response."""

    symbol: str
    qty: str  # can be fractional
    side: str  # "long" or "short"
    avg_entry_price: str
    current_price: str
    market_value: str
    unrealized_pl: str

    @classmethod
    def from_api(cls, data: dict) -> AlpacaPosition:
        """Parse Alpaca position JSON into AlpacaPosition."""
        return cls(
            symbol=data.get("symbol", ""),
            qty=str(data.get("qty", "0")),
            side=data.get("side", "long"),
            avg_entry_price=str(data.get("avg_entry_price", "0")),
            current_price=str(data.get("current_price", "0")),
            market_value=str(data.get("market_value", "0")),
            unrealized_pl=str(data.get("unrealized_pl", "0")),
        )


# ---------------------------------------------------------------------------
# Quote
# ---------------------------------------------------------------------------


@dataclass
class AlpacaQuote:
    """Parsed Alpaca latest-quote response."""

    symbol: str
    bid_price: float
    ask_price: float
    bid_size: int
    ask_size: int
    timestamp: str

    @classmethod
    def from_api(cls, data: dict) -> AlpacaQuote:
        """Parse Alpaca quote JSON into AlpacaQuote.

        Handles both nested ({"quote": {...}}) and flat formats.
        """
        quote = data.get("quote", data)
        return cls(
            symbol=data.get("symbol", quote.get("symbol", "")),
            bid_price=float(quote.get("bp", quote.get("bid_price", 0))),
            ask_price=float(quote.get("ap", quote.get("ask_price", 0))),
            bid_size=int(quote.get("bs", quote.get("bid_size", 0))),
            ask_size=int(quote.get("as", quote.get("ask_size", 0))),
            timestamp=str(quote.get("t", quote.get("timestamp", ""))),
        )
