"""Economics market scanner — discovers macro contracts on Kalshi.

Searches the KXCPI, KXGDP, KXRATECUTCOUNT, KXPAYROLLS (and optionally
KXRETAIL, KXPCE, KXUNEMPLOYMENT) series tickers and groups results by
indicator type and release date.

Usage:
    from sibyl.domains.economics.market_scanner import EconomicsMarketScanner

    scanner = EconomicsMarketScanner(client)
    results = await scanner.scan()
    for r in results.markets:
        print(r.ticker, r.title, r.indicator_group)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from sibyl.domains.base import ContractMetadata
from sibyl.domains.economics.parser import EconomicsContractParser
from sibyl.exchanges.kalshi.client import KalshiClient

logger = logging.getLogger(__name__)

# Series tickers known to carry economics markets on Kalshi.
ECONOMICS_SERIES_TICKERS: list[str] = [
    "KXCPI",
    "KXGDP",
    "KXRATECUTCOUNT",
    "KXPAYROLLS",
    # New series that may appear
    "KXRETAIL",
    "KXPCE",
    "KXUNEMPLOYMENT",
    # Fed decision & CPI annual ceiling
    "KXFEDDECISION",
    "KXFEDCOMBO",
    "KXLCPIMAXYOY",
]


@dataclass
class EconomicsScanResult:
    """A single economics market discovered by the scanner."""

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
    indicator_group: str  # "cpi", "gdp", "rate_cuts", "payrolls", "other"
    parsed: ContractMetadata | None = None


@dataclass
class EconomicsScanSummary:
    """Summary of an economics market scan."""

    markets: list[EconomicsScanResult] = field(default_factory=list)
    events_searched: int = 0
    markets_found: int = 0
    markets_parsed: int = 0

    @property
    def by_indicator(self) -> dict[str, list[EconomicsScanResult]]:
        """Group markets by indicator type."""
        groups: dict[str, list[EconomicsScanResult]] = {}
        for m in self.markets:
            groups.setdefault(m.indicator_group, []).append(m)
        return groups

    @property
    def by_event(self) -> dict[str, list[EconomicsScanResult]]:
        """Group markets by event ticker."""
        groups: dict[str, list[EconomicsScanResult]] = {}
        for m in self.markets:
            groups.setdefault(m.event_ticker, []).append(m)
        return groups

    @property
    def active(self) -> list[EconomicsScanResult]:
        return [m for m in self.markets if m.status in ("active", "open")]


class EconomicsMarketScanner:
    """Discovers economics prediction markets on Kalshi.

    Queries multiple KX series tickers and classifies markets by
    indicator type (CPI, GDP, rate cuts, payrolls, etc.).
    """

    def __init__(
        self,
        client: KalshiClient,
        parser: EconomicsContractParser | None = None,
    ) -> None:
        self._client = client
        self._parser = parser or EconomicsContractParser()

    async def auto_discover(self) -> list[str]:
        """Discover active economics contract tickers on Kalshi.

        Convenience wrapper around :meth:`scan` that returns just the
        ticker strings for open, parseable contracts — ready to feed
        directly into a paper or live trader's ``contract_ids`` list.
        """
        summary = await self.scan(status="open", include_inactive=False)
        # Only return contracts the parser can handle (parseable)
        return [m.ticker for m in summary.active if m.parsed is not None]

    async def scan(
        self,
        *,
        status: str | None = "open",
        include_inactive: bool = False,
    ) -> EconomicsScanSummary:
        """Scan Kalshi for all economics-related markets.

        Args:
            status: Event status filter ("open", "closed", None for all).
            include_inactive: If True, include settled/closed markets.

        Returns:
            EconomicsScanSummary with all discovered markets.
        """
        summary = EconomicsScanSummary()
        seen_tickers: set[str] = set()

        for series in ECONOMICS_SERIES_TICKERS:
            try:
                events = await self._client.get_events(
                    series_ticker=series,
                    status=status,
                )
            except Exception:
                logger.debug("No events for series %s", series)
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

    async def scan_event(self, event_ticker: str) -> list[EconomicsScanResult]:
        """Scan a single Kalshi event for economics markets."""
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
    ) -> EconomicsScanResult:
        """Convert a market listing dict to an EconomicsScanResult."""
        ticker = market.get("ticker", "")

        parsed = None
        if self._parser.can_handle(ticker):
            parsed = self._parser.parse(ticker)

        group = self._classify_indicator(ticker, market.get("title", ""), parsed)

        return EconomicsScanResult(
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
            indicator_group=group,
            parsed=parsed,
        )

    @staticmethod
    def _classify_indicator(
        ticker: str,
        title: str,
        parsed: ContractMetadata | None,
    ) -> str:
        """Classify a market by indicator type."""
        # Use parsed metadata first (most reliable)
        if parsed is not None:
            indicator = parsed.extra.get("indicator", "").upper()
            mapping = {
                "CPI": "cpi",
                "GDP": "gdp",
                "RATE_CUTS": "rate_cuts",
                "PAYROLLS": "payrolls",
                "UNEMPLOYMENT": "unemployment",
                "PCE": "pce",
                "RETAIL": "retail",
                "FED_DECISION": "fed_decision",
                "FED_COMBO": "fed_combo",
                "CPI_MAX_YOY": "cpi_max_yoy",
            }
            if indicator in mapping:
                return mapping[indicator]

        # Ticker prefix fallback
        upper = ticker.upper()
        if upper.startswith("KXCPI"):
            return "cpi"
        if upper.startswith("KXGDP"):
            return "gdp"
        if upper.startswith("KXRATECUTCOUNT"):
            return "rate_cuts"
        if upper.startswith("KXPAYROLLS"):
            return "payrolls"
        if upper.startswith("KXUNEMPLOYMENT"):
            return "unemployment"
        if upper.startswith("KXPCE"):
            return "pce"
        if upper.startswith("KXRETAIL"):
            return "retail"
        if upper.startswith("KXFEDDECISION"):
            return "fed_decision"
        if upper.startswith("KXFEDCOMBO"):
            return "fed_combo"
        if upper.startswith("KXLCPIMAXYOY"):
            return "cpi_max_yoy"

        # Title keyword fallback
        title_lower = title.lower()
        if "cpi" in title_lower or "inflation" in title_lower:
            return "cpi"
        if "gdp" in title_lower:
            return "gdp"
        if "rate" in title_lower and "cut" in title_lower:
            return "rate_cuts"
        if "payroll" in title_lower or "nonfarm" in title_lower:
            return "payrolls"
        if "fed" in title_lower and "decision" in title_lower:
            return "fed_decision"
        if "fed" in title_lower and "combo" in title_lower:
            return "fed_combo"
        if "cpi" in title_lower and "max" in title_lower and "yoy" in title_lower:
            return "cpi_max_yoy"

        return "other"
