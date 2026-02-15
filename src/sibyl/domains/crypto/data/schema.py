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
