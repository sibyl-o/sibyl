"""Stock universe definition and filtering.

SURVIVORSHIP DISCLOSURE — unchanged by anything in this module. The default
universe is a PRESENT-DAY membership list, so every historical IC / Rank-IC
figure computed over it is upward-biased by construction: the names the index
dropped are not in it. Fixing that needs a point-in-time constituent history,
and FMP's ``/stable/historical-sp500-constituent`` returns 402 Restricted on
this plan. The liveness gate below does NOT address survivorship — it addresses
the opposite-direction defect (dead names still IN the list) and must never be
described as fixing survivorship.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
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
    "DRI",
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
    "DOC",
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


# ---------------------------------------------------------------------------
# Liveness: dead vs stale vs outage
#
# The static list above cannot tell a DELISTED ticker from a FAILED FETCH —
# both present identically, as a price file that stopped growing. Measured
# 2026-08-01: 139 of 455 price files lagged the newest bar and 13 were frozen
# for months (RE 1120d, MRO 616d, JNPR 395d, HES 379d, PARA 359d, IPG 246d,
# K 232d … and MMC at 198d, which is a plain fetch failure — MMC still trades).
#
# Why this matters more than a stale VALUE: v7 is a CROSS-SECTIONAL LambdaRank
# model. It emits an ORDER, not per-name scores you can discount. A frozen
# series has zero trailing return and collapsing realised vol, so the name lands
# at a systematically wrong rank AND displaces every other name by a position —
# one bad input corrupts the whole cross-section, not just its own row. And a
# delisted name cannot be filled, so its rank can only ever subtract.
#
# The rule, in one line: DELISTED needs positive corroboration; STALE is
# measured against the cohort, never the wall clock.
# ---------------------------------------------------------------------------

LIVE = "live"
STALE = "stale"
DELISTED = "delisted"
MISSING = "missing"

#: Curated corporate-action bootstrap for hosts that have not fetched the FMP
#: delisted-companies feed yet. ADMISSION RULE: an entry requires a NAMED
#: corporate action (acquisition, take-private, re-ticker). A frozen price file
#: is NOT admissible evidence — that is exactly the fetch-failure-mistaken-for-
#: delisting error this module exists to prevent, and it is why MMC (198 days
#: frozen, still listed on NYSE) is deliberately absent. The vendor feed
#: supersedes this map wherever the two overlap.
_CURATED_DELISTINGS: dict[str, str] = {
    "RE": "Everest Re Group re-tickered to EG",
    "MRO": "Marathon Oil acquired by ConocoPhillips (COP)",
    "JNPR": "Juniper Networks acquired by Hewlett Packard Enterprise (HPE)",
    "HES": "Hess Corporation acquired by Chevron (CVX)",
    "PARA": "Paramount Global re-tickered to PSKY",
    "IPG": "Interpublic Group acquired by Omnicom (OMC)",
    "K": "Kellanova acquired by Mars (taken private)",
}

#: The curation date. Curated entries claim nothing about dates BEFORE this —
#: they are a statement about the present, not a reconstructed history — so a
#: backtest whose reference predates it sees an un-gated universe rather than a
#: back-dated one. Real dated history comes from the vendor feed.
_CURATED_AS_OF = date(2026, 8, 1)

#: Below this many names, the systemic-outage FRACTION rule is disabled: 1 stale
#: name out of 3 is 33% but is not evidence of an outage. Mirrors the
#: ``MIN_SETTLED_FOR_RATE`` floor in ``monitoring/measurement_health.py``.
_DEFAULT_MIN_COHORT = 20


@dataclass(frozen=True)
class TickerLiveness:
    """One ticker's verdict, with the evidence that produced it."""

    ticker: str
    status: str
    last_bar: date | None
    lag_days: int | None
    reason: str

    @property
    def tradeable(self) -> bool:
        return self.status == LIVE


@dataclass(frozen=True)
class LivenessVerdict:
    """The cohort verdict. ``dropped`` is always named, never a silent count."""

    reference: date | None
    entries: dict[str, TickerLiveness]
    live: list[str]
    dropped: list[str]
    systemic: bool
    note: str

    def summary(self) -> str:
        counts: dict[str, int] = {}
        for e in self.entries.values():
            counts[e.status] = counts.get(e.status, 0) + 1
        parts = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
        return f"reference={self.reference} {parts} systemic={self.systemic} — {self.note}"


def classify_liveness(
    last_bars: Mapping[str, date | None],
    *,
    delisted: Mapping[str, date | None] | None = None,
    curated: bool = True,
    reference: date | None = None,
    max_stale_days: int = 5,
    max_stale_fraction: float = 0.25,
    min_cohort: int = _DEFAULT_MIN_COHORT,
) -> LivenessVerdict:
    """Classify each ticker as live / stale / delisted / missing.

    Pure: takes the newest bar per ticker and the delisting evidence, does no
    I/O. ``EquityUniverse`` and the ``EquityDataStore`` supply the inputs.

    THREE INDEPENDENT REASONS THIS CANNOT MISTAKE AN OUTAGE FOR A DELISTING:

    1. ``DELISTED`` is only ever assigned from POSITIVE CORROBORATION — a row in
       the vendor's delisted-companies feed, or a curated named corporate
       action. It is never inferred from a lagging file, no matter how far it
       lags. The worst a fetch outage can produce is ``STALE``.
    2. Staleness is measured against ``reference`` = the COHORT's newest bar
       (unless one is passed explicitly), not wall clock. A total ingest outage,
       a weekend, and a market holiday all move every ticker together, so every
       lag stays 0 and nothing is flagged. Only a name that falls behind peers
       that DID update can go stale.
    3. Above ``max_stale_fraction`` of the cohort the verdict goes ``systemic``
       and the gate refuses to drop anything but the corroborated-dead: a broad
       failure is an infrastructure incident, and silently deleting most of a
       cross-section would corrupt the ranking far worse than the stale inputs
       would. The fraction rule is disabled below ``min_cohort`` names.

    ``MISSING`` (no price data at all) is kept distinct from ``STALE`` (data
    that stopped) because the causes differ — never fetched vs stopped updating
    — and only the second is evidence about the security.
    """
    feed: dict[str, date | None] = {
        str(k).upper(): v for k, v in (delisted or {}).items()
    }
    observed = [d for d in last_bars.values() if d is not None]
    ref = reference if reference is not None else (max(observed) if observed else None)
    curated_active = curated and ref is not None and ref >= _CURATED_AS_OF

    entries: dict[str, TickerLiveness] = {}
    n_degraded = 0
    for ticker, last_bar in last_bars.items():
        key = ticker.upper()

        # (1) Corroborated death — checked FIRST and independent of staleness.
        if key in feed:
            when = feed[key]
            if when is None or ref is None or when <= ref:
                entries[ticker] = TickerLiveness(
                    ticker,
                    DELISTED,
                    last_bar,
                    None,
                    f"delisted per vendor feed ({when or 'date unknown'})",
                )
                continue
        if curated_active and key in _CURATED_DELISTINGS:
            entries[ticker] = TickerLiveness(
                ticker,
                DELISTED,
                last_bar,
                None,
                f"delisted per curated corporate action: {_CURATED_DELISTINGS[key]}",
            )
            continue

        if last_bar is None:
            n_degraded += 1
            entries[ticker] = TickerLiveness(
                ticker, MISSING, None, None, "no price history on disk"
            )
            continue

        lag = (ref - last_bar).days if ref is not None else 0
        if lag > max_stale_days:
            n_degraded += 1
            entries[ticker] = TickerLiveness(
                ticker,
                STALE,
                last_bar,
                lag,
                (
                    f"newest bar {last_bar} lags the cohort reference {ref} by "
                    f"{lag}d (> {max_stale_days}d) with no delisting record — "
                    "unpriceable, not proven dead"
                ),
            )
            continue
        entries[ticker] = TickerLiveness(ticker, LIVE, last_bar, lag, "")

    total = len(entries)
    fraction = (n_degraded / total) if total else 0.0
    fraction_rule_armed = total >= min_cohort
    systemic = ref is None or (fraction_rule_armed and fraction > max_stale_fraction)

    if systemic:
        note = (
            "no price data at all — refusing to gate"
            if ref is None
            else (
                f"{n_degraded}/{total} names degraded ({fraction:.0%} > "
                f"{max_stale_fraction:.0%}) — treating this as a data outage, not "
                "mass delisting: only corroborated-dead names are dropped"
            )
        )
        dropped = [t for t, e in entries.items() if e.status == DELISTED]
    else:
        note = f"{n_degraded}/{total} names degraded"
        dropped = [t for t, e in entries.items() if e.status != LIVE]

    dropped_set = set(dropped)
    live = [t for t in entries if t not in dropped_set]
    if dropped:
        logger.warning(
            "equity universe liveness: dropping %d/%d — %s",
            len(dropped),
            total,
            "; ".join(f"{t}={entries[t].status}" for t in dropped[:20]),
        )
    return LivenessVerdict(ref, entries, live, dropped, systemic, note)


@dataclass(frozen=True)
class LivenessGate:
    """Configuration for the freshness/delisting gate on a universe.

    Opt-in by design. The LIVE cross-section must drop dead and unpriceable
    names; a TRAINING or BACKTEST universe generally must not, because removing
    a delisted name's history makes survivorship bias worse, not better.
    """

    data_dir: str = "data/equities"
    max_stale_days: int = 5
    max_stale_fraction: float = 0.25
    min_cohort: int = _DEFAULT_MIN_COHORT
    use_delisting_feed: bool = True
    use_curated: bool = True
    as_of: date | None = None


@dataclass
class EquityUniverse:
    """Stock universe with filtering.

    Default universe is the full S&P 500 (~503 tickers) as of early 2026.
    Optionally includes ADR large-cap tickers via ``include_adrs``.

    ``liveness`` (default ``None``) attaches the dead/stale gate to
    ``get_tickers()``, so every existing consumer — scanner, festina ranker,
    value-portfolio builder — picks it up with no call-site change. Leaving it
    ``None`` is byte-identical to the pre-gate behaviour.
    """

    tickers: list[str] = field(default_factory=lambda: list(_DEFAULT_TICKERS))
    sector_map: dict[str, str] = field(default_factory=lambda: dict(_SECTOR_MAP))
    include_adrs: bool = False
    liveness: LivenessGate | None = None

    def __post_init__(self) -> None:
        self._verdict: LivenessVerdict | None = None
        if self.include_adrs:
            adr_set = set(self.tickers)
            for t in _ADR_LARGE_CAP:
                if t not in adr_set:
                    self.tickers.append(t)
                    adr_set.add(t)
            self.tickers.sort()

    def get_tickers(self) -> list[str]:
        """Return the universe ticker list, gated when ``liveness`` is set.

        With a gate attached this is the RANKING universe: dead and unpriceable
        names are removed before the cross-section is formed. Without one it is
        the raw list, exactly as before.
        """
        if self.liveness is None:
            return list(self.tickers)
        return list(self.liveness_verdict().live)

    def liveness_verdict(self) -> LivenessVerdict:
        """Classify the universe against price freshness + delisting evidence.

        Computed once per instance (the gate reads one column from up to ~500
        parquet files; ``get_tickers()`` is called inside loops).

        DROP, not flag — for a cross-sectional ranker. A flag has nowhere to go:
        LambdaRank emits an ORDER and has no "unknown" output, so a flagged
        stale name still occupies a rank and still displaces every name below
        it. The choice is between ranking a name whose features are known-wrong
        and not ranking it, and a delisted name cannot be filled anyway. What is
        NOT dropped silently is the information: every removal is named in
        ``dropped`` with a reason, and logged.
        """
        if self._verdict is None:
            self._verdict = self._compute_liveness()
        return self._verdict

    def _compute_liveness(self) -> LivenessVerdict:
        gate = self.liveness
        if gate is None:  # pragma: no cover - guarded by callers
            raise ValueError("liveness_verdict() requires a LivenessGate")
        from sibyl.domains.equities.data.store import EquityDataStore

        store = EquityDataStore(data_dir=gate.data_dir)
        last_bars = store.price_freshness(list(self.tickers))
        feed = store.delisted_map(as_of=gate.as_of) if gate.use_delisting_feed else {}
        return classify_liveness(
            last_bars,
            delisted=feed,
            curated=gate.use_curated,
            reference=gate.as_of,
            max_stale_days=gate.max_stale_days,
            max_stale_fraction=gate.max_stale_fraction,
            min_cohort=gate.min_cohort,
        )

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
            require_live_prices: bool — attach the dead/stale liveness gate
            data_dir: str — where the gate reads prices + the delisting feed
            max_price_staleness_days: int — cohort-relative staleness window
            max_stale_fraction: float — outage ceiling above which the gate
                refuses to drop anything but corroborated-dead names

        If 'tickers' is provided, it overrides all other filters.
        Otherwise, 'sectors' narrows the default universe.

        ``require_live_prices`` defaults to False so training/backtest configs
        keep the full historical membership (dropping delisted names from a
        TRAINING universe makes survivorship bias worse). Live/paper configs
        turn it on.
        """
        gate = cls._gate_from_config(config)

        if "tickers" in config:
            tickers = config["tickers"]
            return cls(tickers=tickers, liveness=gate)

        universe = cls()

        if "sectors" in config:
            tickers = universe.filter_by_sector(config["sectors"])
            universe = cls(tickers=tickers)

        if "min_market_cap_millions" in config:
            tickers = universe.filter_by_market_cap(config["min_market_cap_millions"])
            universe = cls(tickers=tickers)

        return cls(tickers=universe.tickers, liveness=gate) if gate else universe

    @staticmethod
    def _gate_from_config(config: dict) -> LivenessGate | None:
        if not config.get("require_live_prices", False):
            return None
        defaults = LivenessGate()
        return LivenessGate(
            data_dir=str(config.get("data_dir", defaults.data_dir)),
            max_stale_days=int(
                config.get("max_price_staleness_days", defaults.max_stale_days)
            ),
            max_stale_fraction=float(
                config.get("max_stale_fraction", defaults.max_stale_fraction)
            ),
        )
