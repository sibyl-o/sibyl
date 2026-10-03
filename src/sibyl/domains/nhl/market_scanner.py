"""NHL market scanner — discovers NHL contracts on Kalshi.

Searches across multiple series tickers (KXNHLGAME, KXNHL) and groups
results by market type. Works during both the season (game markets)
and off-season (futures).

Usage:
    from sibyl.domains.nhl.market_scanner import NHLMarketScanner

    scanner = NHLMarketScanner(client)
    results = await scanner.scan()
    for r in results:
        print(r.ticker, r.title, r.market_group)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from sibyl.domains.base import ContractMetadata
from sibyl.domains.nhl.parser import NHLContractParser
from sibyl.exchanges.kalshi.client import KalshiClient

logger = logging.getLogger(__name__)

# Series tickers known to carry NHL markets on Kalshi.
NHL_SERIES_TICKERS: list[str] = [
    "KXNHLGAME",  # Game-level (moneyline, puck line, totals)
    "KXNHL",  # Futures (Stanley Cup, conference, division)
]


@dataclass
class NHLScanResult:
    """A single market discovered by the scanner."""

    ticker: str
    event_ticker: str
    title: str
    status: str
    market_type: str
    yes_bid: int
    yes_ask: int
    last_price: int
    volume: int | None  # None: the venue sent no readable count (#2473)
    open_interest: int | None
    expiry: str | None
    market_group: str  # "game", "futures", "unknown"
    parsed: ContractMetadata | None = None  # Set if parser can handle it


@dataclass
class NHLScanSummary:
    """Summary of a market scan."""

    markets: list[NHLScanResult] = field(default_factory=list)
    events_searched: int = 0
    markets_found: int = 0
    markets_parsed: int = 0

    @property
    def by_group(self) -> dict[str, list[NHLScanResult]]:
        groups: dict[str, list[NHLScanResult]] = {}
        for m in self.markets:
            groups.setdefault(m.market_group, []).append(m)
        return groups

    @property
    def by_type(self) -> dict[str, list[NHLScanResult]]:
        types: dict[str, list[NHLScanResult]] = {}
        for m in self.markets:
            if m.parsed:
                types.setdefault(m.parsed.contract_type, []).append(m)
            else:
                types.setdefault("unparsed", []).append(m)
        return types

    @property
    def active(self) -> list[NHLScanResult]:
        return [m for m in self.markets if m.status in ("active", "open")]


class NHLMarketScanner:
    """Discovers NHL prediction markets on Kalshi.

    Queries known series tickers and filters by NHL relevance.
    Groups markets into categories: game-level, futures.
    """

    def __init__(
        self,
        client: KalshiClient,
        parser: NHLContractParser | None = None,
    ) -> None:
        self._client = client
        self._parser = parser or NHLContractParser()

    async def scan(
        self,
        *,
        status: str | None = "open",
        include_inactive: bool = False,
    ) -> NHLScanSummary:
        """Scan Kalshi for all NHL-related markets.

        Args:
            status: Event status filter ("open", "closed", None for all).
            include_inactive: If True, include settled/closed markets.

        Returns:
            NHLScanSummary with all discovered markets.
        """
        summary = NHLScanSummary()
        seen_tickers: set[str] = set()

        # Search each known NHL series
        for series in NHL_SERIES_TICKERS:
            try:
                events = await self._client.get_events(
                    series_ticker=series,
                    status=status,
                )
            except Exception:
                logger.warning("Failed to search series %s", series, exc_info=True)
                continue

            summary.events_searched += len(events)

            for event in events:
                event_ticker = event.get("event_ticker", "")
                try:
                    markets = await self._client.get_markets(
                        event_ticker=event_ticker,
                    )
                except Exception:
                    logger.warning(
                        "Failed to get markets for event %s",
                        event_ticker,
                        exc_info=True,
                    )
                    continue

                for mkt in markets:
                    ticker = mkt.get("ticker", "")
                    if ticker in seen_tickers:
                        continue
                    seen_tickers.add(ticker)

                    mkt_status = mkt.get("status", "")
                    if not include_inactive and mkt_status not in (
                        "active",
                        "open",
                        "initialized",
                    ):
                        continue

                    result = self._build_result(mkt, event_ticker, series)
                    summary.markets.append(result)

        summary.markets_found = len(summary.markets)
        summary.markets_parsed = sum(1 for m in summary.markets if m.parsed)
        return summary

    async def scan_event(self, event_ticker: str) -> list[NHLScanResult]:
        """Scan a single Kalshi event for NHL markets.

        Useful for inspecting a specific event (e.g., "KXNHLGAME-26JAN15BOSTOR").
        """
        event = await self._client.get_event(event_ticker)
        inline_markets = event.get("markets", [])

        results = []
        series = event_ticker.split("-")[0] if "-" in event_ticker else event_ticker
        for mkt in inline_markets:
            result = self._build_result(mkt, event_ticker, series)
            results.append(result)
        return results

    def _build_result(
        self,
        market: dict,
        event_ticker: str,
        series: str,
    ) -> NHLScanResult:
        """Convert a market listing dict to an NHLScanResult."""
        ticker = market.get("ticker", "")

        # Try parsing through the contract parser
        parsed = None
        if self._parser.can_handle(ticker):
            parsed = self._parser.parse(ticker)

        group = self._classify_group(ticker, series, market.get("title", ""))

        return NHLScanResult(
            ticker=ticker,
            event_ticker=event_ticker,
            title=market.get("title", ""),
            status=market.get("status", ""),
            market_type=market.get("market_type", ""),
            yes_bid=market.get("yes_bid", 0),
            yes_ask=market.get("yes_ask", 0),
            last_price=market.get("last_price", 0),
            volume=market.get("volume", 0),
            open_interest=market.get("open_interest", 0),
            expiry=market.get("expiry"),
            market_group=group,
            parsed=parsed,
        )

    @staticmethod
    def _classify_group(ticker: str, series: str, title: str) -> str:
        """Classify a market into a group based on ticker/series patterns."""
        upper = ticker.upper()
        series_upper = series.upper()

        # Game-level markets (moneyline, puck line, total)
        if series_upper == "KXNHLGAME":
            return "game"

        # Futures: Stanley Cup, conference, division
        if series_upper == "KXNHL":
            return "futures"

        # Puck line or total tickers (fallback if series is ambiguous)
        if "PL-" in upper or "TOTAL-" in upper:
            return "game"

        # Fallback: check title for hints
        title_lower = title.lower()
        futures_kw = ("stanley cup", "conference", "division")
        if any(kw in title_lower for kw in futures_kw):
            return "futures"
        if any(kw in title_lower for kw in ("puck line", "over", "under", "moneyline")):
            return "game"

        return "unknown"
