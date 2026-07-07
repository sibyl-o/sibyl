"""Data classes for crypto price data."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class PriceBar:
    """Single OHLCV candle."""

    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True, slots=True)
class ContractSnapshot:
    """Point-in-time snapshot of a crypto binary contract on Kalshi."""

    ticker: str
    asset: str
    strike: int
    direction: str  # "above" or "below"
    expiry: datetime
    yes_bid: int | None
    yes_ask: int | None
    volume: int
    captured_at: datetime


@dataclass(frozen=True, slots=True)
class FundingRate:
    """Single funding rate observation from a perpetual swap."""

    timestamp: datetime
    rate: float  # Typically -0.001 to +0.003


@dataclass(frozen=True, slots=True)
class OpenInterestBar:
    """Aggregate open interest at a point in time."""

    timestamp: datetime
    oi: float  # USD notional


@dataclass(frozen=True, slots=True)
class VolPoint:
    """Historical volatility observation."""

    timestamp: datetime
    vol: float  # Annualized


@dataclass(frozen=True, slots=True)
class MacroPoint:
    """Single macro indicator observation from FRED."""

    timestamp: datetime
    value: float


@dataclass(frozen=True, slots=True)
class FearGreedPoint:
    """Fear & Greed Index observation from alternative.me."""

    timestamp: datetime
    value: int  # 0-100
    classification: str  # "Extreme Fear", "Fear", "Neutral", "Greed", "Extreme Greed"


@dataclass(frozen=True, slots=True)
class OnChainPoint:
    """Single on-chain metric observation from Blockchain.com."""

    timestamp: datetime
    value: float


@dataclass(frozen=True, slots=True)
class StablecoinSupplyPoint:
    """Stablecoin total supply observation from DeFi Llama."""

    timestamp: datetime
    total_supply_usd: float


@dataclass(frozen=True, slots=True)
class TVLPoint:
    """Total Value Locked observation from DeFi Llama."""

    timestamp: datetime
    tvl_usd: float


@dataclass(frozen=True, slots=True)
class OptionSummary:
    """Single option instrument summary from Deribit."""

    instrument_name: str
    strike: float
    expiry: datetime
    option_type: str  # "call" or "put"
    open_interest: float
    volume_24h: float
    mark_price: float
    underlying_price: float
    delta: float | None  # Greek from Deribit (or locally computed from mark_iv)
    gamma: float | None  # Greek from Deribit (or locally computed from mark_iv)
    vega: float | None  # Greek from Deribit (or locally computed from mark_iv)
    theta: float | None  # Greek from Deribit (or locally computed from mark_iv)
    mark_iv: float | None = None  # Deribit mark_iv in PERCENT (e.g. 65.0 == 65%)


@dataclass(frozen=True, slots=True)
class OptionsChain:
    """Aggregated options chain snapshot."""

    timestamp: datetime
    asset: str
    total_oi: float  # Total open interest (all strikes/expiries)
    max_pain_strike: float  # Strike where total option holder pain is maximized
    net_gamma: float  # Net dealer gamma estimate
    nearest_expiry: datetime | None  # Nearest option expiry
    put_call_oi_ratio: float  # Put OI / Call OI


@dataclass(frozen=True, slots=True)
class CoinMetricsPoint:
    """Single on-chain metric observation from Coin Metrics."""

    timestamp: datetime
    value: float


@dataclass(frozen=True, slots=True)
class ExchangeFlowPoint:
    """Exchange flow observation from CryptoQuant."""

    timestamp: datetime
    value: float
