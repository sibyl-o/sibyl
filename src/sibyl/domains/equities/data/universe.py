"""Stock universe definition and filtering."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# Top ~100 S&P 500 tickers by market cap (as of early 2026).
# TODO: Expand to full S&P 500, or fetch dynamically from an API.
_DEFAULT_TICKERS: list[str] = [
    # Mega-cap tech
    "AAPL", "MSFT", "GOOGL", "AMZN", "NVDA", "META", "TSLA", "AVGO", "BRK.B",
    # Semiconductors
    "AMD", "INTC", "QCOM", "TXN", "MU", "AMAT", "LRCX", "KLAC", "MRVL", "ADI",
    # Software / Cloud
    "CRM", "ADBE", "ORCL", "NOW", "INTU", "SNPS", "CDNS", "PANW", "CRWD",
    # Financials
    "JPM", "V", "MA", "BAC", "WFC", "GS", "MS", "BLK", "SCHW", "AXP",
    "C", "USB", "PNC", "TFC", "COF",
    # Healthcare
    "UNH", "JNJ", "LLY", "ABBV", "MRK", "PFE", "TMO", "ABT", "DHR", "BMY",
    "AMGN", "GILD", "ISRG", "VRTX", "MDT",
    # Consumer
    "WMT", "PG", "KO", "PEP", "COST", "HD", "MCD", "NKE", "SBUX", "TGT",
    "LOW", "TJX", "EL", "CL", "GIS",
    # Industrials
    "CAT", "DE", "UNP", "RTX", "HON", "BA", "LMT", "GE", "MMM", "UPS",
    # Energy
    "XOM", "CVX", "COP", "SLB", "EOG", "MPC", "PSX", "VLO", "OXY",
    # Utilities / REITs
    "NEE", "DUK", "SO", "D", "AEP",
    # Telecom / Media
    "DIS", "CMCSA", "NFLX", "T", "VZ", "TMUS",
]

# Sector mapping for the default universe (GICS sector approximation).
_SECTOR_MAP: dict[str, str] = {
    # Technology
    **{t: "Technology" for t in [
        "AAPL", "MSFT", "GOOGL", "AMZN", "NVDA", "META", "AVGO",
        "AMD", "INTC", "QCOM", "TXN", "MU", "AMAT", "LRCX", "KLAC", "MRVL", "ADI",
        "CRM", "ADBE", "ORCL", "NOW", "INTU", "SNPS", "CDNS", "PANW", "CRWD",
    ]},
    # Financials
    **{t: "Financials" for t in [
        "JPM", "V", "MA", "BAC", "WFC", "GS", "MS", "BLK", "SCHW", "AXP",
        "C", "USB", "PNC", "TFC", "COF", "BRK.B",
    ]},
    # Healthcare
    **{t: "Healthcare" for t in [
        "UNH", "JNJ", "LLY", "ABBV", "MRK", "PFE", "TMO", "ABT", "DHR", "BMY",
        "AMGN", "GILD", "ISRG", "VRTX", "MDT",
    ]},
    # Consumer
    **{t: "Consumer" for t in [
        "WMT", "PG", "KO", "PEP", "COST", "HD", "MCD", "NKE", "SBUX", "TGT",
        "LOW", "TJX", "EL", "CL", "GIS", "TSLA",
    ]},
    # Industrials
    **{t: "Industrials" for t in [
        "CAT", "DE", "UNP", "RTX", "HON", "BA", "LMT", "GE", "MMM", "UPS",
    ]},
    # Energy
    **{t: "Energy" for t in [
        "XOM", "CVX", "COP", "SLB", "EOG", "MPC", "PSX", "VLO", "OXY",
    ]},
    # Utilities
    **{t: "Utilities" for t in ["NEE", "DUK", "SO", "D", "AEP"]},
    # Communication Services
    **{t: "Communication Services" for t in [
        "DIS", "CMCSA", "NFLX", "T", "VZ", "TMUS",
    ]},
}


@dataclass
class EquityUniverse:
    """Stock universe with basic filtering.

    Default universe is the top ~100 S&P 500 tickers by market cap.
    """

    tickers: list[str] = field(default_factory=lambda: list(_DEFAULT_TICKERS))
    sector_map: dict[str, str] = field(default_factory=lambda: dict(_SECTOR_MAP))

    def get_tickers(self) -> list[str]:
        """Return full universe ticker list."""
        return list(self.tickers)

    def filter_by_sector(self, sectors: list[str]) -> list[str]:
        """Return tickers matching any of the given sectors.

        Args:
            sectors: e.g. ["Technology", "Healthcare"]

        Returns:
            Filtered list of tickers.
        """
        sector_set = set(sectors)
        return [
            t for t in self.tickers
            if self.sector_map.get(t) in sector_set
        ]

    def filter_by_market_cap(self, min_cap_millions: float) -> list[str]:
        """Return tickers with market cap >= min_cap_millions.

        NOTE: This is a placeholder. A real implementation would fetch
        current market caps from an API (e.g. FMP profile endpoint).
        For now, returns all tickers since the default universe is
        already large-cap stocks.

        Args:
            min_cap_millions: Minimum market cap filter in millions USD.

        Returns:
            Filtered list of tickers.
        """
        # TODO: Integrate with FundamentalFetcher.fetch_profile() for real caps
        logger.debug(
            "filter_by_market_cap(%.0fM) — returning full universe (placeholder)",
            min_cap_millions,
        )
        return list(self.tickers)

    @classmethod
    def from_config(cls, config: dict) -> EquityUniverse:
        """Create universe from TOML config dict.

        Expected config keys:
            tickers: list[str] — override default tickers
            sectors: list[str] — filter default universe by sector
            min_market_cap_millions: float — market cap floor

        If 'tickers' is provided, it overrides all other filters.
        Otherwise, 'sectors' narrows the default universe.
        """
        if "tickers" in config:
            tickers = config["tickers"]
            return cls(tickers=tickers)

        universe = cls()

        if "sectors" in config:
            tickers = universe.filter_by_sector(config["sectors"])
            universe = cls(tickers=tickers)

        if "min_market_cap_millions" in config:
            tickers = universe.filter_by_market_cap(config["min_market_cap_millions"])
            universe = cls(tickers=tickers)

        return universe
