"""Stock universe definition and filtering."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Full S&P 500 tickers (as of early 2026), grouped by GICS sector.
# Static list — avoids startup latency and API failure modes.
# ---------------------------------------------------------------------------

_INFORMATION_TECHNOLOGY = [
    "AAPL",
    "MSFT",
    "NVDA",
    "AVGO",
    "ORCL",
    "CRM",
    "AMD",
    "ADBE",
    "NOW",
    "INTU",
    "QCOM",
    "TXN",
    "AMAT",
    "PANW",
    "ADI",
    "LRCX",
    "SNPS",
    "KLAC",
    "CDNS",
    "CRWD",
    "MRVL",
    "INTC",
    "MU",
    "MSI",
    "ROP",
    "FTNT",
    "APH",
    "NXPI",
    "FICO",
    "MPWR",
    "IT",
    "KEYS",
    "ANSS",
    "ON",
    "CDW",
    "FSLR",
    "TYL",
    "ZBRA",
    "TER",
    "TRMB",
    "VRSN",
    "PTC",
    "JNPR",
    "FFIV",
    "GEN",
    "AKAM",
    "SWKS",
    "QRVO",
    "MCHP",
    "EPAM",
    "CTSH",
    "HPE",
    "HPQ",
    "WDC",
    "STX",
    "NTAP",
    "GDDY",
    "SMCI",
    "DELL",
]

_FINANCIALS = [
    "BRK.B",
    "JPM",
    "V",
    "MA",
    "BAC",
    "WFC",
    "GS",
    "MS",
    "SPGI",
    "BLK",
    "SCHW",
    "AXP",
    "C",
    "PGR",
    "ICE",
    "CME",
    "MMC",
    "AON",
    "CB",
    "PNC",
    "USB",
    "TFC",
    "AJG",
    "MET",
    "AFL",
    "AIG",
    "PRU",
    "TRV",
    "ALL",
    "COF",
    "BK",
    "STT",
    "FITB",
    "MTB",
    "HBAN",
    "RF",
    "CFG",
    "KEY",
    "NTRS",
    "CINF",
    "RJF",
    "MSCI",
    "NDAQ",
    "FDS",
    "CBOE",
    "MKTX",
    "WRB",
    "GL",
    "L",
    "BRO",
    "RE",
    "EG",
    "FRC",
    "SIVB",
    "ZION",
    "CMA",
]

_HEALTH_CARE = [
    "UNH",
    "LLY",
    "JNJ",
    "ABBV",
    "MRK",
    "TMO",
    "ABT",
    "DHR",
    "PFE",
    "AMGN",
    "ISRG",
    "VRTX",
    "BMY",
    "GILD",
    "MDT",
    "SYK",
    "ELV",
    "CI",
    "BDX",
    "BSX",
    "ZTS",
    "REGN",
    "HCA",
    "MCK",
    "EW",
    "IDXX",
    "A",
    "IQV",
    "DXCM",
    "MTD",
    "RMD",
    "WAT",
    "BAX",
    "HOLX",
    "COO",
    "ALGN",
    "PODD",
    "MOH",
    "CNC",
    "HUM",
    "VTRS",
    "HSIC",
    "XRAY",
    "DGX",
    "LH",
    "TECH",
    "RVTY",
    "BIO",
    "INCY",
    "CRL",
    "OGN",
    "DVA",
    "TFX",
    "STE",
]

_CONSUMER_DISCRETIONARY = [
    "AMZN",
    "TSLA",
    "HD",
    "MCD",
    "LOW",
    "NKE",
    "SBUX",
    "TJX",
    "BKNG",
    "ORLY",
    "AZO",
    "ROST",
    "DHI",
    "LEN",
    "CMG",
    "MAR",
    "HLT",
    "GM",
    "F",
    "EBAY",
    "ETSY",
    "GRMN",
    "POOL",
    "YUM",
    "DPZ",
    "DARDEN",
    "BBY",
    "ULTA",
    "LVS",
    "WYNN",
    "CZR",
    "MGM",
    "RCL",
    "CCL",
    "NCLH",
    "NVR",
    "PHM",
    "TOL",
    "GPC",
    "LKQ",
    "BWA",
    "APTV",
    "EXPE",
    "DRI",
    "KMX",
    "MHK",
    "WHR",
    "RL",
    "PVH",
    "TPR",
    "HAS",
]

_COMMUNICATION_SERVICES = [
    "META",
    "GOOGL",
    "GOOG",
    "NFLX",
    "DIS",
    "CMCSA",
    "T",
    "VZ",
    "TMUS",
    "CHTR",
    "EA",
    "TTWO",
    "WBD",
    "PARA",
    "FOXA",
    "FOX",
    "MTCH",
    "LYV",
    "OMC",
    "IPG",
    "NWSA",
    "NWS",
]

_INDUSTRIALS = [
    "CAT",
    "GE",
    "RTX",
    "HON",
    "UNP",
    "BA",
    "DE",
    "LMT",
    "UPS",
    "ADP",
    "ETN",
    "ITW",
    "WM",
    "GD",
    "EMR",
    "NOC",
    "PH",
    "CSX",
    "NSC",
    "FDX",
    "TT",
    "CTAS",
    "CARR",
    "PCAR",
    "CPRT",
    "FAST",
    "RSG",
    "OTIS",
    "AME",
    "GWW",
    "VRSK",
    "ROK",
    "IR",
    "HWM",
    "DOV",
    "XYL",
    "WAB",
    "SWK",
    "IEX",
    "AXON",
    "PWR",
    "DAL",
    "LUV",
    "UAL",
    "AAL",
    "JBHT",
    "CHRW",
    "EXPD",
    "RHI",
    "PAYC",
    "BR",
    "LDOS",
    "J",
    "NDSN",
    "TXT",
    "SNA",
    "MAS",
    "GNRC",
    "ALLE",
    "AOS",
    "HUBB",
    "WMS",
]

_CONSUMER_STAPLES = [
    "WMT",
    "PG",
    "KO",
    "PEP",
    "COST",
    "PM",
    "MO",
    "MDLZ",
    "CL",
    "TGT",
    "ADM",
    "SYY",
    "STZ",
    "KMB",
    "GIS",
    "HSY",
    "MKC",
    "K",
    "KHC",
    "HRL",
    "CAG",
    "SJM",
    "CPB",
    "TSN",
    "BG",
    "TAP",
    "MNST",
    "CHD",
    "CLX",
    "EL",
    "KR",
    "WBA",
    "DG",
    "DLTR",
]

_ENERGY = [
    "XOM",
    "CVX",
    "COP",
    "SLB",
    "EOG",
    "MPC",
    "PSX",
    "VLO",
    "OXY",
    "WMB",
    "KMI",
    "HAL",
    "HES",
    "DVN",
    "FANG",
    "BKR",
    "TRGP",
    "OKE",
    "CTRA",
    "EQT",
    "APA",
    "MRO",
]

_UTILITIES = [
    "NEE",
    "SO",
    "DUK",
    "D",
    "AEP",
    "SRE",
    "EXC",
    "XEL",
    "ED",
    "WEC",
    "ES",
    "AWK",
    "DTE",
    "ETR",
    "EIX",
    "FE",
    "ATO",
    "PPL",
    "CNP",
    "CMS",
    "CEG",
    "PCG",
    "PEG",
    "LNT",
    "NI",
    "EVRG",
    "AES",
    "PNW",
    "NRG",
]

_REAL_ESTATE = [
    "PLD",
    "AMT",
    "EQIX",
    "CCI",
    "PSA",
    "SPG",
    "O",
    "WELL",
    "DLR",
    "AVB",
    "EQR",
    "VICI",
    "IRM",
    "SBAC",
    "WY",
    "MAA",
    "ESS",
    "ARE",
    "UDR",
    "REG",
    "VTR",
    "KIM",
    "HST",
    "CPT",
    "BXP",
    "PEAK",
    "INVH",
    "FRT",
    "CBRE",
]

_MATERIALS = [
    "LIN",
    "APD",
    "SHW",
    "ECL",
    "FCX",
    "NEM",
    "NUE",
    "DOW",
    "DD",
    "VMC",
    "MLM",
    "PPG",
    "RPM",
    "EMN",
    "CE",
    "CF",
    "MOS",
    "ALB",
    "FMC",
    "IFF",
    "IP",
    "PKG",
    "SEE",
    "AVY",
    "BALL",
    "WRK",
    "AMCR",
]

_ADR_LARGE_CAP = [
    "ASML",
    "TSM",
    "SAP",
    "NVO",
    "SHOP",
    "MELI",
    "TM",
    "UL",
    "SNY",
    "DEO",
    "AZN",
    "INFY",
    "WIT",
    "BIDU",
    "SE",
]

# Flat list of all tickers
_DEFAULT_TICKERS: list[str] = sorted(
    set(
        _INFORMATION_TECHNOLOGY
        + _FINANCIALS
        + _HEALTH_CARE
        + _CONSUMER_DISCRETIONARY
        + _COMMUNICATION_SERVICES
        + _INDUSTRIALS
        + _CONSUMER_STAPLES
        + _ENERGY
        + _UTILITIES
        + _REAL_ESTATE
        + _MATERIALS
    )
)

# GICS sector mapping — uses standard GICS sector names.
_SECTOR_MAP: dict[str, str] = {
    **{t: "Information Technology" for t in _INFORMATION_TECHNOLOGY},
    **{t: "Financials" for t in _FINANCIALS},
    **{t: "Health Care" for t in _HEALTH_CARE},
    **{t: "Consumer Discretionary" for t in _CONSUMER_DISCRETIONARY},
    **{t: "Communication Services" for t in _COMMUNICATION_SERVICES},
    **{t: "Industrials" for t in _INDUSTRIALS},
    **{t: "Consumer Staples" for t in _CONSUMER_STAPLES},
    **{t: "Energy" for t in _ENERGY},
    **{t: "Utilities" for t in _UTILITIES},
    **{t: "Real Estate" for t in _REAL_ESTATE},
    **{t: "Materials" for t in _MATERIALS},
    # ADR sector mappings (not in _DEFAULT_TICKERS — opt-in via include_adrs)
    "ASML": "Information Technology",
    "TSM": "Information Technology",
    "SAP": "Information Technology",
    "NVO": "Health Care",
    "SHOP": "Information Technology",
    "MELI": "Consumer Discretionary",
    "TM": "Consumer Discretionary",
    "UL": "Consumer Staples",
    "SNY": "Health Care",
    "DEO": "Consumer Staples",
    "AZN": "Health Care",
    "INFY": "Information Technology",
    "WIT": "Information Technology",
    "BIDU": "Communication Services",
    "SE": "Communication Services",
}

# Backward-compatible aliases for old sector names used in tests/configs.
_SECTOR_ALIASES: dict[str, str] = {
    "Technology": "Information Technology",
    "Healthcare": "Health Care",
    "Consumer": "Consumer Discretionary",
}


@dataclass
class EquityUniverse:
    """Stock universe with filtering.

    Default universe is the full S&P 500 (~503 tickers) as of early 2026.
    Optionally includes ADR large-cap tickers via ``include_adrs``.
    """

    tickers: list[str] = field(default_factory=lambda: list(_DEFAULT_TICKERS))
    sector_map: dict[str, str] = field(default_factory=lambda: dict(_SECTOR_MAP))
    include_adrs: bool = False

    def __post_init__(self) -> None:
        if self.include_adrs:
            adr_set = set(self.tickers)
            for t in _ADR_LARGE_CAP:
                if t not in adr_set:
                    self.tickers.append(t)
                    adr_set.add(t)
            self.tickers.sort()

    def get_tickers(self) -> list[str]:
        """Return full universe ticker list."""
        return list(self.tickers)

    def filter_by_sector(self, sectors: list[str]) -> list[str]:
        """Return tickers matching any of the given sectors.

        Accepts both standard GICS names and legacy aliases
        (e.g. "Technology" maps to "Information Technology").

        Args:
            sectors: e.g. ["Information Technology", "Health Care"]

        Returns:
            Filtered list of tickers.
        """
        resolved = set()
        for s in sectors:
            resolved.add(_SECTOR_ALIASES.get(s, s))
        return [t for t in self.tickers if self.sector_map.get(t) in resolved]

    def filter_by_market_cap(
        self,
        min_cap_millions: float,
        data_dir: str = "data/equities",
    ) -> list[str]:
        """Return tickers with market cap >= *min_cap_millions*.

        Reads cached fundamental profiles from
        ``{data_dir}/fundamentals/{ticker}.parquet`` (written by
        :class:`~sibyl.domains.equities.data.fundamental_fetcher.FundamentalFetcher`).
        Falls back to the full universe if no cached data is available.

        Args:
            min_cap_millions: Minimum market cap filter in millions USD.
            data_dir: Path to equity data directory.

        Returns:
            Filtered list of tickers.
        """
        fundamentals_dir = Path(data_dir) / "fundamentals"
        if not fundamentals_dir.is_dir():
            logger.debug(
                "filter_by_market_cap(%.0fM) — no fundamentals dir, returning full universe",
                min_cap_millions,
            )
            return list(self.tickers)

        min_cap = min_cap_millions * 1_000_000  # Convert to raw dollars
        filtered: list[str] = []
        missing = 0

        for ticker in self.tickers:
            parquet_path = fundamentals_dir / f"{ticker}.parquet"
            if not parquet_path.exists():
                # No cached data — include by default (fail-open)
                filtered.append(ticker)
                missing += 1
                continue

            try:
                df = pd.read_parquet(parquet_path, columns=["mktCap"])
                if df.empty:
                    filtered.append(ticker)
                    continue
                mkt_cap = float(df.iloc[0]["mktCap"])
                if mkt_cap >= min_cap:
                    filtered.append(ticker)
            except Exception:
                # Corrupt parquet or missing column — include by default
                filtered.append(ticker)

        if missing > 0:
            logger.debug(
                "filter_by_market_cap(%.0fM) — %d/%d tickers had no cached data",
                min_cap_millions,
                missing,
                len(self.tickers),
            )

        return filtered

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
