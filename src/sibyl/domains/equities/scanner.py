"""Equities market scanner — screens stock universe for opportunities.

Filters the equity universe by data availability, liquidity, and
Claude analysis freshness. Unlike prediction market scanners that query
exchange APIs for active contracts, this scanner operates on local data.

Usage:
    from sibyl.domains.equities.scanner import EquitiesMarketScanner
    scanner = EquitiesMarketScanner(data_dir="data/equities")
    opportunities = await scanner.scan()
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from sibyl.domains.equities.data.store import EquityDataStore
from sibyl.domains.equities.data.universe import EquityUniverse

logger = logging.getLogger(__name__)


@dataclass
class ScanResult:
    """Result of scanning a single ticker."""

    ticker: str
    has_prices: bool = False
    has_fundamentals: bool = False
    has_analysis: bool = False
    analysis_stale: bool = False
    avg_dollar_volume: float = 0.0
    sector: str = ""


@dataclass
class ScanSummary:
    """Summary of a universe scan."""

    total_tickers: int = 0
    with_prices: int = 0
    with_fundamentals: int = 0
    with_analysis: int = 0
    stale_analyses: int = 0
    ready_for_prediction: int = 0
    results: list[ScanResult] = field(default_factory=list)

    def tickers_needing_analysis(self) -> list[str]:
        """Return tickers that need fresh Claude analysis."""
        return [
            r.ticker for r in self.results
            if not r.has_analysis or r.analysis_stale
        ]

    def ready_tickers(self) -> list[str]:
        """Return tickers ready for prediction (have prices + fundamentals)."""
        return [
            r.ticker for r in self.results
            if r.has_prices and r.has_fundamentals
        ]


@dataclass
class ScannerConfig:
    """Configuration for the equity scanner."""

    data_dir: str = "data/equities"
    min_avg_dollar_volume: float = 1_000_000.0  # $1M average daily volume
    sectors: list[str] = field(default_factory=list)  # Empty = all sectors
    max_tickers: int = 500


class EquitiesMarketScanner:
    """Scan equity universe for prediction-ready stocks.

    Parameters
    ----------
    config : ScannerConfig | None
        Scanner configuration.
    universe : EquityUniverse | None
        Stock universe. If None, uses default S&P 500.
    """

    def __init__(
        self,
        config: ScannerConfig | None = None,
        universe: EquityUniverse | None = None,
    ) -> None:
        self._config = config or ScannerConfig()
        self._universe = universe or EquityUniverse()
        self._store = EquityDataStore(data_dir=self._config.data_dir)

    def scan(self) -> ScanSummary:
        """Scan the universe and return data availability summary.

        Returns
        -------
        ScanSummary
            Per-ticker data availability and readiness.
        """
        tickers = self._universe.get_tickers()
        if self._config.sectors:
            tickers = self._universe.filter_by_sector(self._config.sectors)
        tickers = tickers[: self._config.max_tickers]

        results: list[ScanResult] = []
        for ticker in tickers:
            result = self._scan_ticker(ticker)
            results.append(result)

        summary = ScanSummary(
            total_tickers=len(results),
            with_prices=sum(1 for r in results if r.has_prices),
            with_fundamentals=sum(1 for r in results if r.has_fundamentals),
            with_analysis=sum(1 for r in results if r.has_analysis),
            stale_analyses=sum(1 for r in results if r.analysis_stale),
            ready_for_prediction=sum(
                1 for r in results if r.has_prices and r.has_fundamentals
            ),
            results=results,
        )

        logger.info(
            "Equity scan: %d/%d ready, %d need analysis",
            summary.ready_for_prediction,
            summary.total_tickers,
            len(summary.tickers_needing_analysis()),
        )

        return summary

    def _scan_ticker(self, ticker: str) -> ScanResult:
        """Check data availability for a single ticker."""
        has_prices = self._store.has_data(ticker, "prices")
        has_fundamentals = self._store.has_data(ticker, "fundamentals")
        has_analysis = self._store.has_data(ticker, "analyses")

        # Check analysis staleness
        analysis_stale = False
        if has_analysis:
            from sibyl.domains.equities.analysis_cache import EquityAnalysisCache

            cache = EquityAnalysisCache()
            analysis_stale = cache.is_stale(ticker)

        return ScanResult(
            ticker=ticker,
            has_prices=has_prices,
            has_fundamentals=has_fundamentals,
            has_analysis=has_analysis,
            analysis_stale=analysis_stale,
        )
