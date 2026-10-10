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

import contextlib
import logging
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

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


def amount_cents(raw: Any) -> int:
    """``raw`` dollars in cents, or ``ValueError``: an amount is a JSON number or a numeric
    string (0 and negatives are amounts; a bool is not) whose float AND cents form (x100)
    are finite. ``float(10**400)`` overflows and ``"1e307"`` x 100 is inf: neither is an
    amount, and neither raises anything but ``ValueError`` (#2509 round 2).
    """
    cents = math.nan
    if isinstance(raw, str | int | float) and not isinstance(raw, bool):
        with contextlib.suppress(ValueError, OverflowError):
            cents = float(raw) * 100
    if not math.isfinite(cents):
        raise ValueError(f"not an amount: {raw!r}"[:200])
    return int(round(cents))


#: The two sides a position has at Alpaca (``GET /v2/positions``).
POSITION_SIDES = ("long", "short")


def position_side(raw: Any) -> str:
    """Alpaca's position ``side``, ``"long"`` or ``"short"`` in any case, lower-cased, or
    ``ValueError`` (#2509 round 3, ADJUDICATION_R3 MUST 4).

    A missing side was read as "long", and the client read anything but exactly "long"
    as short, so one leg entered the ledger, and the doctor's sum, with the wrong sign
    (tau's repro). A position whose side is not known fails the whole read instead.
    """
    side = raw.lower() if isinstance(raw, str) else raw
    if side not in POSITION_SIDES:
        raise ValueError(f"position side is not long or short: {raw!r}"[:200])
    return str(side)


def require_dollar_amounts(data: Mapping[str, Any], keys: Iterable[str]) -> None:
    """Raise ``ValueError`` unless each of ``keys`` in ``data`` is an amount (see
    :func:`amount_cents`: finite, and finite in cents too), never another exception.

    ``_dollars_to_cents`` reads a missing, null or invalid amount as 0. That is right
    for an optional display field and wrong for an amount written as money: a 200
    ``/v2/account`` body without ``cash`` wrote a $0 cash row (#2509 round 1).
    """
    for key in keys:
        raw = data.get(key)
        try:
            amount_cents(raw)
        except ValueError:
            raise ValueError(f"{key} is not an amount: {raw!r}"[:200]) from None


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
    """Parsed Alpaca position response.

    The ``asset_class`` field carries Alpaca's per-position classification
    ("us_equity", "us_option", "crypto"). It is used by callers to route
    positions into the correct Sibyl ``domain`` (equities/options/crypto)
    so options held at Alpaca are not silently mislabeled as equities in
    the positions ledger and dashboard.
    """

    symbol: str
    qty: str  # can be fractional
    side: str  # "long" or "short"
    avg_entry_price: str
    current_price: str
    market_value: str
    unrealized_pl: str
    asset_class: str = "us_equity"  # "us_equity", "us_option", "crypto"; legacy default

    @classmethod
    def from_api(cls, data: dict) -> AlpacaPosition:
        """Parse Alpaca position JSON into AlpacaPosition.

        Alpaca uses ``asset_class`` on the positions endpoint (not the
        ``class`` key used on /v2/assets). Default to ``us_equity`` for
        responses missing the field — historically Alpaca's positions
        endpoint only returned equities, so unset = equity is a safe
        backward-compatible default.

        ``side`` has no default: anything but "long" or "short" (any case) raises
        ``ValueError`` (:func:`position_side`, #2509 round 3).
        """
        return cls(
            symbol=data.get("symbol", ""),
            qty=str(data.get("qty", "0")),
            side=position_side(data.get("side")),
            avg_entry_price=str(data.get("avg_entry_price", "0")),
            current_price=str(data.get("current_price", "0")),
            market_value=str(data.get("market_value", "0")),
            unrealized_pl=str(data.get("unrealized_pl", "0")),
            asset_class=str(data.get("asset_class", "us_equity")),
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


# ---------------------------------------------------------------------------
# Options Contract
# ---------------------------------------------------------------------------


@dataclass
class AlpacaOptionsContract:
    """Parsed Alpaca options contract (GET /v2/options/contracts).

    Represents a single tradeable option contract from Alpaca's chain.
    """

    symbol: str  # OCC symbol, e.g. "AAPL250620C00150000"
    underlying_symbol: str
    expiration_date: str  # ISO date "2025-06-20"
    strike_price: float
    option_type: str  # "call" or "put"
    status: str  # "active", "inactive"

    @classmethod
    def from_api(cls, data: dict) -> AlpacaOptionsContract:
        """Parse Alpaca options contract JSON."""
        return cls(
            symbol=data.get("symbol", ""),
            underlying_symbol=data.get("underlying_symbol", ""),
            expiration_date=data.get("expiration_date", ""),
            strike_price=float(data.get("strike_price", 0)),
            option_type=data.get("type", "call"),
            status=data.get("status", "inactive"),
        )


# ---------------------------------------------------------------------------
# Options Snapshot
# ---------------------------------------------------------------------------


@dataclass
class AlpacaOptionsSnapshot:
    """Parsed Alpaca options snapshot (GET /v1beta1/options/snapshots).

    Contains the latest quote for an option contract.
    """

    symbol: str
    bid_price: float
    ask_price: float
    bid_size: int
    ask_size: int
    last_price: float
    volume: int
    open_interest: int
    implied_volatility: float
    delta: float = 0.0
    gamma: float = 0.0
    theta: float = 0.0
    vega: float = 0.0

    @classmethod
    def from_api(cls, symbol: str, data: dict) -> AlpacaOptionsSnapshot:
        """Parse Alpaca options snapshot JSON.

        The snapshot response nests quote data under "latestQuote".
        """
        quote = data.get("latestQuote", {})
        trade = data.get("latestTrade", {})
        greeks = data.get("greeks", {})
        return cls(
            symbol=symbol,
            bid_price=float(quote.get("bp", 0)),
            ask_price=float(quote.get("ap", 0)),
            bid_size=int(quote.get("bs", 0)),
            ask_size=int(quote.get("as", 0)),
            last_price=float(trade.get("p", 0)),
            volume=int(data.get("dailyBar", {}).get("v", 0)),
            open_interest=int(data.get("openInterest", 0)),
            implied_volatility=float(greeks.get("impliedVolatility", 0)),
            delta=float(greeks.get("delta", 0)),
            gamma=float(greeks.get("gamma", 0)),
            theta=float(greeks.get("theta", 0)),
            vega=float(greeks.get("vega", 0)),
        )
