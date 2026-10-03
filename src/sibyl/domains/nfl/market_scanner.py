"""
NFL market scanner — discovers NFL contracts on Kalshi.

Searches across multiple series tickers (KXSB, KXAFC, KXNFC, KXNFL, etc.)
and groups results by market type. Works during both the season (game markets)
and off-season (futures).

Usage:
    from sibyl.domains.nfl.market_scanner import NFLMarketScanner

    scanner = NFLMarketScanner(client)
    results = await scanner.scan()
    for r in results:
        print(r["ticker"], r["title"], r["market_group"])
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from sibyl.domains.base import ContractMetadata
from sibyl.domains.nfl.parser import NFLContractParser
from sibyl.exchanges.kalshi.client import KalshiClient

logger = logging.getLogger(__name__)

# Series tickers known to carry NFL markets on Kalshi.
# Event tickers within these series have the format: {SERIES}-{YY}
# Individual market tickers within events vary.
NFL_SERIES_TICKERS: list[str] = [
    # Kalshi moved game moneylines to KXNFLGAME; KXNFL now returns 0 open events
    # (measured 2026-08-29: KXNFLGAME 34 events / 68 markets, KXNFL 0 / 0). The
    # PARSER was migrated for the new scheme — parser.py:42 already lists
    # KXNFLGAME in NFL_PREFIXES and _GAME_ML_PATTERN matches it — but this
    # scanner list was not, so the parser never saw a ticker it could handle and
    # discovery returned 0 game contracts for the whole 2026 season.
    #
    # KXNFLSPREAD / KXNFLTOTAL are deliberately NOT listed: their tickers do not
    # parse today (NFLContractParser.parse returns None), so they would add 0
    # contracts while costing ~794 extra market fetches per scan. Supporting
    # them is a parser change, not a list change.
    "KXNFLGAME",  # Game moneyline — current Kalshi scheme
    "KXNFL",  # Legacy game-level scheme; retained for older/settled events
    "KXSB",  # Super Bowl winner
    "KXAFC",  # AFC Championship winner
    "KXNFC",  # NFC Championship winner
    "KXNFLDIV",  # Division winners
    "KXNFLMVP",  # MVP award
    "KXNFLPREPACK",  # Pre-pack parlays
]

# Keywords in event/market titles that identify NFL content.
# Used as a fallback when series tickers aren't sufficient.
_NFL_KEYWORDS = re.compile(
    r"\b(NFL|Super\s*Bowl|AFC|NFC|touchdown|quarterback|"
    r"Chiefs|Eagles|49ers|Bills|Ravens|Cowboys|Packers|Lions|"
    r"Bengals|Dolphins|Texans|Vikings|Rams|Bears|Chargers|"
    r"Steelers|Broncos|Seahawks|Jets|Giants|Cardinals|Saints|"
    r"Buccaneers|Colts|Jaguars|Titans|Falcons|Panthers|Patriots|"
    r"Commanders|Browns|Raiders)\b",
    re.IGNORECASE,
)


@dataclass
class ScanResult:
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
    market_group: str  # "game", "futures", "parlay", "unknown"
    parsed: ContractMetadata | None = None  # Set if parser can handle it


@dataclass
class ScanSummary:
    """Summary of a market scan."""

    markets: list[ScanResult] = field(default_factory=list)
    events_searched: int = 0
    markets_found: int = 0
    markets_parsed: int = 0

    @property
    def by_group(self) -> dict[str, list[ScanResult]]:
        groups: dict[str, list[ScanResult]] = {}
        for m in self.markets:
            groups.setdefault(m.market_group, []).append(m)
        return groups

    @property
    def active(self) -> list[ScanResult]:
        return [m for m in self.markets if m.status in ("active", "open")]


class NFLMarketScanner:
    """Discovers NFL prediction markets on Kalshi.

    Queries multiple known series tickers and filters by NFL relevance.
    Groups markets into categories: game-level, futures, parlays.
    """

    def __init__(
        self,
        client: KalshiClient,
        parser: NFLContractParser | None = None,
    ) -> None:
        self._client = client
        self._parser = parser or NFLContractParser()

    async def scan(
        self,
        *,
        status: str | None = "open",
        include_inactive: bool = False,
    ) -> ScanSummary:
        """Scan Kalshi for all NFL-related markets.

        Args:
            status: Event status filter ("open", "closed", None for all).
            include_inactive: If True, include settled/closed markets.

        Returns:
            ScanSummary with all discovered markets.
        """
        summary = ScanSummary()
        seen_tickers: set[str] = set()

        # Search each known NFL series
        for series in NFL_SERIES_TICKERS:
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

    async def scan_event(self, event_ticker: str) -> list[ScanResult]:
        """Scan a single Kalshi event for NFL markets.

        Useful for inspecting a specific event (e.g., "KXSB-25").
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
    ) -> ScanResult:
        """Convert a market listing dict to a ScanResult."""
        ticker = market.get("ticker", "")

        # Try parsing through the contract parser
        parsed = None
        if self._parser.can_handle(ticker):
            parsed = self._parser.parse(ticker)

        group = self._classify_group(ticker, series, market.get("title", ""))

        return ScanResult(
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

        # Parlays / pre-packs
        if "PREPACK" in upper or "PARLAY" in upper:
            return "parlay"

        # Futures: SB, conference, division, MVP
        if series_upper in ("KXSB", "KXAFC", "KXNFC", "KXNFLDIV", "KXNFLMVP"):
            return "futures"

        # Game-level markets (spreads, totals, wins)
        if series_upper == "KXNFL":
            return "game"

        # Multi-game extended sports markets
        if "MULTIGAME" in upper or "EXTENDED" in upper:
            return "parlay"

        # Fallback: check title for hints
        title_lower = title.lower()
        futures_kw = ("super bowl", "conference", "division", "mvp", "win total")
        if any(kw in title_lower for kw in futures_kw):
            return "futures"
        if any(kw in title_lower for kw in ("spread", "over", "under", "moneyline")):
            return "game"

        return "unknown"

    @staticmethod
    def is_nfl_market(title: str) -> bool:
        """Check if a market title is NFL-related (for filtering broader searches)."""
        return bool(_NFL_KEYWORDS.search(title))
