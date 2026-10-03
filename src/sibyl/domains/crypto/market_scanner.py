"""Discover active crypto binary contracts on Kalshi.

Scans KXBTC and KXETH series to find active markets with pricing.

Usage:
    scanner = CryptoMarketScanner(kalshi_client)
    results = await scanner.scan()
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sibyl.domains.crypto.parser import CryptoContractParser

if TYPE_CHECKING:
    from sibyl.domains.base import ContractMetadata
    from sibyl.exchanges.kalshi.client import KalshiClient

logger = logging.getLogger(__name__)

# Kalshi crypto series tickers (KXBTCD = daily BTC, highest volume)
CRYPTO_SERIES = ["KXBTC", "KXBTCD", "KXETH"]


@dataclass
class CryptoScanResult:
    """A discovered crypto market."""

    ticker: str
    title: str
    asset: str
    yes_bid: int | None = None
    yes_ask: int | None = None
    volume: int | None = 0  # None: the venue sent no readable count (#2473)
    open_interest: int | None = 0
    parsed: ContractMetadata | None = None


@dataclass
class CryptoScanSummary:
    """Summary of a crypto market scan."""

    events_searched: int = 0
    markets_found: int = 0
    markets_parsed: int = 0
    markets: list[CryptoScanResult] = field(default_factory=list)

    @property
    def by_asset(self) -> dict[str, list[CryptoScanResult]]:
        groups: dict[str, list[CryptoScanResult]] = {}
        for m in self.markets:
            groups.setdefault(m.asset, []).append(m)
        return groups


class CryptoMarketScanner:
    """Scan Kalshi for active crypto binary contracts."""

    def __init__(self, client: KalshiClient) -> None:
        self._client = client
        self._parser = CryptoContractParser()

    async def scan(
        self,
        *,
        status: str | None = "open",
        series: list[str] | None = None,
    ) -> CryptoScanSummary:
        """Scan crypto series for active markets.

        Args:
            status: Market status filter ("open", "closed", None for all).
            series: Series tickers to scan. Defaults to CRYPTO_SERIES.

        Returns:
            CryptoScanSummary with all discovered markets.
        """
        series = series or CRYPTO_SERIES
        summary = CryptoScanSummary()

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
            "Crypto scan: %d events, %d markets (%d parsed)",
            summary.events_searched,
            summary.markets_found,
            summary.markets_parsed,
        )
        return summary

    async def scan_series(self, series_ticker: str) -> list[CryptoScanResult]:
        """Scan a single series ticker for markets."""
        results: list[CryptoScanResult] = []
        try:
            events = await self._client.get_events(
                series_ticker=series_ticker,
                status="open",
            )
        except Exception:
            logger.warning("Failed to fetch events for %s", series_ticker)
            return results

        for event in events:
            try:
                markets = await self._client.get_markets(
                    event_ticker=event.get("event_ticker", ""),
                    status="open",
                )
            except Exception:
                continue

            for mkt in markets:
                result = self._parse_market(mkt)
                if result:
                    results.append(result)

        return results

    def _parse_market(self, mkt: dict[str, Any]) -> CryptoScanResult | None:
        """Parse a Kalshi market dict into a CryptoScanResult.

        Parses from the MARKET OBJECT, not the ticker string: the object is the
        thing the venue served, so its ``strike_type`` is the only statement of
        which side settles YES (#2283). ``parsed`` is ``None`` — and the result
        does not count towards ``markets_parsed`` — for a market the venue sent
        without one.

        ``asset`` falls back to the ticker-string label so an unparsed row still
        groups under its asset in ``by_asset``; that label is in the ticker and
        carries no directional claim.
        """
        ticker = mkt.get("ticker", "")
        if not self._parser.can_handle(ticker):
            return None

        parsed = self._parser.parse_from_market(mkt)
        if parsed is not None:
            asset = parsed.extra.get("asset", "?")
        else:
            labels = self._parser.parse_expiry_fields(ticker)
            asset = (labels or {}).get("asset", "?")

        return CryptoScanResult(
            ticker=ticker,
            title=mkt.get("title", mkt.get("subtitle", "")),
            asset=asset,
            yes_bid=mkt.get("yes_bid"),
            yes_ask=mkt.get("yes_ask"),
            volume=mkt.get("volume", 0),
            open_interest=mkt.get("open_interest", 0),
            parsed=parsed,
        )
