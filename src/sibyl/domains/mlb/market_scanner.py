"""MLB market scanner — discovers MLB contracts on Kalshi.

Searches the KXMLB series ticker and groups results by market type
(game-level vs futures).

Usage:
    from sibyl.domains.mlb.market_scanner import MLBMarketScanner

    scanner = MLBMarketScanner(client)
    results = await scanner.scan()
    for r in results.markets:
        print(r.ticker, r.title, r.market_group)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from sibyl.domains.base import ContractMetadata
from sibyl.domains.mlb.parser import MLBContractParser
from sibyl.exchanges.kalshi.client import KalshiClient

logger = logging.getLogger(__name__)

# Series tickers known to carry MLB markets on Kalshi. Order matters
# only for log readability; the scanner unions the results.
#
# Kalshi splits MLB into multiple series:
#   - KXMLB     : season-long futures (World Series winner, pennants)
#   - KXMLBGAME : daily game contracts (moneyline, run line, totals)
#   - KXMLBHR   : per-player home-run threshold contracts
#
# Prior to 2026-05-10 this list contained only ``KXMLB``, so the daily
# games (typically 30+ active events) were never enumerated and the
# paper-MLB trader cycled with ``0 contracts polled`` even mid-season.
# Verified against live Kalshi 2026-05-10 — KXMLBGAME had 36 open
# events while KXMLB had only 1 (the 2026 World Series). NHL's scanner
# already follows this pattern (KXNHL + KXNHLGAME).
MLB_SERIES_TICKERS: list[str] = ["KXMLBGAME", "KXMLB", "KXMLBHR"]


@dataclass
class MLBScanResult:
    """A single MLB market discovered by the scanner."""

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
    parsed: ContractMetadata | None = None


@dataclass
class MLBScanSummary:
    """Summary of an MLB market scan."""

    markets: list[MLBScanResult] = field(default_factory=list)
    events_searched: int = 0
    markets_found: int = 0
    markets_parsed: int = 0

    @property
    def by_group(self) -> dict[str, list[MLBScanResult]]:
        groups: dict[str, list[MLBScanResult]] = {}
        for m in self.markets:
            groups.setdefault(m.market_group, []).append(m)
        return groups

    @property
    def by_type(self) -> dict[str, list[MLBScanResult]]:
        types: dict[str, list[MLBScanResult]] = {}
        for m in self.markets:
            if m.parsed:
                types.setdefault(m.parsed.contract_type, []).append(m)
            else:
                types.setdefault("unparsed", []).append(m)
        return types

    @property
    def active(self) -> list[MLBScanResult]:
        return [m for m in self.markets if m.status in ("active", "open")]


class MLBMarketScanner:
    """Discovers MLB prediction markets on Kalshi.

    Queries the KXMLB series ticker and classifies markets as
    game-level (win, spread, total) or futures (WS, pennant, division).
    """

    def __init__(
        self,
        client: KalshiClient,
        parser: MLBContractParser | None = None,
    ) -> None:
        self._client = client
        self._parser = parser or MLBContractParser()

    async def scan(
        self,
        *,
        status: str | None = "open",
        include_inactive: bool = False,
    ) -> MLBScanSummary:
        """Scan Kalshi for all MLB-related markets.

        Args:
            status: Event status filter ("open", "closed", None for all).
            include_inactive: If True, include settled/closed markets.

        Returns:
            MLBScanSummary with all discovered markets.
        """
        summary = MLBScanSummary()
        seen_tickers: set[str] = set()

        for series in MLB_SERIES_TICKERS:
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

                    result = self._build_result(mkt, event_ticker)
                    summary.markets.append(result)

        summary.markets_found = len(summary.markets)
        summary.markets_parsed = sum(1 for m in summary.markets if m.parsed)
        return summary

    async def scan_event(self, event_ticker: str) -> list[MLBScanResult]:
        """Scan a single Kalshi event for MLB markets.

        Useful for inspecting a specific event (e.g., "KXMLB-26").
        """
        event = await self._client.get_event(event_ticker)
        inline_markets = event.get("markets", [])

        results = []
        for mkt in inline_markets:
            result = self._build_result(mkt, event_ticker)
            results.append(result)
        return results

    def _build_result(
        self,
        market: dict,
        event_ticker: str,
    ) -> MLBScanResult:
        """Convert a market listing dict to an MLBScanResult."""
        ticker = market.get("ticker", "")

        parsed = None
        if self._parser.can_handle(ticker):
            parsed = self._parser.parse(ticker)

        group = self._classify_group(ticker, market.get("title", ""))

        return MLBScanResult(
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
    def _classify_group(ticker: str, title: str) -> str:
        """Classify a market into a group based on ticker/title patterns."""
        upper = ticker.upper()

        # Game-level: WIN, SPREAD, TOTAL
        if "-WIN-" in upper or "-SPREAD-" in upper or "-TOTAL-" in upper:
            return "game"

        # Futures: WS, PENNANT, DIV
        if "-WS-" in upper or "-PENNANT-" in upper or "-DIV-" in upper:
            return "futures"

        # Title fallback
        title_lower = title.lower()
        futures_kw = ("world series", "pennant", "division")
        if any(kw in title_lower for kw in futures_kw):
            return "futures"
        game_kw = ("spread", "over", "under", "moneyline", "win")
        if any(kw in title_lower for kw in game_kw):
            return "game"

        return "unknown"
