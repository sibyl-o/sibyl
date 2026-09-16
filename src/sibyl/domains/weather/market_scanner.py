"""Discover active weather contracts on Kalshi.

Scans KXHIGH and KXLOW series to find active temperature markets.

Usage:
    scanner = WeatherMarketScanner(kalshi_client)
    results = await scanner.scan()
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sibyl.domains.weather.parser import WeatherContractParser
from sibyl.monitoring.freshness_sidecar import write_last_check_sidecar

if TYPE_CHECKING:
    from sibyl.domains.base import ContractMetadata
    from sibyl.exchanges.kalshi.client import KalshiClient

logger = logging.getLogger(__name__)

# Kalshi weather series tickers
WEATHER_SERIES = ["KXHIGH", "KXLOW", "KXSNOW", "KXRAIN"]


@dataclass
class WeatherScanResult:
    """A discovered weather market."""

    ticker: str
    title: str
    city: str
    target_date: str = ""
    threshold: int | float = 0
    contract_type: str = ""
    yes_bid: int | None = None
    yes_ask: int | None = None
    volume: int = 0
    open_interest: int = 0
    parsed: ContractMetadata | None = None
    min_edge: float | None = None
    min_hours_to_expiry: float | None = None


@dataclass
class WeatherScanSummary:
    """Summary of a weather market scan."""

    events_searched: int = 0
    markets_found: int = 0
    markets_parsed: int = 0
    markets: list[WeatherScanResult] = field(default_factory=list)

    @property
    def by_city(self) -> dict[str, list[WeatherScanResult]]:
        groups: dict[str, list[WeatherScanResult]] = {}
        for m in self.markets:
            groups.setdefault(m.city, []).append(m)
        return groups

    @property
    def by_type(self) -> dict[str, list[WeatherScanResult]]:
        groups: dict[str, list[WeatherScanResult]] = {}
        for m in self.markets:
            groups.setdefault(m.contract_type, []).append(m)
        return groups


class WeatherMarketScanner:
    """Scan Kalshi for active weather binary contracts."""

    def __init__(self, client: KalshiClient) -> None:
        self._client = client
        self._parser = WeatherContractParser()

    async def scan(
        self,
        *,
        status: str | None = "open",
        series: list[str] | None = None,
    ) -> WeatherScanSummary:
        """Scan weather series for active markets.

        Args:
            status: Market status filter ("open", "closed", None for all).
            series: Series tickers to scan. Defaults to WEATHER_SERIES.

        Returns:
            WeatherScanSummary with all discovered markets.
        """
        series = series or WEATHER_SERIES
        summary = WeatherScanSummary()

        for series_ticker in series:
            try:
                events = await self._client.get_events(
                    series_ticker=series_ticker,
                    status=status,
                )
            except Exception:
                logger.warning("Failed to fetch events for %s", series_ticker)
                continue

            for event in events:
                summary.events_searched += 1
                event_ticker = event.get("event_ticker", "")

                try:
                    markets = await self._client.get_markets(
                        event_ticker=event_ticker,
                        status=status,
                    )
                except Exception:
                    logger.warning("Failed to fetch markets for %s", event_ticker)
                    continue

                for mkt in markets:
                    result = self._parse_market(mkt)
                    if result:
                        summary.markets.append(result)
                        summary.markets_found += 1
                        if result.parsed:
                            summary.markets_parsed += 1

        logger.info(
            "Weather scan: %d events, %d markets (%d parsed)",
            summary.events_searched,
            summary.markets_found,
            summary.markets_parsed,
        )
        # Mark this ingest cycle as fresh — see audit D2 / Phase B #21.
        # Weather has no dedicated ingest timer; sidecar lets the freshness
        # panel credit a healthy scan even when no per-market data lands.
        write_last_check_sidecar(
            Path("data/weather"),
            source="kalshi_scanner",
            universe_size=summary.events_searched,
            tickers_with_signals=summary.markets_parsed,
            global_records_seen=summary.markets_found,
        )
        return summary

    def _parse_market(self, mkt: dict[str, Any]) -> WeatherScanResult | None:
        """Parse a Kalshi market dict into a WeatherScanResult."""
        ticker = mkt.get("ticker", "")
        if not self._parser.can_handle(ticker):
            return None

        from sibyl.domains.weather.contract_geometry import register_market

        register_market(mkt)
        parsed = self._parser.parse(ticker)
        city = parsed.extra.get("city", "?") if parsed else "?"
        target_date = parsed.extra.get("target_date", "") if parsed else ""
        threshold = parsed.extra.get("threshold", 0) if parsed else 0
        contract_type = parsed.contract_type if parsed else ""

        return WeatherScanResult(
            ticker=ticker,
            title=mkt.get("title", mkt.get("subtitle", "")),
            city=city,
            target_date=target_date,
            threshold=threshold,
            contract_type=contract_type,
            yes_bid=mkt.get("yes_bid"),
            yes_ask=mkt.get("yes_ask"),
            volume=mkt.get("volume", 0),
            open_interest=mkt.get("open_interest", 0),
            parsed=parsed,
        )
