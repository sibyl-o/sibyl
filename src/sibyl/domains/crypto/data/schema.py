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
