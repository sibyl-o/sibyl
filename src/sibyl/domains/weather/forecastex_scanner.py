"""Discover active weather prediction contracts on ForecastEx (via IBKR).

ForecastEx is IBKR's prediction market exchange. Unlike Kalshi (REST discovery),
ForecastEx requires socket-based IBKR queries. This scanner:
  1. Generates candidate weather contract IDs from the contract generator
  2. Maps them to ForecastEx format (FX- prefix)
  3. Optionally validates against live IBKR Gateway

Usage:
    # Offline (no Gateway needed):
    scanner = ForecastExWeatherScanner()
    candidates = scanner.generate_candidates(horizon_days=7)

    # Online (requires running IB Gateway):
    from sibyl.exchanges.ibkr.client import IBKRClient
    scanner = ForecastExWeatherScanner(ibkr_client=client)
    results = await scanner.scan()
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from sibyl.domains.weather.contract_generator import (
    _ACTIVE_CITIES,
    generate_paper_contracts,
)
from sibyl.domains.weather.parser import WeatherContractParser
from sibyl.monitoring.freshness_sidecar import write_last_check_sidecar

if TYPE_CHECKING:
    from sibyl.domains.base import ContractMetadata
    from sibyl.exchanges.ibkr.client import IBKRClient

logger = logging.getLogger(__name__)

# ForecastEx prefix used by IBKRClient._infer_product()
FX_PREFIX = "FX-"


def kalshi_to_fx(kalshi_ticker: str) -> str:
    """Convert a Kalshi weather ticker to ForecastEx format.

    KXHIGH-26JAN15-CHI-T35 → FX-KXHIGH-26JAN15-CHI-T35
    """
    return f"{FX_PREFIX}{kalshi_ticker}"


def fx_to_kalshi(fx_ticker: str) -> str:
    """Convert a ForecastEx weather ticker back to Kalshi format.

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
    """Scan ForecastEx for weather prediction contracts via IBKR.

    Works in two modes:
      - Offline: generates candidate FX-prefixed tickers from the contract
        generator (for paper trading, testing, and strategy development)
      - Online: validates candidates against live IBKR Gateway and fetches
        market data (requires running IB Gateway/TWS)
    """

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
        """Generate candidate ForecastEx weather contracts (offline).

        Uses the weather contract generator to produce Kalshi-format IDs,
        then maps them to FX- prefix format.
        """
        kalshi_ids = generate_paper_contracts(
            as_of=as_of,
            horizon_days=horizon_days,
            cities=self._cities,
        )

        results: list[ForecastExWeatherResult] = []
        for kid in kalshi_ids:
            parsed = self._parser.parse(kid)
            if parsed is None:
                continue
            # These are THRESHOLD contracts, not a Kalshi partition: the generator mints a
            # pure-T ladder, and the model must price each leg as P(high > t) / P(low < t)
            # rather than as a cell (which it would refuse: a pure-T ladder is not a
            # partition). Stamped HERE, where the contract is minted, so no downstream caller
            # has to remember it. A fresh `extra` dict — the parser's is never shared.
            #
            # Venue facts, 2026-09-19, SECONDARY sources only (the ForecastEx DH terms PDF
            # returned 404): Daily High is a ladder of "Greater than X" contracts at 1F
            # steps, settled on the NWS Climatological Report maximum, whole degrees. That
            # supports the daily_high direction. No source found a ForecastEx daily LOW
            # contract at all, so the daily_low legs here may price no listed instrument
            # [UNVERIFIED].
            parsed = replace(parsed, extra={**parsed.extra, "contract_geometry": "threshold"})

            fx_ticker = kalshi_to_fx(kid)
            results.append(
                ForecastExWeatherResult(
                    ticker=fx_ticker,
                    kalshi_ticker=kid,
                    city=parsed.extra.get("city", "?"),
                    target_date=parsed.extra.get("target_date", ""),
                    threshold=parsed.extra.get("threshold", 0),
                    contract_type=parsed.contract_type,
                    parsed=parsed,
                )
            )

        logger.info(
            "ForecastEx weather: generated %d candidates for %d cities, %d days",
            len(results),
            len(self._cities),
            horizon_days,
        )
        return results

    async def scan(
        self,
        horizon_days: int = 7,
        as_of: datetime | None = None,
        validate_live: bool = True,
    ) -> ForecastExWeatherSummary:
        """Scan for ForecastEx weather contracts.

        Args:
            horizon_days: Days ahead to generate candidates.
            as_of: Current time (defaults to now UTC).
            validate_live: If True and IBKR client available, validate against
                live Gateway and fetch market data.

        Returns:
            ForecastExWeatherSummary with candidates and optional live data.
        """
        candidates = self.generate_candidates(
            horizon_days=horizon_days,
            as_of=as_of,
        )

        summary = ForecastExWeatherSummary(
            candidates_generated=len(candidates),
        )

        if validate_live and self._client is not None:
            # Validate candidates against live IBKR
            for result in candidates:
                try:
                    market_data = await self._client.get_market_data(result.ticker)
                    result.yes_bid = market_data.yes_bid_cents
                    result.yes_ask = market_data.yes_ask_cents
                    result.last_price = market_data.last_price_cents
                    result.volume = market_data.volume_24h
                    result.live_validated = True
                    summary.live_validated += 1
                except Exception:
                    # Contract doesn't exist on ForecastEx or Gateway issue
                    logger.debug("ForecastEx contract not found: %s", result.ticker)
                    continue

            # Only include live-validated contracts
            summary.markets = [r for r in candidates if r.live_validated]
        else:
            # Offline mode: include all candidates
            summary.markets = candidates

        logger.info(
            "ForecastEx weather scan: %d candidates, %d live-validated",
            summary.candidates_generated,
            summary.live_validated,
        )
        # Mark this ingest cycle as fresh — see audit D2 / Phase B #21.
        write_last_check_sidecar(
            Path("data/weather"),
            source="forecastex_scanner",
            universe_size=summary.candidates_generated,
            tickers_with_signals=summary.live_validated,
        )
        return summary
