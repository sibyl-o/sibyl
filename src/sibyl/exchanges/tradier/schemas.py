"""
Tradier API response -> internal dataclass converters.

Maps Tradier's JSON field names and conventions to Sibyl's MarketClient
dataclasses. This is the only module that understands Tradier's response
format -- everything else works with the generic dataclasses from base.py.

Tradier conventions & footguns:
    - Prices are JSON numbers in dollars (e.g. 150.25), NOT strings.
    - Collections COLLAPSE by cardinality: a wrapper like ``positions`` holds
      ``{"position": {...}}`` for ONE row, ``{"position": [...]}`` for many,
      and the *string* ``"null"`` (``{"positions": "null"}``) when EMPTY. The
      ``_items`` helper normalizes all three to a list. Getting this wrong
      makes single-row responses crash with a str/dict indexing error.
    - Option instruments use OCC symbols ("AAPL260702C00110000"); ``is_occ``
      detects them so positions/contracts route to us_option not us_equity.

All monetary values are converted to cents internally.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# OCC option symbol: ROOT (1-6 alnum) + YYMMDD + C/P + strike*1000 (8 digits).
# e.g. "AAPL260702C00110000" -> AAPL, 2026-07-02, Call, $110.00
_OCC_RE = re.compile(r"^[A-Z][A-Z0-9]{0,5}\d{6}[CP]\d{8}$")


def is_occ_option_symbol(symbol: str) -> bool:
    """True if ``symbol`` is an OCC-format option symbol (vs a plain ticker)."""
    return bool(_OCC_RE.match(symbol.strip().upper()))


def occ_underlying(symbol: str) -> str:
    """Extract the underlying root from an OCC option symbol.

    "AAPL260702C00110000" -> "AAPL". Returns the symbol unchanged if it is not
    an OCC option symbol.
    """
    s = symbol.strip().upper()
    if not is_occ_option_symbol(s):
        return symbol
    # Strip the trailing 6-date + 1-type + 8-strike = 15 chars.
    return s[:-15]


def _to_cents(value: str | float | int | None) -> int:
    """Convert a dollar amount (number, string, or None) to integer cents.

    Examples:
        _to_cents(150.25) -> 15025
        _to_cents("150.25") -> 15025
        _to_cents(None) -> 0
    """
    if value is None:
        return 0
    try:
        return int(round(float(value) * 100))
    except (ValueError, TypeError):
        return 0


def _items(payload: dict, wrapper_key: str, item_key: str) -> list[dict]:
    """Normalize a Tradier collection to a list of item dicts.

    Handles Tradier's three collection shapes:
        {"positions": "null"}                        -> []   (empty)
        {"positions": {"position": {...}}}           -> [ {...} ]   (single)
        {"positions": {"position": [ {...}, ... ]}}  -> [ {...}, ... ]  (many)
    """
    container = payload.get(wrapper_key)
    # Empty responses come back as the *string* "null" (not JSON null).
    if not isinstance(container, dict):
        return []
    inner = container.get(item_key)
    if inner is None or inner == "null":
        return []
    if isinstance(inner, list):
        return [x for x in inner if isinstance(x, dict)]
    if isinstance(inner, dict):
        return [inner]
    return []


# ---------------------------------------------------------------------------
# Balances
# ---------------------------------------------------------------------------


@dataclass
class TradierBalances:
    """Parsed Tradier balances (GET /accounts/{id}/balances). Cents throughout."""

    account_number: str
    total_equity_cents: int
    total_cash_cents: int
    market_value_cents: int
    buying_power_cents: int
    open_pnl_cents: int

    @classmethod
    def from_api(cls, payload: dict) -> TradierBalances:
        """Parse the ``{"balances": {...}}`` payload.

        ``option_buying_power`` lives under the ``margin`` / ``cash`` sub-object
        depending on account type; fall back to top-level ``total_cash`` when
        neither is present.
        """
        b = payload.get("balances", payload) or {}
        margin = b.get("margin") or {}
        cash = b.get("cash") or {}
        buying_power = (
            margin.get("option_buying_power")
            or margin.get("stock_buying_power")
            or cash.get("cash_available")
            or b.get("total_cash")
        )
        return cls(
            account_number=str(b.get("account_number", "")),
            total_equity_cents=_to_cents(b.get("total_equity")),
            total_cash_cents=_to_cents(b.get("total_cash")),
            market_value_cents=_to_cents(b.get("market_value")),
            buying_power_cents=_to_cents(buying_power),
            open_pnl_cents=_to_cents(b.get("open_pl")),
        )


# ---------------------------------------------------------------------------
# Position
# ---------------------------------------------------------------------------


@dataclass
class TradierPosition:
    """Parsed Tradier position (GET /accounts/{id}/positions).

    ``quantity`` is signed (negative = short). ``cost_basis`` is the TOTAL
    dollar cost of the lot (not per-share), so per-share entry = cost_basis /
    quantity.
    """

    symbol: str
    quantity: float
    cost_basis: float
    date_acquired: str
    id: str

    @classmethod
    def from_api(cls, data: dict) -> TradierPosition:
        return cls(
            symbol=str(data.get("symbol", "")),
            quantity=float(data.get("quantity", 0) or 0),
            cost_basis=float(data.get("cost_basis", 0) or 0),
            date_acquired=str(data.get("date_acquired", "")),
            id=str(data.get("id", "")),
        )

    @property
    def avg_entry_cents(self) -> int:
        """Per-share average entry PRICE in cents (always positive).

        Tradier reports a *negative* ``cost_basis`` for shorts (the credit
        received), so abs() both the basis and the quantity — the entry price
        is a magnitude, and ``Position.avg_entry_cents`` / downstream P&L +
        Order validation all require it to be positive.
        """
        qty = abs(self.quantity)
        if qty == 0:
            return 0
        return int(round(abs(self.cost_basis) / qty * 100))


# ---------------------------------------------------------------------------
# Order
# ---------------------------------------------------------------------------


@dataclass
class TradierOrder:
    """Parsed Tradier order (GET /accounts/{id}/orders[/{id}])."""

    id: str
    status: str
    order_class: str  # "equity" | "option" | "multileg" | "combo"
    symbol: str
    option_symbol: str
    side: str  # "buy"/"sell" (equity) or "buy_to_open"/... (option)
    quantity: float
    filled_quantity: float
    order_type: str  # "market" | "limit" | "stop" | "stop_limit"
    limit_price: float | None
    avg_fill_price: float | None
    tag: str
    create_date: str

    @classmethod
    def from_api(cls, data: dict) -> TradierOrder:
        return cls(
            id=str(data.get("id", "")),
            status=str(data.get("status", "")),
            order_class=str(data.get("class", "equity")),
            symbol=str(data.get("symbol", "")),
            option_symbol=str(data.get("option_symbol", "")),
            side=str(data.get("side", "")),
            quantity=float(data.get("quantity", 0) or 0),
            filled_quantity=float(data.get("exec_quantity", 0) or 0),
            order_type=str(data.get("type", "market")),
            limit_price=_opt_float(data.get("price")),
            avg_fill_price=_opt_float(data.get("avg_fill_price")),
            tag=str(data.get("tag", "")),
            create_date=str(data.get("create_date", "")),
        )

    @property
    def instrument_symbol(self) -> str:
        """The tradeable symbol: OCC option symbol for options, else the ticker."""
        return self.option_symbol or self.symbol


# ---------------------------------------------------------------------------
# Quote (also used for option-chain rows, which are quotes + greeks)
# ---------------------------------------------------------------------------


@dataclass
class TradierQuote:
    """Parsed Tradier quote (GET /markets/quotes and /markets/options/chains).

    Chain rows are the same shape as equity quotes with extra option fields
    (``strike``, ``option_type``, ``open_interest``, ``greeks``).
    """

    symbol: str
    description: str
    quote_type: str  # "stock" | "etf" | "option" | "index"
    last: float
    bid: float
    ask: float
    bid_size: int
    ask_size: int
    volume: int
    open_interest: int
    # Option-only fields (0/empty for equities)
    underlying: str = ""
    strike: float = 0.0
    option_type: str = ""  # "call" | "put"
    expiration_date: str = ""
    greeks: dict = field(default_factory=dict)

    @classmethod
    def from_api(cls, data: dict) -> TradierQuote:
        return cls(
            symbol=str(data.get("symbol", "")),
            description=str(data.get("description", "")),
            quote_type=str(data.get("type", "")),
            last=float(data.get("last") or 0),
            bid=float(data.get("bid") or 0),
            ask=float(data.get("ask") or 0),
            bid_size=int(data.get("bidsize") or 0),
            ask_size=int(data.get("asksize") or 0),
            volume=int(data.get("volume") or 0),
            open_interest=int(data.get("open_interest") or 0),
            underlying=str(data.get("underlying", "")),
            strike=float(data.get("strike") or 0),
            option_type=str(data.get("option_type", "")),
            expiration_date=str(data.get("expiration_date", "")),
            greeks=data.get("greeks") or {},
        )


def _opt_float(value: object) -> float | None:
    """Parse an optional float; None/empty stays None (distinguishes 'no limit')."""
    if value is None or value == "":
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        return None
