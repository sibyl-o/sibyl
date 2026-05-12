"""
IBKR response parsing and request building.

Converts between IBKR's ib_async objects and Sibyl's canonical dataclasses.
IBKR uses decimal dollar pricing — multiply by 100 for cents.

Asset class routing:
  - Equities:    secType="STK", exchange="SMART"
  - CME Futures: secType="FUT", exchange="CME"
  - ForecastEx:  secType="OPT", exchange="FORECASTX"
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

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


class IBKRAssetClass(StrEnum):
    """IBKR security types mapped to Sibyl asset classes."""

    EQUITY = "STK"
    FUTURES = "FUT"
    FORECASTEX = "OPT"  # ForecastEx contracts are OPT type on IBKR
    OPTION = "OPT"


# ---------------------------------------------------------------------------
# Price conversion
# ---------------------------------------------------------------------------


def _dollars_to_cents(price: float) -> int:
    """Convert IBKR dollar float to integer cents."""
    return round(price * 100)


def _cents_to_dollars(cents: int) -> float:
    """Convert integer cents to dollar float for IBKR."""
    return cents / 100.0


def _forecastex_to_cents(price: float) -> int:
    """Convert ForecastEx 0-1 price to Sibyl 1-99 cents.

    ForecastEx contracts trade 0.00-1.00 (dollar probability).
    Sibyl uses 1-99 (cent probability).
    """
    return max(1, min(99, round(price * 100)))


def _cents_to_forecastex(cents: int) -> float:
    """Convert Sibyl 1-99 cents to ForecastEx 0-1 price."""
    return cents / 100.0


# ---------------------------------------------------------------------------
# Status mapping
# ---------------------------------------------------------------------------


_STATUS_MAP: dict[str, OrderStatus] = {
    "Submitted": OrderStatus.OPEN,
    "PreSubmitted": OrderStatus.PENDING,
    "Filled": OrderStatus.FILLED,
    "Cancelled": OrderStatus.CANCELLED,
    "Inactive": OrderStatus.REJECTED,
    "PendingSubmit": OrderStatus.PENDING,
    "PendingCancel": OrderStatus.PENDING,
    "ApiPending": OrderStatus.PENDING,
    "ApiCancelled": OrderStatus.CANCELLED,
}


# ---------------------------------------------------------------------------
# Contract definitions for IBKR
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IBKRContractSpec:
    """Specification for building an ib_async Contract object.

    This is a pure dataclass — no ib_async dependency required.
    The client converts this to an ib_async.Contract when connecting.
    """

    symbol: str
    sec_type: str  # STK, FUT, OPT
    exchange: str  # SMART, CME, FORECASTX
    currency: str = "USD"
    last_trade_date: str = ""  # YYYYMMDD for futures/options
    multiplier: str = ""  # e.g., "5" for micro BTC futures
    strike: float = 0.0
    right: str = ""  # C or P for options


def equity_contract(symbol: str) -> IBKRContractSpec:
    """Create an equity contract spec."""
    return IBKRContractSpec(
        symbol=symbol,
        sec_type="STK",
        exchange="SMART",
    )


def futures_contract(
    symbol: str,
    expiry: str,
    exchange: str = "CME",
    multiplier: str = "",
) -> IBKRContractSpec:
    """Create a futures contract spec (e.g., micro BTC)."""
    return IBKRContractSpec(
        symbol=symbol,
        sec_type="FUT",
        exchange=exchange,
        last_trade_date=expiry,
        multiplier=multiplier,
    )


def forecastex_contract(symbol: str) -> IBKRContractSpec:
    """Create a ForecastEx prediction market contract spec.

    ForecastEx contracts appear as OPT type on exchange FORECASTX.
    """
    return IBKRContractSpec(
        symbol=symbol,
        sec_type="OPT",
        exchange="FORECASTX",
    )


# ---------------------------------------------------------------------------
# Response parsers
# ---------------------------------------------------------------------------


def parse_order_status(
    order_id: str,
    status_str: str,
    filled: float,
    remaining: float,
    avg_fill_price: float,
    contract_id: str = "",
    side_str: str = "BUY",
    limit_price: float = 0.0,
    is_forecastex: bool = False,
) -> Order:
    """Parse an IBKR order status update into a Sibyl Order."""
    side = Side.BUY if side_str.upper() == "BUY" else Side.SELL
    status = _STATUS_MAP.get(status_str, OrderStatus.PENDING)

    total_qty = round(filled + remaining)
    filled_qty = round(filled)

    if filled_qty > 0 and remaining > 0 and status == OrderStatus.OPEN:
        status = OrderStatus.PARTIAL

    price_converter = _forecastex_to_cents if is_forecastex else _dollars_to_cents
    price_cents = price_converter(limit_price)
    # Cancelled/rejected orders may have price 0 — clamp to 1 for Order validation.
    if price_cents < 1:
        price_cents = 1

    return Order(
        order_id=str(order_id),
        contract_id=contract_id,
        side=side,
        price_cents=price_cents,
        quantity=max(total_qty, 1),
        order_type=OrderType.LIMIT,
        status=status,
        filled_quantity=filled_qty,
        avg_fill_price_cents=price_converter(avg_fill_price),
        exchange_order_id=str(order_id),
    )


def _sectype_to_domain_assetclass(sec_type: str, exchange: str) -> tuple[str, str]:
    """Map IBKR (sec_type, exchange) to Sibyl (domain, asset_class).

    Mirrors the logic in :func:`parse_contract_details` so positions and
    contract metadata tag identically. Routing rules:

    * ``STK`` → equities / us_equity
    * ``OPT`` on ``FORECASTX`` → economics / prediction_market
    * ``OPT`` elsewhere → equities / us_option (single-name + index opts)
    * ``FUT`` → crypto / crypto_futures (Phase 1 venues are micro-BTC/ETH)
    * everything else → equities / equity (defensive default — the IBKRClient
      should never see CASH/CFD/BOND in its current scope)
    """
    if sec_type == "STK":
        return ("equities", "us_equity")
    if sec_type == "OPT":
        # Accept both spellings — schemas build contracts with "FORECASTX"
        # (the IBKR code per IB docs); some legacy code paths checked for
        # "FORECASTEX". Treat both as the same prediction-market venue.
        if exchange in ("FORECASTX", "FORECASTEX"):
            return ("economics", "prediction_market")
        return ("equities", "us_option")
    if sec_type == "FUT":
        return ("crypto", "crypto_futures")
    return ("equities", "equity")


def parse_position_data(
    contract_id: str,
    position: float,
    avg_cost: float,
    is_forecastex: bool = False,
    multiplier: int = 1,
    sec_type: str = "",
    exchange: str = "",
) -> Position:
    """Parse IBKR position data into a Sibyl Position.

    The ``multiplier`` parameter is passed through to ``Position.multiplier``
    (the Phase 0 hotfix field). Defaults to 1 so equity / ForecastEx /
    legacy callers see no change. Futures callers (Phase 1) look up the
    family multiplier from ``FuturesContractRegistry`` and pass it here.

    ``sec_type`` and ``exchange`` (Stream 5) drive the
    ``Position.domain`` + ``asset_class`` tagging via
    :func:`_sectype_to_domain_assetclass`. Defaults to empty strings so
    legacy callers that don't pass them get an untagged position
    (back-compat); the IBKRClient.get_positions path always passes them.
    """
    side = Side.BUY if position > 0 else Side.SELL
    qty = abs(round(position))
    price_converter = _forecastex_to_cents if is_forecastex else _dollars_to_cents

    domain, asset_class = (
        _sectype_to_domain_assetclass(sec_type, exchange) if sec_type else ("", "")
    )

    # Build kwargs and only include asset_class if the Position dataclass
    # accepts it (PR #18 in Stream 2 adds the field; this branch may be
    # merged ahead of or behind it). Using a kwargs dict keeps both
    # ordering possibilities working without conditional imports.
    kwargs: dict[str, object] = {
        "contract_id": contract_id,
        "side": side,
        "quantity": qty,
        "avg_entry_cents": price_converter(avg_cost),
        "multiplier": multiplier,
        "domain": domain,
    }
    try:
        return Position(asset_class=asset_class, **kwargs)  # type: ignore[call-arg,arg-type]
    except TypeError:
        # Position dataclass does not yet expose ``asset_class`` (pre-PR-18).
        # Fall back without it; downstream reconciler stashes it in extras.
        return Position(**kwargs)  # type: ignore[arg-type]


def parse_orderbook_data(
    contract_id: str,
    bids: list[tuple[float, float]],
    asks: list[tuple[float, float]],
    is_forecastex: bool = False,
) -> OrderBook:
    """Parse IBKR market depth into an OrderBook.

    Args:
        bids: List of (price, size) tuples, sorted desc by price.
        asks: List of (price, size) tuples, sorted asc by price.
    """
    price_converter = _forecastex_to_cents if is_forecastex else _dollars_to_cents

    return OrderBook(
        contract_id=contract_id,
        yes_bids=[
            OrderBookLevel(price_cents=price_converter(p), quantity=round(s)) for p, s in bids
        ],
        yes_asks=[
            OrderBookLevel(price_cents=price_converter(p), quantity=round(s)) for p, s in asks
        ],
    )


def parse_ticker_data(
    contract_id: str,
    bid: float,
    ask: float,
    last: float,
    volume: int,
    is_forecastex: bool = False,
) -> MarketData:
    """Parse IBKR ticker snapshot into MarketData."""
    price_converter = _forecastex_to_cents if is_forecastex else _dollars_to_cents

    return MarketData(
        contract_id=contract_id,
        last_price_cents=price_converter(last),
        yes_bid_cents=price_converter(bid),
        yes_ask_cents=price_converter(ask),
        volume_24h=volume,
        open_interest=0,
    )


def parse_contract_details(
    con_id: int,
    symbol: str,
    sec_type: str,
    exchange: str,
    long_name: str = "",
    expiry: str = "",
) -> Contract:
    """Parse IBKR contract details into a Sibyl Contract."""
    # Map IBKR sec type to domain and contract type
    if exchange == "FORECASTX":
        domain = "economics"  # default, overridden by parser
        ct = ContractType.CUSTOM
        asset_class = "prediction_market"
    elif sec_type == "FUT":
        domain = "crypto"
        ct = ContractType.FUTURES
        asset_class = "crypto_futures"
    else:
        domain = "equities"
        ct = ContractType.EQUITY
        asset_class = "equity"

    expiry_dt = None
    if expiry:
        try:
            expiry_dt = datetime.strptime(expiry, "%Y%m%d").replace(tzinfo=UTC)
        except ValueError:
            pass

    return Contract(
        contract_id=str(con_id),
        event_id=symbol,
        title=long_name or symbol,
        contract_type=ct,
        domain=domain,
        asset_class=asset_class,
        expiry=expiry_dt,
    )


def parse_execution(
    exec_id: str,
    order_id: str,
    contract_id: str,
    side_str: str,
    price: float,
    shares: float,
    commission: float,
    exec_time: float,
    is_forecastex: bool = False,
) -> Fill:
    """Parse an IBKR execution report into a Sibyl Fill."""
    side = Side.BUY if side_str.upper() in ("BOT", "BUY") else Side.SELL
    price_converter = _forecastex_to_cents if is_forecastex else _dollars_to_cents

    return Fill(
        fill_id=exec_id,
        order_id=str(order_id),
        contract_id=contract_id,
        side=side,
        price_cents=price_converter(price),
        quantity=round(shares),
        fee_cents=_dollars_to_cents(commission),
        executed_at=datetime.fromtimestamp(exec_time, tz=UTC) if exec_time else datetime.now(UTC),
    )
