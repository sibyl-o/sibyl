"""Fail-closed ForecastEx weather discovery until native product admission exists.

Official U products use Weather Underground daily summaries. Prefixing repository
Kalshi simulation IDs does not bind a native ForecastEx instrument or its rules.
The compatibility API returns an explicit unsupported status and no candidates.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sibyl.domains.weather.contract_generator import (
    _ACTIVE_CITIES,
)
from sibyl.domains.weather.parser import WeatherContractParser

if TYPE_CHECKING:
    from sibyl.domains.base import ContractMetadata
    from sibyl.exchanges.ibkr.client import IBKRClient

logger = logging.getLogger(__name__)

# ForecastEx prefix used by IBKRClient._infer_product()
FX_PREFIX = "FX-"


def kalshi_to_fx(kalshi_ticker: str) -> str:
    """Legacy string conversion only; this does not identify a ForecastEx instrument.

    KXHIGH-26JAN15-CHI-T35 → FX-KXHIGH-26JAN15-CHI-T35
    """
    return f"{FX_PREFIX}{kalshi_ticker}"


def fx_to_kalshi(fx_ticker: str) -> str:
    """Remove a legacy alias prefix; this does not validate venue semantics.

    FX-KXHIGH-26JAN15-CHI-T35 → KXHIGH-26JAN15-CHI-T35
    """
    if fx_ticker.upper().startswith(FX_PREFIX):
        return fx_ticker[len(FX_PREFIX) :]
    return fx_ticker


@dataclass
class ForecastExWeatherResult:
    """A discovered ForecastEx weather market."""

    ticker: str  # FX-KXHIGH-26JAN15-CHI-T35
    kalshi_ticker: str  # KXHIGH-26JAN15-CHI-T35 (for model compatibility)
    city: str
    target_date: str
    threshold: int | float
    contract_type: str
    parsed: ContractMetadata | None = None
    # Market data (populated when live IBKR data available)
    yes_bid: int | None = None
    yes_ask: int | None = None
    last_price: int | None = None
    volume: int = 0
    live_validated: bool = False  # True if confirmed on IBKR


@dataclass
class ForecastExWeatherSummary:
    """Summary of a ForecastEx weather scan."""

    unsupported_reason: str = "forecastex_weather_source_and_instrument_unverified"
    candidates_generated: int = 0
    live_validated: int = 0
    markets: list[ForecastExWeatherResult] = field(default_factory=list)
    scan_time: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def by_city(self) -> dict[str, list[ForecastExWeatherResult]]:
        groups: dict[str, list[ForecastExWeatherResult]] = {}
        for m in self.markets:
            groups.setdefault(m.city, []).append(m)
        return groups

    @property
    def by_type(self) -> dict[str, list[ForecastExWeatherResult]]:
        groups: dict[str, list[ForecastExWeatherResult]] = {}
        for m in self.markets:
            groups.setdefault(m.contract_type, []).append(m)
        return groups


class ForecastExWeatherScanner:
    """Retain discovery API while refusing unverified weather instruments."""

    def __init__(
        self,
        ibkr_client: IBKRClient | None = None,
        cities: list[str] | None = None,
    ) -> None:
        self._client = ibkr_client
        self._parser = WeatherContractParser()
        self._cities = cities or _ACTIVE_CITIES

    def generate_candidates(
        self,
        horizon_days: int = 7,
        as_of: datetime | None = None,
    ) -> list[ForecastExWeatherResult]:
        """Return no candidates until native product/source admission is implemented.

        Synthetic Kalshi candidates must not be presented as ForecastEx contracts.
        """
        logger.warning("ForecastEx weather requires native product/source admission; no candidates")
        return []

    async def scan(
        self,
        horizon_days: int = 7,
        as_of: datetime | None = None,
        validate_live: bool = True,
    ) -> ForecastExWeatherSummary:
        """Return explicit unsupported status without contacting the broker.

        Arguments remain accepted for caller compatibility; native instrument and
        Weather Underground source admission are not implemented.
        """
        # Do not qualify synthetic aliases or claim a fresh successful ingestion.
        self.generate_candidates(horizon_days=horizon_days, as_of=as_of)
        return ForecastExWeatherSummary()
