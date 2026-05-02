"""Discriminated instrument model for spot, equity, options, futures, perps,
and binary prediction-market contracts.

Mirrors the OCaml ``ocaml/lib/contract/instrument.ml`` sum type so the IPC
bridge can serialize a position once and have both sides agree on the wire
format. The Python side previously expressed instrument identity only via
``Contract.contract_type`` (a flat enum) plus implicit conventions in each
exchange client. That worked while every domain was a binary-outcome
prediction market or a 1:1 cash equity, but breaks the moment a contract
has a non-unit point value (any future, any option) or a funding interval
(any perpetual swap).

This module is purely additive. Nothing in the existing seven domains is
required to construct an ``Instrument``; ``Position`` still functions with
``instrument=None`` and the legacy P&L formula. The new variants exist to
power the futures expansion (ADR-003) and to bring the Python model up to
the OCaml side's expressiveness.

Variants:
    * ``SpotInstrument``      — crypto spot (Kraken BTC/USD)
    * ``EquityInstrument``    — equity / ETF (AAPL, SPY)
    * ``OptionInstrument``    — equity / index option (SPY 500C 2026-06-19)
    * ``FutureInstrument``    — dated futures contract (ESM26, ZNH26)
    * ``PerpInstrument``      — perpetual swap (Bybit BTCUSDT, Deribit BTC-PERP)
    * ``BinaryInstrument``    — Kalshi / Polymarket prediction-market contract

All monetary fields stored in cents (project-wide invariant). The
``multiplier_cents`` field on ``FutureInstrument`` is documented as
"cents-of-USD-P&L per cent-of-price-delta per contract" — for ES that is
50 (since $50/index-point × 100 cents = 5000 cents/point ÷ 100 cents/cent
of price = 50). See module-level docstring for the full encoding.

Schema versioning: this module tracks the IPC schema version declared in
``src/sibyl/ipc/schema_versions.py``. Both Python and OCaml sides validate
against ``configs/instrument_schema.json`` and refuse cross-version
deserialization.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, time
from enum import StrEnum
from typing import Any, Literal

# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class Exchange(StrEnum):
    """Exchange / venue identifier.

    Includes prediction-market, equity, futures, and crypto venues. The
    string value is the canonical lower-case identifier used in
    ``Instrument`` JSON serialization and in the ``instrument_id`` PK.
    """

    # Prediction markets
    KALSHI = "kalshi"
    POLYMARKET = "polymarket"
    FORECASTEX = "forecastex"
    # Equity / ETF / options
    ALPACA = "alpaca"
    PUBLIC = "public"
    IBKR = "ibkr"
    # Crypto spot
    KRAKEN = "kraken"
    COINBASE = "coinbase"
    # Crypto perps / derivatives
    BYBIT = "bybit"
    DERIBIT = "deribit"
    # Futures venues (CME Group umbrella + ICE)
    CME = "cme"
    CBOT = "cbot"
    NYMEX = "nymex"
    COMEX = "comex"
    ICE = "ice"
    GLOBEX = "globex"
    CFE = "cfe"  # Cboe Futures Exchange (VX)


class Currency(StrEnum):
    """Quote / margin currency."""

    USD = "USD"
    EUR = "EUR"
    GBP = "GBP"
    JPY = "JPY"
    BTC = "BTC"
    ETH = "ETH"


class SettlementType(StrEnum):
    """How a futures contract settles at expiry."""

    PHYSICAL = "physical"  # Treasuries, crude (delivery)
    CASH = "cash"  # Equity index, VIX (cash settlement)


class InstrumentKind(StrEnum):
    """Discriminator tag matching the OCaml ``instrument`` sum type."""

    SPOT = "spot"
    EQUITY = "equity"
    OPTION = "option"
    FUTURE = "future"
    PERP = "perp"
    BINARY = "binary"


# ---------------------------------------------------------------------------
# Trading hours
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TradingHours:
    """Trading session windows, all in UTC minutes-since-midnight.

    Equity index futures (ES) trade nearly 24h with a brief maintenance
    break; Treasuries and energy have similar coverage. The two windows
    distinguish regular trading hours (RTH, where most volume sits) from
    the extended overnight session (ETH).
    """

    rth_open_minutes_utc: int  # ES RTH = 14:30 UTC = 870
    rth_close_minutes_utc: int  # ES RTH close = 21:00 UTC = 1260
    eth_open_minutes_utc: int  # nearly 24h coverage
    eth_close_minutes_utc: int
    has_overnight: bool = True
    daily_settle_minutes_utc: int = 1260  # When the daily MTM mark is published


# ---------------------------------------------------------------------------
# Variants
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SpotInstrument:
    """Crypto / FX spot market position (Kraken BTC/USD, etc.)."""

    symbol: str
    exchange: Exchange
    quote_currency: Currency = Currency.USD
    tick_size_cents: int = 1
    kind: Literal[InstrumentKind.SPOT] = InstrumentKind.SPOT


@dataclass(frozen=True)
class EquityInstrument:
    """Equity or ETF position (AAPL, SPY)."""

    ticker: str
    exchange: Exchange
    tick_size_cents: int = 1
    is_etf: bool = False
    kind: Literal[InstrumentKind.EQUITY] = InstrumentKind.EQUITY


@dataclass(frozen=True)
class OptionInstrument:
    """Equity or index option (SPY 500C 2026-06-19)."""

    underlying: str
    strike_cents: int
    option_type: Literal["call", "put"]
    expiry: date
    multiplier: int = 100  # Standard equity option = 100 shares
    style: Literal["american", "european"] = "american"
    exchange: Exchange = Exchange.IBKR
    kind: Literal[InstrumentKind.OPTION] = InstrumentKind.OPTION


@dataclass(frozen=True)
class FutureInstrument:
    """Dated futures contract — ES, NQ, ZB, ZN, CL, GC, 6E, VX, etc.

    The ``multiplier_cents`` field encodes "cents of dollar P&L per cent
    of price delta per contract." For ES with a $50/index-point multiplier:
    a 1-cent index move (= $0.01 in the index) yields $0.50 = 50 cents of
    P&L per contract, so ``multiplier_cents = 50``.

    Equivalently: ``P&L_cents = price_delta_cents * quantity * multiplier_cents``.

    This makes the integer arithmetic in ``Position.unrealized_pnl_cents``
    exact for any contract whose dollar-per-point value, multiplied by 100,
    is an integer. ES (50), NQ (20), MNQ (2), MES (5), ZN (1000), ZB (1000),
    6E (12.5 → 1250), VX (1000), CL (1000), GC (100), and most other CME
    contracts are all integer in this scheme. Crypto micros (MBT, MET) have
    fractional point values ($0.10/BTC) and require either price-unit
    rescaling or a follow-up to introduce a (numerator, denominator) pair;
    they are deliberately excluded from the Phase 0 seed registry.

    The redundant ``point_value_cents`` field exists for downstream
    consumers (notional calculators, margin estimators) that prefer to
    think in raw dollar-per-point units. In standard cases it equals
    ``multiplier_cents``.
    """

    root: str  # "ES", "NQ", "ZN", ...
    contract_month: str  # CME month code: "M26" = June 2026
    underlying: str  # "S&P 500", "10-Year Treasury Note"
    exchange: Exchange
    expiry_date: date
    multiplier_cents: int
    tick_size_cents: int
    point_value_cents: int
    first_notice_day: date | None = None  # Physical-delivery contracts only
    last_trading_day: date | None = None
    contract_size: int = 1
    settlement_type: SettlementType = SettlementType.CASH
    quote_currency: Currency = Currency.USD
    margin_currency: Currency = Currency.USD
    trading_hours: TradingHours | None = None
    kind: Literal[InstrumentKind.FUTURE] = InstrumentKind.FUTURE


@dataclass(frozen=True)
class PerpInstrument:
    """Perpetual swap — Bybit BTCUSDT, Deribit BTC-PERP, etc.

    Perpetuals do not expire. Funding rates are exchanged between longs
    and shorts at fixed intervals (typically 8h on Bybit) to anchor the
    perp price to spot. ``contract_size_cents`` represents notional per
    contract: linear USDT-margined perps have $1 = 100¢ notional per
    contract, inverse contracts (BTC-margined) have variable notional.
    """

    underlying: str
    exchange: Exchange
    funding_interval_seconds: int = 28_800  # 8h default (Bybit)
    max_leverage: int = 50
    contract_size_cents: int = 100
    tick_size_cents: int = 1
    margin_currency: Currency = Currency.USD
    quote_currency: Currency = Currency.USD
    is_inverse: bool = False
    kind: Literal[InstrumentKind.PERP] = InstrumentKind.PERP


@dataclass(frozen=True)
class BinaryInstrument:
    """Kalshi / Polymarket prediction-market contract.

    Kept thin because the existing prediction-market code already carries
    contract metadata via ``Contract`` and ``MarketData``. ``BinaryInstrument``
    exists primarily so the discriminated union covers the existing seven
    domains; new code paths can pattern-match on ``kind`` without falling
    into a default branch.
    """

    contract_id: str
    exchange: Exchange
    domain: str = ""
    kind: Literal[InstrumentKind.BINARY] = InstrumentKind.BINARY


# ---------------------------------------------------------------------------
# Union type alias
# ---------------------------------------------------------------------------


Instrument = (
    SpotInstrument
    | EquityInstrument
    | OptionInstrument
    | FutureInstrument
    | PerpInstrument
    | BinaryInstrument
)


# ---------------------------------------------------------------------------
# Canonical instrument_id construction
# ---------------------------------------------------------------------------


def instrument_id(instrument: Instrument) -> str:
    """Return a canonical, stable identifier for any Instrument.

    Format: ``{kind}:{exchange}:{symbol-or-locator}``. Used as the primary
    key in the ``instruments`` table (Alembic migration 013) and as the
    cache key in ``FuturesContractRegistry``. Stable across process
    restarts and across Python/OCaml boundaries.
    """
    if isinstance(instrument, SpotInstrument):
        return f"spot:{instrument.exchange.value}:{instrument.symbol}"
    if isinstance(instrument, EquityInstrument):
        return f"equity:{instrument.exchange.value}:{instrument.ticker}"
    if isinstance(instrument, OptionInstrument):
        side = "C" if instrument.option_type == "call" else "P"
        expiry_str = instrument.expiry.strftime("%Y%m%d")
        return (
            f"option:{instrument.exchange.value}:"
            f"{instrument.underlying}:{expiry_str}:{side}{instrument.strike_cents}"
        )
    if isinstance(instrument, FutureInstrument):
        return f"future:{instrument.exchange.value}:{instrument.root}{instrument.contract_month}"
    if isinstance(instrument, PerpInstrument):
        return f"perp:{instrument.exchange.value}:{instrument.underlying}"
    if isinstance(instrument, BinaryInstrument):
        return f"binary:{instrument.exchange.value}:{instrument.contract_id}"
    raise TypeError(f"Unrecognized instrument variant: {type(instrument).__name__}")


# ---------------------------------------------------------------------------
# JSON serialization (round-trip with OCaml)
# ---------------------------------------------------------------------------


def to_dict(instrument: Instrument) -> dict[str, Any]:
    """Serialize an ``Instrument`` to a JSON-safe dict.

    All ``date``/``datetime`` fields are emitted as ISO 8601 strings; enum
    values use their underlying string. The output is consumable by the
    OCaml side (``ocaml/lib/ipc/instrument_codec.ml``) provided both sides
    are at the same schema version (``src/sibyl/ipc/schema_versions.py``).
    """
    raw = asdict(instrument)
    return {k: _coerce_for_json(v) for k, v in raw.items()}


def _coerce_for_json(value: Any) -> Any:
    if isinstance(value, (date, datetime, time)):
        return value.isoformat()
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, dict):
        return {k: _coerce_for_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_coerce_for_json(v) for v in value]
    return value


def from_dict(data: dict[str, Any]) -> Instrument:
    """Deserialize an ``Instrument`` from a dict produced by ``to_dict``.

    Dispatches on the ``kind`` field. Raises ``ValueError`` if ``kind`` is
    missing, unknown, or if any required field is absent.
    """
    if "kind" not in data:
        raise ValueError("Instrument dict missing required 'kind' field")
    kind = InstrumentKind(data["kind"])
    payload = {k: v for k, v in data.items() if k != "kind"}
    if kind == InstrumentKind.SPOT:
        return SpotInstrument(
            symbol=payload["symbol"],
            exchange=Exchange(payload["exchange"]),
            quote_currency=Currency(payload.get("quote_currency", "USD")),
            tick_size_cents=int(payload.get("tick_size_cents", 1)),
        )
    if kind == InstrumentKind.EQUITY:
        return EquityInstrument(
            ticker=payload["ticker"],
            exchange=Exchange(payload["exchange"]),
            tick_size_cents=int(payload.get("tick_size_cents", 1)),
            is_etf=bool(payload.get("is_etf", False)),
        )
    if kind == InstrumentKind.OPTION:
        return OptionInstrument(
            underlying=payload["underlying"],
            strike_cents=int(payload["strike_cents"]),
            option_type=payload["option_type"],
            expiry=date.fromisoformat(payload["expiry"]),
            multiplier=int(payload.get("multiplier", 100)),
            style=payload.get("style", "american"),
            exchange=Exchange(payload.get("exchange", "ibkr")),
        )
    if kind == InstrumentKind.FUTURE:
        return FutureInstrument(
            root=payload["root"],
            contract_month=payload["contract_month"],
            underlying=payload["underlying"],
            exchange=Exchange(payload["exchange"]),
            expiry_date=date.fromisoformat(payload["expiry_date"]),
            multiplier_cents=int(payload["multiplier_cents"]),
            tick_size_cents=int(payload["tick_size_cents"]),
            point_value_cents=int(payload["point_value_cents"]),
            first_notice_day=(
                date.fromisoformat(payload["first_notice_day"])
                if payload.get("first_notice_day")
                else None
            ),
            last_trading_day=(
                date.fromisoformat(payload["last_trading_day"])
                if payload.get("last_trading_day")
                else None
            ),
            contract_size=int(payload.get("contract_size", 1)),
            settlement_type=SettlementType(payload.get("settlement_type", "cash")),
            quote_currency=Currency(payload.get("quote_currency", "USD")),
            margin_currency=Currency(payload.get("margin_currency", "USD")),
            trading_hours=_trading_hours_from_dict(payload.get("trading_hours")),
        )
    if kind == InstrumentKind.PERP:
        return PerpInstrument(
            underlying=payload["underlying"],
            exchange=Exchange(payload["exchange"]),
            funding_interval_seconds=int(payload.get("funding_interval_seconds", 28_800)),
            max_leverage=int(payload.get("max_leverage", 50)),
            contract_size_cents=int(payload.get("contract_size_cents", 100)),
            tick_size_cents=int(payload.get("tick_size_cents", 1)),
            margin_currency=Currency(payload.get("margin_currency", "USD")),
            quote_currency=Currency(payload.get("quote_currency", "USD")),
            is_inverse=bool(payload.get("is_inverse", False)),
        )
    if kind == InstrumentKind.BINARY:
        return BinaryInstrument(
            contract_id=payload["contract_id"],
            exchange=Exchange(payload["exchange"]),
            domain=payload.get("domain", ""),
        )
    raise ValueError(f"Unknown instrument kind: {kind}")


def _trading_hours_from_dict(data: dict[str, Any] | None) -> TradingHours | None:
    if data is None:
        return None
    return TradingHours(
        rth_open_minutes_utc=int(data["rth_open_minutes_utc"]),
        rth_close_minutes_utc=int(data["rth_close_minutes_utc"]),
        eth_open_minutes_utc=int(data["eth_open_minutes_utc"]),
        eth_close_minutes_utc=int(data["eth_close_minutes_utc"]),
        has_overnight=bool(data.get("has_overnight", True)),
        daily_settle_minutes_utc=int(data.get("daily_settle_minutes_utc", 1260)),
    )


# ---------------------------------------------------------------------------
# P&L computation per variant (instrument-aware)
# ---------------------------------------------------------------------------


def compute_pnl_cents(
    instrument: Instrument,
    *,
    side_sign: int,  # +1 long, -1 short
    quantity: int,
    avg_entry_cents: int,
    mark_cents: int,
) -> int:
    """Return P&L in cents for a position with the given instrument.

    ``side_sign`` is +1 for long (BUY/YES) and -1 for short (SELL/NO).
    ``Position.unrealized_pnl_cents`` will dispatch to this helper once
    ``Position.instrument`` is populated; until then the existing
    multiplier-aware formula on Position itself handles legacy positions.
    """
    delta_cents = (mark_cents - avg_entry_cents) * side_sign
    if isinstance(instrument, FutureInstrument):
        return delta_cents * quantity * instrument.multiplier_cents
    if isinstance(instrument, OptionInstrument):
        return delta_cents * quantity * instrument.multiplier
    if isinstance(instrument, PerpInstrument):
        # Linear (USDT-margined) perps: P&L = delta * quantity * contract_size_in_cents / 100
        # Inverse perps need different math (P&L denominated in base coin) — flagged as
        # a TODO for Phase 2b when Bybit is wired as a full MarketClient.
        if instrument.is_inverse:
            raise NotImplementedError(
                "Inverse perp P&L requires base-coin-denominated math; "
                "deferred to Phase 2b BybitMarketClient adapter"
            )
        return delta_cents * quantity * instrument.contract_size_cents // 100
    # Spot, equity, binary all use the unit-multiplier legacy formula.
    return delta_cents * quantity
