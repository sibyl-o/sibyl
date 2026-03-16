"""Pydantic response validation models for crypto data fetchers.

Validates raw API responses before conversion to domain dataclasses.
On validation failure, rows are skipped with a warning log; if > 10%
of rows in a batch fail, an ERROR is emitted.

Usage in fetchers::

    from sibyl.domains.crypto.data.validation import (
        BinanceKline, validate_rows, ValidationStats,
    )

    raw_rows = resp.json()
    valid, stats = validate_rows(raw_rows, BinanceKline, source="binance_klines")
    # valid is list[BinanceKline]; stats tracks counts
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, TypeVar

from pydantic import BaseModel, field_validator, model_validator

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


# ── Validation stats ──────────────────────────────────────────


@dataclass
class ValidationStats:
    """Tracks validation results for a single fetch batch."""

    total_rows: int = 0
    valid_rows: int = 0
    invalid_rows: int = 0
    error_details: list[str] = field(default_factory=list)

    @property
    def failure_rate(self) -> float:
        """Fraction of rows that failed validation (0.0-1.0)."""
        if self.total_rows == 0:
            return 0.0
        return self.invalid_rows / self.total_rows


# ── Pydantic validation models ───────────────────────────────


class BinanceKline(BaseModel):
    """Validates a single Binance kline (candle) row.

    Binance returns klines as arrays:
        [open_time, open, high, low, close, volume, close_time, ...]

    We validate the first 6 fields.
    """

    timestamp_ms: int
    open: float
    high: float
    low: float
    close: float
    volume: float

    @field_validator("timestamp_ms")
    @classmethod
    def timestamp_positive(cls, v: int) -> int:
        if v <= 0:
            raise ValueError(f"timestamp must be positive, got {v}")
        return v

    @field_validator("open", "high", "low", "close")
    @classmethod
    def price_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError(f"price must be > 0, got {v}")
        return v

    @field_validator("volume")
    @classmethod
    def volume_non_negative(cls, v: float) -> float:
        if v < 0:
            raise ValueError(f"volume must be >= 0, got {v}")
        return v

    @model_validator(mode="after")
    def high_low_consistency(self) -> BinanceKline:
        if self.high < self.low:
            raise ValueError(f"high ({self.high}) < low ({self.low})")
        return self

    @classmethod
    def from_raw(cls, row: list[Any]) -> BinanceKline:
        """Create from a raw Binance kline array."""
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            rtype = type(row).__name__
            rlen = len(row) if isinstance(row, (list, tuple)) else "N/A"
            raise ValueError(
                f"Expected list with >= 6 elements,"
                f" got {rtype} len={rlen}"
            )
        return cls(
            timestamp_ms=int(row[0]),
            open=float(row[1]),
            high=float(row[2]),
            low=float(row[3]),
            close=float(row[4]),
            volume=float(row[5]),
        )


class FREDObservation(BaseModel):
    """Validates a single FRED API observation.

    FRED returns: {"date": "2024-01-02", "value": "13.50"}
    Missing values use "." as the value string.
    """

    date: str
    value: str

    @field_validator("date")
    @classmethod
    def date_format(cls, v: str) -> str:
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", v):
            raise ValueError(f"date must be YYYY-MM-DD, got {v!r}")
        return v

    @field_validator("value")
    @classmethod
    def value_numeric_or_missing(cls, v: str) -> str:
        if v == ".":
            return v  # FRED's missing-data sentinel is valid
        try:
            float(v)
        except (ValueError, TypeError):
            raise ValueError(f"value must be numeric or '.', got {v!r}")
        return v

    @property
    def is_missing(self) -> bool:
        return self.value == "."


class CoinMetricsRow(BaseModel):
    """Validates a single Coin Metrics timeseries row.

    Coin Metrics returns: {"time": "2024-01-02T00:00:00.000000000Z", "AdrActCnt": "12345"}
    """

    time: str
    metric_value: str | None = None

    @field_validator("time")
    @classmethod
    def time_iso_format(cls, v: str) -> str:
        # Accept ISO 8601 with optional nanoseconds and Z suffix
        if not re.match(r"^\d{4}-\d{2}-\d{2}T", v):
            raise ValueError(f"time must be ISO 8601, got {v!r}")
        return v

    @field_validator("metric_value")
    @classmethod
    def metric_numeric(cls, v: str | None) -> str | None:
        if v is None:
            return v
        try:
            float(v)
        except (ValueError, TypeError):
            raise ValueError(f"metric_value must be numeric, got {v!r}")
        return v

    @classmethod
    def from_raw(cls, row: dict[str, Any], metric_key: str) -> CoinMetricsRow:
        """Create from a raw Coin Metrics API row, extracting the named metric."""
        return cls(
            time=row.get("time", ""),
            metric_value=row.get(metric_key),
        )


class FearGreedEntry(BaseModel):
    """Validates a single Fear & Greed Index entry.

    API returns: {"value": "25", "value_classification": "...", "timestamp": "1700000000"}
    """

    value: str
    timestamp: str
    value_classification: str = ""

    @field_validator("value")
    @classmethod
    def value_in_range(cls, v: str) -> str:
        try:
            num = int(v)
        except (ValueError, TypeError):
            raise ValueError(f"value must be numeric, got {v!r}")
        if not (0 <= num <= 100):
            raise ValueError(f"value must be 0-100, got {num}")
        return v

    @field_validator("timestamp")
    @classmethod
    def timestamp_numeric(cls, v: str) -> str:
        try:
            ts = int(v)
        except (ValueError, TypeError):
            raise ValueError(f"timestamp must be numeric, got {v!r}")
        if ts <= 0:
            raise ValueError(f"timestamp must be positive, got {ts}")
        return v


class OKXFundingRateEntry(BaseModel):
    """Validates a single OKX funding rate entry."""

    fundingRate: str
    fundingTime: str

    @field_validator("fundingRate")
    @classmethod
    def rate_numeric(cls, v: str) -> str:
        try:
            float(v)
        except (ValueError, TypeError):
            raise ValueError(f"fundingRate must be numeric, got {v!r}")
        return v

    @field_validator("fundingTime")
    @classmethod
    def time_positive_ms(cls, v: str) -> str:
        try:
            ts = int(v)
        except (ValueError, TypeError):
            raise ValueError(f"fundingTime must be numeric ms, got {v!r}")
        if ts <= 0:
            raise ValueError(f"fundingTime must be positive, got {ts}")
        return v


class BybitFundingRateEntry(BaseModel):
    """Validates a single Bybit funding rate entry."""

    fundingRate: str
    fundingRateTimestamp: str

    @field_validator("fundingRate")
    @classmethod
    def rate_numeric(cls, v: str) -> str:
        try:
            float(v)
        except (ValueError, TypeError):
            raise ValueError(f"fundingRate must be numeric, got {v!r}")
        return v

    @field_validator("fundingRateTimestamp")
    @classmethod
    def time_positive_ms(cls, v: str) -> str:
        try:
            ts = int(v)
        except (ValueError, TypeError):
            raise ValueError(f"fundingRateTimestamp must be numeric ms, got {v!r}")
        if ts <= 0:
            raise ValueError(f"fundingRateTimestamp must be positive, got {ts}")
        return v


class OKXOpenInterestEntry(BaseModel):
    """Validates a single OKX open interest array row.

    OKX rubik returns: [ts_ms, oi_contracts, oi_coins, notional_value]
    """

    timestamp_ms: int
    oi_contracts: float

    @field_validator("timestamp_ms")
    @classmethod
    def timestamp_positive(cls, v: int) -> int:
        if v <= 0:
            raise ValueError(f"timestamp must be positive, got {v}")
        return v

    @field_validator("oi_contracts")
    @classmethod
    def oi_non_negative(cls, v: float) -> float:
        if v < 0:
            raise ValueError(f"oi must be >= 0, got {v}")
        return v

    @classmethod
    def from_raw(cls, row: list[Any]) -> OKXOpenInterestEntry:
        """Create from a raw OKX rubik array row."""
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            rlen = len(row) if isinstance(row, (list, tuple)) else "N/A"
            raise ValueError(
                f"Expected list with >= 2 elements,"
                f" got len={rlen}"
            )
        return cls(
            timestamp_ms=int(row[0]),
            oi_contracts=float(row[1]),
        )


class BybitOpenInterestEntry(BaseModel):
    """Validates a single Bybit open interest entry."""

    openInterest: str
    timestamp: str

    @field_validator("openInterest")
    @classmethod
    def oi_numeric_non_negative(cls, v: str) -> str:
        try:
            val = float(v)
        except (ValueError, TypeError):
            raise ValueError(f"openInterest must be numeric, got {v!r}")
        if val < 0:
            raise ValueError(f"openInterest must be >= 0, got {val}")
        return v

    @field_validator("timestamp")
    @classmethod
    def timestamp_positive_ms(cls, v: str) -> str:
        try:
            ts = int(v)
        except (ValueError, TypeError):
            raise ValueError(f"timestamp must be numeric ms, got {v!r}")
        if ts <= 0:
            raise ValueError(f"timestamp must be positive, got {ts}")
        return v


# ── Generic validation helper ────────────────────────────────


def validate_rows(
    raw_rows: list[Any],
    model: type[T],
    *,
    source: str = "",
    from_raw: bool = False,
    from_raw_kwargs: dict[str, Any] | None = None,
) -> tuple[list[T], ValidationStats]:
    """Validate a list of raw API rows against a pydantic model.

    Args:
        raw_rows: Raw API response rows (dicts, lists, etc.).
        model: Pydantic model class to validate against.
        source: Human-readable source name for log messages.
        from_raw: If True, use model.from_raw(row, **kwargs) instead of
                  model.model_validate(row).
        from_raw_kwargs: Extra kwargs to pass to from_raw().

    Returns:
        Tuple of (valid_models, ValidationStats).
    """
    stats = ValidationStats(total_rows=len(raw_rows))
    valid: list[T] = []
    kwargs = from_raw_kwargs or {}

    for i, row in enumerate(raw_rows):
        try:
            if from_raw and hasattr(model, "from_raw"):
                obj = model.from_raw(row, **kwargs)  # type: ignore[attr-defined]
            else:
                obj = model.model_validate(row)
            valid.append(obj)
            stats.valid_rows += 1
        except Exception as exc:
            stats.invalid_rows += 1
            detail = f"Row {i}: {exc}"
            stats.error_details.append(detail)
            logger.warning(
                "Validation failed [%s] row %d: %s",
                source,
                i,
                exc,
            )

    # Emit ERROR if failure rate exceeds 10%
    if stats.failure_rate > 0.10 and stats.total_rows > 0:
        logger.error(
            "High validation failure rate [%s]: %d/%d rows invalid (%.1f%%)",
            source,
            stats.invalid_rows,
            stats.total_rows,
            stats.failure_rate * 100,
        )

    return valid, stats
