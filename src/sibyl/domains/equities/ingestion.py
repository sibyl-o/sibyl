"""Equities data ingestion pipeline.

Orchestrates fetching from Polygon, FMP, SEC EDGAR, Alpaca, and FRED
APIs into parquet files via EquityDataStore.  Async pipeline with
per-ticker error isolation and per-API rate limiting.

Usage:
    ingestion = EquityIngestion()
    counts = await ingestion.ingest("all")
    await ingestion.close()

CLI:
    sibyl ingest equities prices
    sibyl ingest equities all
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
from datetime import UTC, date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from typing import Any

import pandas as pd

from sibyl.civil import Basis, civil_day
from sibyl.domains.equities.data.pit_availability import next_trading_day
from sibyl.domains.equities.data.store import EquityDataStore
from sibyl.domains.equities.data.universe import EquityUniverse
from sibyl.monitoring.freshness_sidecar import write_last_check_sidecar
from sibyl.trading.festina.nyse_calendar import (
    COVERAGE_WARN_DAYS,
    coverage_days_left,
    is_trading_day,
    session_close_hour_et,
)

logger = logging.getLogger(__name__)


def _warn_if_calendar_lapsing(now_utc: datetime | None = None) -> bool:
    """Log a WARNING, and return True, once the NYSE holiday table is within
    ``COVERAGE_WARN_DAYS`` of its last covered date. Past it every snapshot's decision
    session would be computed with weekends only, so a holiday would misdate rows."""
    instant = _now_utc() if now_utc is None else now_utc
    left = coverage_days_left(civil_day(instant, Basis.NYSE_SESSION))
    if left > COVERAGE_WARN_DAYS:
        return False
    logger.warning(
        "NYSE holiday calendar covers only %d more day(s) (sibyl/trading/festina/"
        "nyse_calendar.py COVERAGE_END): extend it, or snapshot rows will misdate "
        "around holidays",
        left,
    )
    return True


def _now_utc() -> datetime:
    """The current instant, UTC-aware. A module seam so tests can freeze the clock."""
    return datetime.now(UTC)


def _decision_session_day(now_utc: datetime | None = None) -> str:
    """The NYSE session whose DECISION a snapshot taken at ``now_utc`` can inform,
    ``YYYY-MM-DD``: the date every now-anchored equities snapshot row carries.

    * Taken BEFORE that day's close on an NYSE session day -> that session day.
    * Taken AT or AFTER the close (``>=``: 16:00:00 ET exactly is already the next
      session), or on a weekend/holiday -> the NEXT NYSE session day.

    The close is the session's own close: 13:00 ET on a half day
    (``session_close_hour_et``), so a 13:30 snapshot on 2026-11-27 already postdates
    that session and belongs to the next one. That is the point-in-time reading: a
    row dated D must be knowable before D's close, because the training assembly
    slices ``date <= as_of`` (ADR-028 addendum 2026-10-27).

    The arithmetic is in America/New_York (``Basis.NYSE_SESSION``), never the host
    zone. The holiday list covers 2024-2027; outside it ``is_trading_day`` and
    ``next_trading_day`` know weekends only, as they do everywhere else.

    History: ``pd.Timestamp.now()`` read the HOST's zone (gmk = ET, CI = UTC) and
    three lanes stamped the UTC day, so one run wrote a different date per machine,
    and an evening run stamped a row its own session could not have seen.
    """
    instant = _now_utc() if now_utc is None else now_utc
    day = civil_day(instant, Basis.NYSE_SESSION)  # raises on a naive instant
    local = instant.astimezone(Basis.NYSE_SESSION.zone)
    if is_trading_day(day) and local.time() < dt_time(session_close_hour_et(day)):
        return day.isoformat()
    return next_trading_day(day).isoformat()


# Rate-limit delays (seconds between requests per API).
_POLYGON_DELAY = 12.5  # 5 calls/min free tier
_FMP_DELAY = 0.20  # 300 calls/min Starter tier
_EDGAR_DELAY = 0.15  # 10 req/sec
_ALPACA_DELAY = 0.3  # 200 req/min
_FRED_DELAY = 0.5  # 120 req/min

# FMP endpoints that return HTTP errors on the current tier (Starter/Premium).
# These are gated to avoid ~2200 wasted HTTP calls per ingestion cycle.
# Remove entries here once a higher-tier FMP plan is purchased.
# Re-add entries here if downgrading to free tier.
#
# `financial_scores` was removed 2026-08-01: a live entitlement probe against the
# production key returned HTTP 200 with altmanZScore/piotroskiScore — the exact
# keys `fetch_financial_scores` maps — and that fetcher's own docstring already
# recorded the endpoint as "verified available on the current key". So the gate
# was suppressing a working, paid-for endpoint, leaving the Piotroski/Altman
# quality inputs empty. Gating an endpoint that works is indistinguishable
# downstream from an endpoint that returns nothing, which is why it survived:
# both produce an absent feature and no error.
_FMP_GATED_ENDPOINTS: frozenset[str] = frozenset()

# Maximum age (in seconds) for cached data before re-fetching.
_CACHE_MAX_AGE = 24 * 3600  # 24 hours

# Valid source names for the ``ingest`` method.
VALID_SOURCES = frozenset(
    {
        # Tier 1
        "prices",
        "fundamentals",
        "filings",
        "insider",
        "earnings",
        # Tier 2
        "news",
        "institutional",
        "short",
        "estimates",
        "events",
        "price_targets",
        "peers",
        "grades",
        "growth",
        # Tier 3
        "fmp_value",
        "cash_flow",
        "options",
        "transcripts",
        "congressional",
        "financial_scores",
        "macro",
        # Tier 4 (Unusual Whales)
        "dark_pool",
        "uw_flow",
        "uw_congressional",
        "uw_market_tide",
        "uw_insider",
        "uw_greeks",
        "uw_volatility",
        "uw_shorts",
        "uw_net_premium",
        "uw_max_pain",
        "uw_oi_change",
        "uw_options_volume",
        "uw_gamma_walls",
        "uw_inst_ownership",
        "uw_analysts",
        "uw_seasonality",
        "uw_market_wide",
        "uw_earnings",
        "fmp_extended",
        # Orchestrator
        "all",
    }
)

# FRED series used by equities extractor macro features.
_FRED_SERIES = [
    "VIXCLS",
    "DGS10",
    "DGS2",
    "DTWEXBGS",
    "DBAA",
    "DAAA",
    "T10Y2Y",  # 10Y-2Y yield curve spread
    "BAMLH0A0HYM2",  # ICE BofA High Yield spread
    "ICSA",  # Initial jobless claims (weekly)
    "UNRATE",  # Unemployment rate (monthly)
    "CPIAUCSL",  # CPI index (monthly)
    "T10YIE",  # 10Y breakeven inflation rate
    "DFF",  # Effective federal funds rate
]


# `_write_last_check_sidecar` (formerly defined here) extracted to
# `sibyl.monitoring.freshness_sidecar.write_last_check_sidecar` so non-equity
# domains (e.g. weather) can use the same pattern. Local alias kept so the
# 7 existing call sites below don't have to change. New callers should import
# `write_last_check_sidecar` directly from `sibyl.monitoring.freshness_sidecar`.
_write_last_check_sidecar = write_last_check_sidecar


def _log_undated(lane: str, ticker: str, series) -> None:
    """Surface records dropped for a missing/unparseable date.

    Dropping is deliberate — stamping an undated record with *today* would
    fabricate history. But a silent drop hides schema drift (e.g. UW
    renaming `market_date`), which would look like "the backfill just
    stopped working" with no signal. So the count is logged.
    """
    if series.dropped_undated:
        logger.warning(
            "%s %s: dropped %d record(s) with a missing/unparseable date "
            "(NOT stamped today — would fabricate history)",
            lane,
            ticker,
            series.dropped_undated,
        )


# Per-lane cache TTLs (seconds) for the generic UW per-ticker lanes. Slow-moving
# data needn't be refetched on every daily run — 13F institutional ownership
# updates quarterly, seasonality is a static monthly pattern. Daily options
# lanes (net_premium, max_pain, oi_change, options_volume, gamma_walls) are
# deliberately absent → always refetched. A 7-day TTL means each slow lane hits
# UW ~once/week/ticker instead of daily (≈ −85% of those lanes' call volume).
_UW_LANE_TTL_S: dict[str, float] = {
    "uw_inst_ownership": 7 * 86_400.0,  # 13F — quarterly
    "uw_seasonality": 7 * 86_400.0,  # monthly seasonal pattern
}


class EquityIngestion:
    """Orchestrate equities data ingestion from multiple APIs to parquet.

    Args:
        store: EquityDataStore instance (created if None).
        universe: EquityUniverse instance (created if None).
        data_dir: Root data directory for parquet files.
        polygon_rate_delay: Seconds between Polygon API calls.
        edgar_rate_delay: Seconds between EDGAR API calls.
        fmp_rate_delay: Seconds between FMP API calls.
    """

    def __init__(
        self,
        store: EquityDataStore | None = None,
        universe: EquityUniverse | None = None,
        *,
        data_dir: str = "data/equities",
        polygon_rate_delay: float = _POLYGON_DELAY,
        edgar_rate_delay: float = _EDGAR_DELAY,
        fmp_rate_delay: float = _FMP_DELAY,
        alpaca_rate_delay: float = _ALPACA_DELAY,
        cache_max_age: int = _CACHE_MAX_AGE,
        alert_manager=None,
    ) -> None:
        self._store = store or EquityDataStore(data_dir=data_dir)
        self._universe = universe or EquityUniverse()
        self._data_dir = Path(data_dir)
        self._polygon_delay = polygon_rate_delay
        self._edgar_delay = edgar_rate_delay
        self._fmp_delay = fmp_rate_delay
        self._alpaca_delay = alpaca_rate_delay
        self._cache_max_age = cache_max_age
        self._alert_manager = alert_manager

        # Lazy-initialised fetchers (created on first use).
        self._price_fetcher = None
        self._fundamental_fetcher = None
        self._earnings_fetcher = None
        self._filing_fetcher = None
        self._insider_fetcher = None
        self._news_fetcher = None
        self._institutional_fetcher = None
        self._short_interest_fetcher = None
        self._options_flow_fetcher = None
        self._transcript_fetcher = None
        self._congressional_fetcher = None
        self._price_target_fetcher = None
        self._peer_fetcher = None

    # ── Fetcher access (lazy init) ────────────────────────────

    def _get_price_fetcher(self):
        if self._price_fetcher is None:
            from sibyl.domains.equities.data.price_fetcher import EquityPriceFetcher

            self._price_fetcher = EquityPriceFetcher()
        return self._price_fetcher

    def _get_fundamental_fetcher(self):
        if self._fundamental_fetcher is None:
            from sibyl.domains.equities.data.fundamental_fetcher import FundamentalFetcher

            self._fundamental_fetcher = FundamentalFetcher()
        return self._fundamental_fetcher

    def _get_earnings_fetcher(self):
        if self._earnings_fetcher is None:
            from sibyl.domains.equities.data.earnings_fetcher import EarningsFetcher

            self._earnings_fetcher = EarningsFetcher()
        return self._earnings_fetcher

    def _get_filing_fetcher(self):
        if self._filing_fetcher is None:
            from sibyl.domains.equities.data.filing_fetcher import FilingFetcher

            self._filing_fetcher = FilingFetcher()
        return self._filing_fetcher

    def _get_insider_fetcher(self):
        if self._insider_fetcher is None:
            from sibyl.domains.equities.data.insider_fetcher import InsiderFetcher

            self._insider_fetcher = InsiderFetcher()
        return self._insider_fetcher

    def _get_news_fetcher(self):
        if self._news_fetcher is None:
            from sibyl.domains.equities.data.news_fetcher import EquityNewsFetcher

            self._news_fetcher = EquityNewsFetcher()
        return self._news_fetcher

    def _get_institutional_fetcher(self):
        if self._institutional_fetcher is None:
            from sibyl.domains.equities.data.institutional_fetcher import InstitutionalFetcher

            self._institutional_fetcher = InstitutionalFetcher()
        return self._institutional_fetcher

    def _get_short_interest_fetcher(self):
        if self._short_interest_fetcher is None:
            from sibyl.domains.equities.data.short_interest_fetcher import ShortInterestFetcher

            self._short_interest_fetcher = ShortInterestFetcher()
        return self._short_interest_fetcher

    def _get_options_flow_fetcher(self):
        if self._options_flow_fetcher is None:
            from sibyl.domains.equities.data.options_flow_fetcher import OptionsFlowFetcher

            self._options_flow_fetcher = OptionsFlowFetcher()
        return self._options_flow_fetcher

    def _get_transcript_fetcher(self):
        if self._transcript_fetcher is None:
            from sibyl.domains.equities.data.transcript_fetcher import TranscriptFetcher

            self._transcript_fetcher = TranscriptFetcher()
        return self._transcript_fetcher

    def _get_congressional_fetcher(self):
        if self._congressional_fetcher is None:
            from sibyl.domains.equities.data.congressional_fetcher import CongressionalFetcher

            self._congressional_fetcher = CongressionalFetcher()
        return self._congressional_fetcher

    def _get_price_target_fetcher(self):
        if self._price_target_fetcher is None:
            from sibyl.domains.equities.data.price_target_fetcher import PriceTargetFetcher

            self._price_target_fetcher = PriceTargetFetcher()
        return self._price_target_fetcher

    def _get_peer_fetcher(self):
        if self._peer_fetcher is None:
            from sibyl.domains.equities.data.peer_fetcher import FmpPeerFetcher

            self._peer_fetcher = FmpPeerFetcher()
        return self._peer_fetcher

    # ── Cache freshness check ─────────────────────────────────

    def _is_fresh(self, ticker: str, data_type: str) -> bool:
        """Check if stored data for *ticker* is younger than cache_max_age.

        Returns True (skip re-fetch) when the parquet file exists and its
        mtime is within ``self._cache_max_age`` seconds of now.
        """
        import time

        try:
            if not self._store.has_data(ticker, data_type):
                return False
        except ValueError:
            return False

        # M6: Resolve the parquet file path via the store's path helpers.
        # Extended to cover all data types with known path helpers.
        path_map = {
            "prices": "_price_path",
            "fundamentals": "_fundamental_path",
            "earnings": "_earnings_path",
            "filings": "_filing_meta_path",
            "insider": "_insider_path",
            "news": "_news_path",
            "institutional": "_institutional_path",
            "short_interest": "_short_interest_path",
            "estimates": "_estimates_path",
            "options_flow": "_options_flow_path",
            "congressional": "_congressional_path",
            "price_targets": "_price_target_path",
            "peers": "_peers_path",
            "grades": "_grades_path",
            "growth": "_growth_path",
            "financial_scores": "_financial_score_path",
            "dark_pool": "_dark_pool_path",
            "uw_flow": "_uw_flow_path",
            "uw_congressional": "_uw_congressional_path",
        }
        helper_name = path_map.get(data_type)
        if helper_name is None:
            return False
        if not hasattr(self._store, helper_name):
            return False

        path = getattr(self._store, helper_name)(ticker)
        if not path.exists():
            return False

        age = time.time() - path.stat().st_mtime
        return bool(age < self._cache_max_age)

    def _lane_parquet_fresh(self, name: str, ticker: str, ttl_s: float) -> bool:
        """True when ``{name}/{ticker}.parquet`` exists and is younger than ttl_s.

        Freshness check for the generic UW lanes, which write straight to
        ``_store._dir/<lane>/<TICKER>.parquet`` (outside the store path helpers
        that :meth:`_is_fresh` resolves). Lets slow-moving lanes skip the API
        call when recent data is already on disk.
        """
        import time

        path = self._store._dir / name / f"{ticker.upper()}.parquet"
        if not path.exists():
            return False
        return bool((time.time() - path.stat().st_mtime) < ttl_s)

    # ── Public API ────────────────────────────────────────────

    async def ingest(
        self,
        source: str = "all",
        *,
        tickers: list[str] | None = None,
        lookback_days: int = 1300,  # M17: Increased from 1100 for 252d feature margin
    ) -> dict[str, int]:
        """Run ingestion for the specified source(s).

        Args:
            source: Data source name or ``"all"`` for everything.
            tickers: Override universe tickers.
            lookback_days: How far back to fetch price data (default ~3.5yr).

        Returns:
            Dict mapping source name to total rows saved.
        """
        if source not in VALID_SOURCES:
            raise ValueError(f"Unknown source: {source!r}. Valid: {sorted(VALID_SOURCES)}")

        ticker_list = tickers or self._universe.get_tickers()
        counts: dict[str, int] = {}
        _warn_if_calendar_lapsing()

        if source == "all":
            # 6 lanes by upstream host. Each lane keeps its internal serial
            # pacing (sleep budget) to respect the upstream's rate limit; lanes
            # run concurrently because they hit independent hosts. The slowest
            # lane (UW: ~74 min serial) now overlaps with FMP (~60 min serial)
            # and EDGAR (~25 min) — total wall-clock dominated by max(lane).
            #
            # Pre-2026-04-19 this was 40 stages strictly sequential and took
            # ~90 min, which timed out at the 7200s systemd limit. Lane-bucketed
            # version targets ~25-35 min wall-clock.
            import time as _time

            _t0 = _time.monotonic()
            _completed: list[str] = []
            _completed_lock = asyncio.Lock()

            async def _lane(name: str, *steps: tuple[str, Any]) -> dict[str, int]:
                """Run a sequence of (label, awaitable_factory) tuples serially."""
                lane_counts: dict[str, int] = {}
                lane_t0 = _time.monotonic()
                for label, factory in steps:
                    try:
                        result = await factory()
                        lane_counts.update(result)
                    except Exception as exc:
                        logger.warning("ingestion %s/%s failed: %s", name, label, exc)
                    async with _completed_lock:
                        _completed.append(f"{name}/{label}")
                        elapsed = _time.monotonic() - _t0
                        logger.info(
                            "ingestion lane=%s [%d done] %s (%.0fs total)",
                            name,
                            len(_completed),
                            label,
                            elapsed,
                        )
                logger.info(
                    "ingestion lane=%s complete (%.0fs lane time)",
                    name,
                    _time.monotonic() - lane_t0,
                )
                return lane_counts

            lanes = await asyncio.gather(
                _lane(
                    "alpaca",
                    ("prices", lambda: self._ingest_prices(ticker_list, lookback_days)),
                ),
                _lane(
                    "polygon",
                    ("options_flow", lambda: self._ingest_options_flow(ticker_list)),
                ),
                _lane(
                    "fred",
                    ("macro", lambda: self._ingest_macro()),
                ),
                _lane(
                    "edgar",
                    ("filings", lambda: self._ingest_filings(ticker_list)),
                    ("insider", lambda: self._ingest_insider(ticker_list)),
                    ("congressional", lambda: self._ingest_congressional(ticker_list)),
                    # ADR-004 SEC events
                    ("sec_8k_events", lambda: self._ingest_sec_8k_events(ticker_list)),
                    ("sec_13d_filings", lambda: self._ingest_sec_13d_filings(ticker_list)),
                ),
                _lane(
                    "fmp",
                    ("fundamentals", lambda: self._ingest_fundamentals(ticker_list)),
                    ("earnings", lambda: self._ingest_earnings(ticker_list)),
                    ("estimates", lambda: self._ingest_estimates(ticker_list)),
                    ("short_interest", lambda: self._ingest_short_interest(ticker_list)),
                    ("institutional", lambda: self._ingest_institutional(ticker_list)),
                    ("transcripts", lambda: self._ingest_transcripts(ticker_list)),
                    ("events", lambda: self._ingest_events(ticker_list)),
                    ("news", lambda: self._ingest_news(ticker_list)),
                    ("price_targets", lambda: self._ingest_price_targets(ticker_list)),
                    ("peers", lambda: self._ingest_peers(ticker_list)),
                    ("grades", lambda: self._ingest_grades(ticker_list)),
                    ("growth", lambda: self._ingest_growth(ticker_list)),
                    ("cash_flow", lambda: self._ingest_cash_flow(ticker_list)),
                    ("fmp_value", lambda: self._ingest_fmp_value(ticker_list)),
                    ("financial_scores", lambda: self._ingest_financial_scores(ticker_list)),
                    ("fmp_extended", lambda: self._ingest_fmp_extended(ticker_list)),
                    # ADR-004 forward calendars (cross-ticker)
                    ("fmp_forward_calendars", lambda: self._ingest_fmp_forward_calendars()),
                ),
                _lane(
                    "uw",
                    ("dark_pool", lambda: self._ingest_dark_pool(ticker_list)),
                    ("uw_flow", lambda: self._ingest_uw_flow(ticker_list)),
                    ("uw_congressional", lambda: self._ingest_uw_congressional(ticker_list)),
                    ("uw_market_tide", lambda: self._ingest_uw_market_tide()),
                    ("uw_insider", lambda: self._ingest_uw_insider(ticker_list)),
                    ("uw_greeks", lambda: self._ingest_uw_greeks(ticker_list)),
                    ("uw_volatility", lambda: self._ingest_uw_volatility(ticker_list)),
                    ("uw_shorts", lambda: self._ingest_uw_shorts(ticker_list)),
                    ("uw_net_premium", lambda: self._ingest_uw_net_premium(ticker_list)),
                    ("uw_max_pain", lambda: self._ingest_uw_max_pain(ticker_list)),
                    ("uw_oi_change", lambda: self._ingest_uw_oi_change(ticker_list)),
                    ("uw_options_volume", lambda: self._ingest_uw_options_volume(ticker_list)),
                    ("uw_gamma_walls", lambda: self._ingest_uw_gamma_walls(ticker_list)),
                    ("uw_inst_ownership", lambda: self._ingest_uw_inst_ownership(ticker_list)),
                    ("uw_analysts", lambda: self._ingest_uw_analysts(ticker_list)),
                    ("uw_seasonality", lambda: self._ingest_uw_seasonality(ticker_list)),
                    ("uw_market_wide", lambda: self._ingest_uw_market_wide()),
                    ("uw_earnings", lambda: self._ingest_uw_earnings(ticker_list)),
                    # ADR-004 fan-out
                    ("uw_etf_holdings", lambda: self._ingest_uw_etf_holdings()),
                    ("uw_insider_flow", lambda: self._ingest_uw_insider_flow(ticker_list)),
                ),
                _lane(
                    "finnhub",
                    ("finnhub_earnings_calendar", lambda: self._ingest_finnhub_earnings_calendar()),
                ),
            )
            for lane_counts in lanes:
                counts.update(lane_counts)
            logger.info(
                "ingestion ALL complete in %.0fs (46 stages across 7 lanes)",
                _time.monotonic() - _t0,
            )
        else:
            dispatch = {
                "prices": lambda: self._ingest_prices(ticker_list, lookback_days),
                "fundamentals": lambda: self._ingest_fundamentals(ticker_list),
                "earnings": lambda: self._ingest_earnings(ticker_list),
                "filings": lambda: self._ingest_filings(ticker_list),
                "insider": lambda: self._ingest_insider(ticker_list),
                "news": lambda: self._ingest_news(ticker_list),
                "institutional": lambda: self._ingest_institutional(ticker_list),
                "short": lambda: self._ingest_short_interest(ticker_list),
                "estimates": lambda: self._ingest_estimates(ticker_list),
                "events": lambda: self._ingest_events(ticker_list),
                "options": lambda: self._ingest_options_flow(ticker_list),
                "transcripts": lambda: self._ingest_transcripts(ticker_list),
                "congressional": lambda: self._ingest_congressional(ticker_list),
                "price_targets": lambda: self._ingest_price_targets(ticker_list),
                "peers": lambda: self._ingest_peers(ticker_list),
                "grades": lambda: self._ingest_grades(ticker_list),
                "growth": lambda: self._ingest_growth(ticker_list),
                "cash_flow": lambda: self._ingest_cash_flow(ticker_list),
                "fmp_value": lambda: self._ingest_fmp_value(ticker_list),
                "financial_scores": lambda: self._ingest_financial_scores(ticker_list),
                "macro": lambda: self._ingest_macro(),
                "dark_pool": lambda: self._ingest_dark_pool(ticker_list),
                "uw_flow": lambda: self._ingest_uw_flow(ticker_list),
                "uw_congressional": lambda: self._ingest_uw_congressional(ticker_list),
                "uw_market_tide": lambda: self._ingest_uw_market_tide(),
                "uw_insider": lambda: self._ingest_uw_insider(ticker_list),
                "uw_greeks": lambda: self._ingest_uw_greeks(ticker_list),
                "uw_volatility": lambda: self._ingest_uw_volatility(ticker_list),
                "uw_shorts": lambda: self._ingest_uw_shorts(ticker_list),
                "uw_net_premium": lambda: self._ingest_uw_net_premium(ticker_list),
                "uw_max_pain": lambda: self._ingest_uw_max_pain(ticker_list),
                "uw_oi_change": lambda: self._ingest_uw_oi_change(ticker_list),
                "uw_options_volume": lambda: self._ingest_uw_options_volume(ticker_list),
                "uw_gamma_walls": lambda: self._ingest_uw_gamma_walls(ticker_list),
                "uw_inst_ownership": lambda: self._ingest_uw_inst_ownership(ticker_list),
                "uw_analysts": lambda: self._ingest_uw_analysts(ticker_list),
                "uw_seasonality": lambda: self._ingest_uw_seasonality(ticker_list),
                "uw_market_wide": lambda: self._ingest_uw_market_wide(),
                "uw_earnings": lambda: self._ingest_uw_earnings(ticker_list),
                "fmp_extended": lambda: self._ingest_fmp_extended(ticker_list),
                # ADR-004 fan-out sources
                "uw_etf_holdings": lambda: self._ingest_uw_etf_holdings(),
                "uw_insider_flow": lambda: self._ingest_uw_insider_flow(ticker_list),
                "fmp_forward_calendars": lambda: self._ingest_fmp_forward_calendars(),
                "sec_8k_events": lambda: self._ingest_sec_8k_events(ticker_list),
                "sec_13d_filings": lambda: self._ingest_sec_13d_filings(ticker_list),
                "finnhub_earnings_calendar": lambda: self._ingest_finnhub_earnings_calendar(),
            }
            counts.update(await dispatch[source]())

        return counts

    async def close(self) -> None:
        """Close all open HTTP clients."""
        closeable = [
            self._price_fetcher,
            self._fundamental_fetcher,
            self._earnings_fetcher,
            self._filing_fetcher,
            self._insider_fetcher,
            self._news_fetcher,
            self._institutional_fetcher,
            self._short_interest_fetcher,
            self._options_flow_fetcher,
            self._transcript_fetcher,
            self._congressional_fetcher,
            self._price_target_fetcher,
            self._peer_fetcher,
            getattr(self, "_uw_client", None),
        ]
        for fetcher in closeable:
            if fetcher is not None and hasattr(fetcher, "close"):
                try:
                    await fetcher.close()
                except Exception:
                    pass

    # ── Tier 1: Core Sources ─────────────────────────────────

    async def _ingest_prices(
        self,
        tickers: list[str],
        lookback_days: int,
    ) -> dict[str, int]:
        """Fetch daily OHLCV from Alpaca IEX feed and save to parquet.

        Uses Alpaca IEX (free, no rate limit, 6+ year history) instead of
        Polygon (5 calls/min, 2 year max).  Falls back to Polygon if
        Alpaca credentials are unavailable.
        """
        fetcher = self._get_price_fetcher()
        end = date.today()
        start = end - timedelta(days=lookback_days)
        total = 0

        for i, ticker in enumerate(tickers):
            if self._is_fresh(ticker, "prices"):
                logger.debug("prices cache fresh for %s, skipping", ticker)
                continue
            try:
                df = await fetcher.fetch_daily(ticker, start, end)
                if not df.empty:
                    total += self._store.save_prices(ticker, df)
                logger.info("prices [%d/%d] %s: %d rows", i + 1, len(tickers), ticker, len(df))
            except Exception:
                logger.warning("prices failed for %s", ticker, exc_info=True)
            await asyncio.sleep(self._alpaca_delay)

        return {"prices": total}

    async def _ingest_fundamentals(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch fundamentals via Finnhub (primary) with FMP profile fallback.

        Finnhub ``get_basic_financials`` with ``include_series=true`` provides
        quarterly PE, PB, PS, ROE, ROA, margins, debt ratios, ROIC, EV/EBITDA —
        everything FMP gates behind Premium (ratios, key-metrics endpoints).

        FMP Starter is still used for income/balance/cashflow statements.
        """
        import httpx

        finnhub_key = os.environ.get("FINNHUB_API_KEY", "")
        if not finnhub_key:
            logger.warning("FINNHUB_API_KEY not set, falling back to FMP for fundamentals")
            return await self._ingest_fundamentals_fmp(tickers)

        total = 0
        skipped = 0
        # Finnhub free tier: 60 calls/min → 1s delay is safe
        finnhub_delay = 1.1

        async with httpx.AsyncClient(timeout=30.0) as client:
            for i, ticker in enumerate(tickers):
                if self._is_fresh(ticker, "fundamentals"):
                    skipped += 1
                    continue
                try:
                    resp = await client.get(
                        "https://finnhub.io/api/v1/stock/metric",
                        params={
                            "symbol": ticker,
                            "metric": "all",
                            "token": finnhub_key,
                        },
                    )
                    resp.raise_for_status()
                    data = resp.json()

                    rows = self._finnhub_to_fundamentals(data)
                    if rows:
                        df = pd.DataFrame(rows)
                        total += self._store.save_fundamentals(ticker, df)

                    logger.info(
                        "fundamentals [%d/%d] %s: %d rows (finnhub)",
                        i + 1,
                        len(tickers),
                        ticker,
                        len(rows),
                    )
                except Exception:
                    logger.warning("fundamentals failed for %s", ticker, exc_info=True)

                await asyncio.sleep(finnhub_delay)

        if skipped:
            logger.info("fundamentals: skipped %d/%d tickers (cache fresh)", skipped, len(tickers))
        return {"fundamentals": total}

    async def _ingest_fundamentals_fmp(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Legacy FMP-based fundamentals (fallback when Finnhub unavailable)."""
        fetcher = self._get_fundamental_fetcher()
        total = 0

        for i, ticker in enumerate(tickers):
            if self._is_fresh(ticker, "fundamentals"):
                continue
            try:
                # FMP /stable tier-gating (verified 2026-05-10): /ratios and
                # /key-metrics with period=quarter return "Premium Query
                # Parameter" errors on the current subscription, leaving
                # ingest writing all-NaN rows. v9_20260510 retrain pruned
                # 370/542 features as a result and IR collapsed 1.056→0.734.
                # Annual works on the current tier; limit=10 ≈ same history
                # depth as the prior 20 quarters. /financial-growth still
                # accepts quarter, so leave that endpoint alone.
                ratios = await fetcher.fetch_ratios(ticker, period="annual", limit=10)
                await asyncio.sleep(self._fmp_delay)
                key_metrics = await fetcher.fetch_key_metrics(ticker, period="annual", limit=10)
                await asyncio.sleep(self._fmp_delay)
                profile = await fetcher.fetch_profile(ticker)
                await asyncio.sleep(self._fmp_delay)
                growth = None
                if "financial_growth" not in _FMP_GATED_ENDPOINTS:
                    growth = await fetcher.fetch_financial_growth(
                        ticker,
                        period="quarter",
                        limit=20,
                    )
                    await asyncio.sleep(self._fmp_delay)
                # Point-in-time availability: the raw income statement's
                # acceptedDate is the ONLY honest availability signal for the
                # ratio/key-metric features (those endpoints carry no filing
                # date). Fetched unconditionally — gating it behind an env flag
                # is why the stored panel had no availability axis at all. Cost
                # is one extra FMP call per ticker; without it every row would
                # fall back to the +90d deadline and lose ~2 months of usable
                # history per filing.
                income_statement = await fetcher.fetch_income_statement(
                    ticker, period="annual", limit=10
                )
                await asyncio.sleep(self._fmp_delay)
                rows = self._merge_fundamentals(
                    ratios, key_metrics, profile, growth, income_statement=income_statement
                )
                if rows:
                    df = pd.DataFrame(rows)
                    total += self._store.save_fundamentals(ticker, df)
                logger.info(
                    "fundamentals [%d/%d] %s: %d rows (fmp)",
                    i + 1,
                    len(tickers),
                    ticker,
                    len(rows),
                )
            except Exception:
                logger.warning("fundamentals failed for %s", ticker, exc_info=True)
        return {"fundamentals": total}

    @staticmethod
    def _finnhub_to_fundamentals(data: dict) -> list[dict]:
        """Convert Finnhub basic_financials response to _FUNDAMENTAL_COLS rows.

        Finnhub quarterly series provides time-indexed ratios that map
        directly to Sibyl's fundamentals schema.  The ``metric`` snapshot
        fills the most-recent period for any missing series.
        """
        series = data.get("series", {})
        quarterly = series.get("quarterly", {})
        metric = data.get("metric", {})

        # Mapping: Sibyl column → Finnhub quarterly series key
        COL_MAP = {
            "pe": "peTTM",
            "pb": "pb",
            "ps": "psTTM",
            "ev_ebitda": "evEbitdaTTM",
            "roe": "roeTTM",
            "roa": "roaTTM",
            "current_ratio": "currentRatio",
            "gross_margin": "grossMargin",
            "operating_margin": "operatingMargin",
            "net_margin": "netMargin",
            "payout_ratio": "payoutRatioTTM",
            "roic": "roicTTM",
            "ev_to_revenue": "evRevenueTTM",
            "debt_to_equity": "totalDebtToEquity",
            "revenue_per_share": "salesPerShare",
            # C2: was fcf_yield (100x error). Yield computed in extractor.
            "fcf_per_share": "fcfPerShareTTM",
        }

        # Collect all dates from quarterly series
        by_date: dict[str, dict] = {}
        for sibyl_col, fh_key in COL_MAP.items():
            entries = quarterly.get(fh_key, [])
            for entry in entries:
                period = entry.get("period", "")
                if not period:
                    continue
                row = by_date.setdefault(period, {"date": period})
                row[sibyl_col] = entry.get("v")

        # Fill dividend_yield from metric snapshot (not in quarterly series)
        # H19 FIX: Finnhub dividendYieldIndicatedAnnual is in percentage form
        # (e.g., 2.5 for 2.5%). Normalize to decimal (0.025) for consistency
        # with the rest of the fundamentals schema. Guard against already-decimal
        # values (< 1.0) in case API format changes.
        if metric.get("dividendYieldIndicatedAnnual") is not None and by_date:
            most_recent = max(by_date.keys())
            raw_yield = float(metric["dividendYieldIndicatedAnnual"])
            # If > 1.0, treat as percentage and convert to decimal
            div_yield = raw_yield / 100.0 if raw_yield > 1.0 else raw_yield
            by_date[most_recent].setdefault("dividend_yield", div_yield)

        # H15 FIX: Add growth metrics from Finnhub metric snapshot.
        # Finnhub provides YoY growth rates in the ``metric`` dict that the
        # quarterly series does not include. Fill into most recent period.
        _GROWTH_MAP = {
            "revenue_growth_yoy": "revenueGrowthQuarterlyYoy",
            "earnings_growth_yoy": "epsGrowthQuarterlyYoy",
        }
        if by_date:
            most_recent_g = max(by_date.keys())
            for sibyl_key, fh_key in _GROWTH_MAP.items():
                val = metric.get(fh_key)
                if val is not None:
                    # Finnhub returns percentage (e.g., 15.0 for 15%) — convert to decimal
                    by_date[most_recent_g].setdefault(sibyl_key, float(val) / 100.0)

        # Compute margin_expansion (operating margin QoQ change)
        sorted_dates = sorted(by_date.keys())
        for i, d in enumerate(sorted_dates):
            if i > 0:
                prev = by_date[sorted_dates[i - 1]]
                curr_margin = by_date[d].get("operating_margin")
                prev_margin = prev.get("operating_margin")
                if curr_margin is not None and prev_margin is not None:
                    try:
                        by_date[d]["margin_expansion"] = float(curr_margin) - float(prev_margin)
                    except (ValueError, TypeError):
                        pass

        # Point-in-time availability. Finnhub is the PRIMARY fundamentals lane
        # (FMP is the no-API-key fallback) and its ``series.quarterly`` entries
        # are keyed on the fiscal ``period`` with NO filing date of any kind —
        # so there is no vendor availability signal to inherit and every row is
        # an honest ``assumed_lag`` at the 10-Q deadline. Marking it as such is
        # the point: a downstream reader can tell a deadline from a fact and,
        # when the axis matters, prefer the FMP lane that carries acceptedDate.
        from sibyl.domains.equities.data.pit_availability import (
            AVAILABLE_DATE_COL,
            AVAILABLE_SOURCE_COL,
            available_date_with_source,
        )

        for d, row in by_date.items():
            avail, source = available_date_with_source(d, None, period_type="quarter")
            row[AVAILABLE_DATE_COL] = avail
            row[AVAILABLE_SOURCE_COL] = source

        return list(by_date.values())

    async def _ingest_filings(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch 10-K + 10-Q filing metadata from EDGAR."""
        fetcher = self._get_filing_fetcher()
        total = 0

        for i, ticker in enumerate(tickers):
            try:
                filings_10k = await fetcher.fetch_recent_filings(
                    ticker,
                    form_type="10-K",
                    limit=3,
                )
                await asyncio.sleep(self._edgar_delay)

                filings_10q = await fetcher.fetch_recent_filings(
                    ticker,
                    form_type="10-Q",
                    limit=6,
                )
                await asyncio.sleep(self._edgar_delay)

                all_filings = filings_10k + filings_10q
                if all_filings:
                    rows = [
                        {
                            "date": f.get("filing_date", ""),
                            "form_type": f.get("form_type", ""),
                            "accession_number": f.get("accession_number", ""),
                            "primary_document_url": f.get("primary_document_url", ""),
                        }
                        for f in all_filings
                    ]
                    df = pd.DataFrame(rows)
                    # M15: Deduplicate by accession_number to avoid duplicate filings
                    if "accession_number" in df.columns:
                        df = df.drop_duplicates(subset=["accession_number"], keep="first")
                    total += self._store.save_filing_meta(ticker, df)

                logger.info(
                    "filings [%d/%d] %s: %d filings",
                    i + 1,
                    len(tickers),
                    ticker,
                    len(all_filings),
                )
            except Exception:
                logger.warning("filings failed for %s", ticker, exc_info=True)

        _write_last_check_sidecar(
            self._store._dir / "filings",
            source="filings",
            universe_size=len(tickers),
            tickers_with_signals=total,
        )
        return {"filings": total}

    async def _ingest_insider(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch Form 4 insider transactions from EDGAR."""
        fetcher = self._get_insider_fetcher()
        total = 0

        for i, ticker in enumerate(tickers):
            try:
                txns = await fetcher.fetch_insider_txns(ticker, days=365)
                if txns:
                    df = pd.DataFrame(txns)
                    total += self._store.save_insider_txns(ticker, df)
                logger.info(
                    "insider [%d/%d] %s: %d txns",
                    i + 1,
                    len(tickers),
                    ticker,
                    len(txns),
                )
            except Exception:
                logger.warning("insider failed for %s", ticker, exc_info=True)
            await asyncio.sleep(self._edgar_delay)

        return {"insider": total}

    async def _ingest_earnings(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch earnings history from FMP."""
        fetcher = self._get_earnings_fetcher()
        total = 0

        for i, ticker in enumerate(tickers):
            try:
                history = await fetcher.fetch_earnings_history(ticker, limit=12)
                if history:
                    df = pd.DataFrame(history)
                    total += self._store.save_earnings(ticker, df)
                logger.info(
                    "earnings [%d/%d] %s: %d records",
                    i + 1,
                    len(tickers),
                    ticker,
                    len(history),
                )
            except Exception:
                logger.warning("earnings failed for %s", ticker, exc_info=True)
            await asyncio.sleep(self._fmp_delay)

        _write_last_check_sidecar(
            self._store._dir / "earnings",
            source="earnings",
            universe_size=len(tickers),
            tickers_with_signals=total,
        )
        return {"earnings": total}

    # ── Tier 2: High-Value Additions ─────────────────────────

    async def _ingest_news(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch news headlines + sentiment (Finnhub preferred, Polygon fallback).

        M14 NOTE: Finnhub free tier limits news to 90 days lookback.
        Older headlines are not available, which limits backtesting
        the news_sentiment features beyond the most recent quarter.
        """
        finnhub_key = os.environ.get("FINNHUB_API_KEY", "")
        if finnhub_key:
            return await self._ingest_news_finnhub(tickers)
        return await self._ingest_news_polygon(tickers)

    async def _ingest_news_finnhub(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch news from Finnhub (60 calls/min free tier)."""
        from sibyl.domains.equities.data.finnhub_news_fetcher import (
            EquityFinnhubNewsFetcher,
        )

        fetcher = EquityFinnhubNewsFetcher()
        total = 0
        finnhub_delay = 1.1  # stay under 60/min

        try:
            for i, ticker in enumerate(tickers):
                try:
                    articles = await fetcher.fetch_news(ticker, limit=50, days_back=90)
                    if articles:
                        df = pd.DataFrame(articles)
                        total += self._store.save_news(ticker, df)
                    logger.info(
                        "news [%d/%d] %s: %d articles (finnhub)",
                        i + 1,
                        len(tickers),
                        ticker,
                        len(articles),
                    )
                except Exception:
                    logger.warning("news failed for %s", ticker, exc_info=True)
                await asyncio.sleep(finnhub_delay)
        finally:
            await fetcher.close()

        return {"news": total}

    async def _ingest_news_polygon(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch news from Polygon (legacy fallback)."""
        fetcher = self._get_news_fetcher()
        total = 0

        for i, ticker in enumerate(tickers):
            try:
                articles = await fetcher.fetch_news(ticker, limit=50, days_back=90)
                if articles:
                    df = pd.DataFrame(articles)
                    total += self._store.save_news(ticker, df)
                logger.info(
                    "news [%d/%d] %s: %d articles (polygon)",
                    i + 1,
                    len(tickers),
                    ticker,
                    len(articles),
                )
            except Exception:
                logger.warning("news failed for %s", ticker, exc_info=True)
            await asyncio.sleep(self._polygon_delay)

        return {"news": total}

    async def _ingest_institutional(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch 13-F institutional holdings from FMP.

        Gated: ``/institutional-holder`` returns 402 on Starter/Premium tier.
        """
        if "institutional" in _FMP_GATED_ENDPOINTS:
            logger.info("institutional: skipped (FMP endpoint gated on current tier)")
            return {"institutional": 0}

        fetcher = self._get_institutional_fetcher()
        total = 0

        for i, ticker in enumerate(tickers):
            try:
                holdings = await fetcher.fetch_institutional_holdings(ticker, limit=8)
                if holdings:
                    df = pd.DataFrame(holdings)
                    total += self._store.save_institutional(ticker, df)
                logger.info(
                    "institutional [%d/%d] %s: %d records",
                    i + 1,
                    len(tickers),
                    ticker,
                    len(holdings),
                )
            except Exception:
                logger.warning("institutional failed for %s", ticker, exc_info=True)
            await asyncio.sleep(self._fmp_delay)

        return {"institutional": total}

    async def _ingest_short_interest(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch historical short interest from FMP.

        Gated: ``/shares-float`` returns 402 on Starter/Premium tier.
        """
        if "short_interest" in _FMP_GATED_ENDPOINTS:
            logger.info("short_interest: skipped (FMP endpoint gated on current tier)")
            return {"short_interest": 0}

        fetcher = self._get_short_interest_fetcher()
        total = 0

        for i, ticker in enumerate(tickers):
            try:
                history = await fetcher.fetch_short_interest(ticker, limit=24)
                if history:
                    df = pd.DataFrame(history)
                    total += self._store.save_short_interest(ticker, df)
                logger.info(
                    "short_interest [%d/%d] %s: %d records",
                    i + 1,
                    len(tickers),
                    ticker,
                    len(history),
                )
            except Exception:
                logger.warning("short_interest failed for %s", ticker, exc_info=True)
            await asyncio.sleep(self._fmp_delay)

        return {"short_interest": total}

    async def _ingest_estimates(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch analyst earnings estimates from FMP.

        Gated: ``/analyst-estimates`` returns 400 on Starter/Premium tier.
        """
        if "estimates" in _FMP_GATED_ENDPOINTS:
            logger.info("estimates: skipped (FMP endpoint gated on current tier)")
            return {"estimates": 0}

        fetcher = self._get_fundamental_fetcher()
        total = 0

        for i, ticker in enumerate(tickers):
            try:
                estimates = await fetcher.fetch_earnings_estimates(ticker)
                if estimates:
                    # H16 FIX: Sort estimates by date descending so that
                    # _compute_eps_revision compares consecutive periods correctly
                    # regardless of API response ordering.
                    estimates = sorted(
                        estimates,
                        key=lambda e: e.get("date", ""),
                        reverse=True,
                    )
                    # L11: Slice [:8] takes the 8 most recent after sort above
                    rows = [
                        {
                            "date": e.get("date", ""),
                            "estimated_eps_avg": e.get("estimatedEpsAvg"),
                            "estimated_revenue_avg": e.get("estimatedRevenueAvg"),
                            "number_of_analysts": e.get("numberAnalystEstimatedEps"),
                            "eps_revision_pct": self._compute_eps_revision(estimates, idx),
                        }
                        for idx, e in enumerate(estimates[:8])
                    ]
                    df = pd.DataFrame(rows)
                    total += self._store.save_estimates(ticker, df)
                logger.info(
                    "estimates [%d/%d] %s: %d records",
                    i + 1,
                    len(tickers),
                    ticker,
                    len(estimates[:8]) if estimates else 0,
                )
            except Exception:
                logger.warning("estimates failed for %s", ticker, exc_info=True)
            await asyncio.sleep(self._fmp_delay)

        _write_last_check_sidecar(
            self._store._dir / "estimates",
            source="estimates",
            universe_size=len(tickers),
            tickers_with_signals=total,
        )
        return {"estimates": total}

    async def _ingest_events(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch 8-K material event filings from EDGAR."""
        fetcher = self._get_filing_fetcher()
        total = 0

        for i, ticker in enumerate(tickers):
            try:
                filings_8k = await fetcher.fetch_recent_filings(
                    ticker,
                    form_type="8-K",
                    limit=10,
                )
                if filings_8k:
                    rows = [
                        {
                            "date": f.get("filing_date", ""),
                            "form_type": "8-K",
                            "accession_number": f.get("accession_number", ""),
                            "primary_document_url": f.get("primary_document_url", ""),
                        }
                        for f in filings_8k
                    ]
                    df = pd.DataFrame(rows)
                    total += self._store.save_filing_meta(ticker, df)
                logger.info(
                    "events [%d/%d] %s: %d 8-K filings",
                    i + 1,
                    len(tickers),
                    ticker,
                    len(filings_8k),
                )
            except Exception:
                logger.warning("events failed for %s", ticker, exc_info=True)
            await asyncio.sleep(self._edgar_delay)

        return {"events": total}

    # ── Tier 3: Supplementary Sources ────────────────────────

    async def _ingest_options_flow(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch options chain flow from Alpaca."""
        fetcher = self._get_options_flow_fetcher()
        total = 0

        for i, ticker in enumerate(tickers):
            try:
                flow = await fetcher.fetch_options_flow(ticker)
                if flow:
                    # C18: Uses ingestion date, not observation date. Acceptable for
                    # real-time ingestion; backfill should override with actual date.
                    row = {"date": _decision_session_day(), **flow}
                    df = pd.DataFrame([row])
                    total += self._store.save_options_flow(ticker, df)
                logger.info(
                    "options_flow [%d/%d] %s",
                    i + 1,
                    len(tickers),
                    ticker,
                )
            except Exception:
                logger.warning("options_flow failed for %s", ticker, exc_info=True)
            await asyncio.sleep(_ALPACA_DELAY)

        return {"options_flow": total}

    async def _ingest_transcripts(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch earnings call transcripts from FMP."""
        fetcher = self._get_transcript_fetcher()
        total = 0

        for i, ticker in enumerate(tickers):
            try:
                transcripts = await fetcher.fetch_recent_transcripts(ticker, limit=4)
                if transcripts:
                    df = pd.DataFrame(transcripts)
                    total += self._store.save_transcripts(ticker, df)
                logger.info(
                    "transcripts [%d/%d] %s: %d transcripts",
                    i + 1,
                    len(tickers),
                    ticker,
                    len(transcripts),
                )
            except Exception:
                logger.warning("transcripts failed for %s", ticker, exc_info=True)
            await asyncio.sleep(self._fmp_delay)

        return {"transcripts": total}

    async def _ingest_congressional(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch congressional trading disclosures."""
        fetcher = self._get_congressional_fetcher()
        total = 0

        for i, ticker in enumerate(tickers):
            try:
                trades = await fetcher.fetch_congressional_trades(ticker, days_back=180)
                if trades:
                    df = pd.DataFrame(trades)
                    total += self._store.save_congressional(ticker, df)
                logger.info(
                    "congressional [%d/%d] %s: %d trades",
                    i + 1,
                    len(tickers),
                    ticker,
                    len(trades),
                )
            except Exception:
                logger.warning("congressional failed for %s", ticker, exc_info=True)
            await asyncio.sleep(self._edgar_delay)

        return {"congressional": total}

    async def _ingest_price_targets(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch analyst price target consensus from FMP.

        M16 NOTE: FMP mixes time periods — avg_target is last-quarter while
        high/low estimates are last-year. This is an API design choice; the
        extractor should treat avg_target and high/low as separate signals.
        """
        fetcher = self._get_price_target_fetcher()
        total = 0

        for i, ticker in enumerate(tickers):
            try:
                summary = await fetcher.fetch_price_target_summary(ticker)
                if summary:
                    row = {
                        "date": _decision_session_day(),
                        "avg_target": summary.get("lastQuarterAvgPriceTarget"),
                        "high_target": summary.get("lastYearHighEstimate"),
                        "low_target": summary.get("lastYearLowEstimate"),
                        "analyst_count": summary.get("lastQuarterCount"),
                    }
                    df = pd.DataFrame([row])
                    total += self._store.save_price_targets(ticker, df)
                logger.info(
                    "price_targets [%d/%d] %s",
                    i + 1,
                    len(tickers),
                    ticker,
                )
            except Exception:
                logger.warning("price_targets failed for %s", ticker, exc_info=True)
            await asyncio.sleep(self._fmp_delay)

        return {"price_targets": total}

    async def _ingest_grades(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch analyst upgrade/downgrade history from FMP."""
        from sibyl.domains.equities.data.grades_fetcher import GradesFetcher

        fetcher = GradesFetcher()
        total = 0

        try:
            for i, ticker in enumerate(tickers):
                try:
                    grades = await fetcher.fetch_grades(ticker, limit=50)
                    if grades:
                        df = pd.DataFrame(grades)
                        total += self._store.save_grades(ticker, df)
                    logger.info(
                        "grades [%d/%d] %s: %d records",
                        i + 1,
                        len(tickers),
                        ticker,
                        len(grades),
                    )
                except Exception:
                    logger.warning("grades failed for %s", ticker, exc_info=True)
                await asyncio.sleep(self._fmp_delay)
        finally:
            await fetcher.close()

        return {"grades": total}

    async def _ingest_growth(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch quarterly financial growth metrics from FMP."""
        from sibyl.domains.equities.data.growth_fetcher import GrowthFetcher

        fetcher = GrowthFetcher()
        total = 0

        try:
            for i, ticker in enumerate(tickers):
                try:
                    growth = await fetcher.fetch_financial_growth(
                        ticker,
                        period="quarter",
                        limit=20,
                    )
                    if growth:
                        df = pd.DataFrame(growth)
                        total += self._store.save_growth(ticker, df)
                    logger.info(
                        "growth [%d/%d] %s: %d records",
                        i + 1,
                        len(tickers),
                        ticker,
                        len(growth),
                    )
                except Exception:
                    logger.warning("growth failed for %s", ticker, exc_info=True)
                await asyncio.sleep(self._fmp_delay)
        finally:
            await fetcher.close()

        return {"growth": total}

    async def _ingest_cash_flow(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch cash flow statements from FMP."""
        from sibyl.domains.equities.data.cashflow_fetcher import CashFlowFetcher

        fetcher = CashFlowFetcher()
        total = 0

        try:
            for i, ticker in enumerate(tickers):
                try:
                    stmts = await fetcher.fetch(ticker, limit=5)
                    if stmts:
                        df = pd.DataFrame(stmts)
                        total += self._store.save_cash_flow(ticker, df)
                    logger.info(
                        "cash_flow [%d/%d] %s: %d records",
                        i + 1,
                        len(tickers),
                        ticker,
                        len(stmts),
                    )
                except Exception:
                    logger.warning("cash_flow failed for %s", ticker, exc_info=True)
                await asyncio.sleep(self._fmp_delay)
        finally:
            await fetcher.close()

        return {"cash_flow": total}

    async def _ingest_fmp_value(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch DCF, EV, dividends, TTM ratios, owner earnings, ratings from FMP.

        Two writes per ticker:
          1. Current snapshot (DCF + EV + dividends + TTM + ratings) dated today.
          2. Historical annuals (up to 10y) — ROE / ROA / FCF yield / margins
             at fiscal-year-end dates. Critical for PIT-correct training:
             without these, a model trained on 2020-2025 data has no fmp_value
             signal for those years (the snapshot is dated TODAY, not the
             training-period dates). Surfaced 2026-05-21 when the post-#326
             retrain showed 100% NaN despite the wire-up being correct.

        The parquet's merge-by-date dedup makes this idempotent: historical
        rows get refreshed if FMP later corrects a fiscal-year value.
        """
        from sibyl.domains.equities.data.fmp_value_fetcher import FMPValueFetcher

        fetcher = FMPValueFetcher()
        total = 0

        try:
            for i, ticker in enumerate(tickers):
                try:
                    # 1. Current snapshot (DCF, EV, dividends, ratings — fields
                    # that don't have per-period history on FMP Starter).
                    data = await fetcher.fetch(ticker)
                    if data:
                        signals = FMPValueFetcher.compute_signals(data)
                        snapshot_df = pd.DataFrame(
                            [
                                {
                                    "date": _decision_session_day(),
                                    **signals,
                                }
                            ]
                        )
                        total += self._store.save_fmp_value(ticker, snapshot_df)

                    # 2. Historical annuals (ROE/ROA/FCF-yield/margins at
                    # past fiscal-year-end dates — PIT-correct for training).
                    history = await fetcher.fetch_historical_annual(ticker, limit=10)
                    if history:
                        hist_df = pd.DataFrame(history)
                        total += self._store.save_fmp_value(ticker, hist_df)

                    if (i + 1) % 50 == 0:
                        logger.info("fmp_value [%d/%d]", i + 1, len(tickers))
                except Exception:
                    logger.debug("fmp_value failed for %s", ticker, exc_info=True)
        finally:
            await fetcher.close()

        return {"fmp_value": total}

    async def _ingest_financial_scores(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch financial scores (Altman Z, Piotroski F) from FMP.

        Gated: ``/score`` returns 404 on Starter/Premium tier.
        """
        if "financial_scores" in _FMP_GATED_ENDPOINTS:
            logger.info("financial_scores: skipped (FMP endpoint gated on current tier)")
            return {"financial_scores": 0}

        fetcher = self._get_fundamental_fetcher()
        total = 0

        for i, ticker in enumerate(tickers):
            try:
                scores = await fetcher.fetch_financial_score(ticker)
                if scores:
                    row = {
                        "date": _decision_session_day(),
                        "altman_z": scores.get("altmanZScore"),
                        "piotroski_f": scores.get("piotroskiScore"),
                        "interest_coverage": scores.get("interestCoverage"),
                    }
                    df = pd.DataFrame([row])
                    total += self._store.save_financial_scores(ticker, df)
                logger.info(
                    "financial_scores [%d/%d] %s",
                    i + 1,
                    len(tickers),
                    ticker,
                )
            except Exception:
                logger.warning("financial_scores failed for %s", ticker, exc_info=True)
            await asyncio.sleep(self._fmp_delay)

        return {"financial_scores": total}

    async def _ingest_macro(self) -> dict[str, int]:
        """Fetch FRED macro series used by the equities extractor.

        L9 NOTE: 730-day lookback is sufficient — the extractor only uses
        the latest value and short rolling windows (21-day z-scores, 4-week
        averages). Monthly series like UNRATE/CPIAUCSL need ~24 months max.
        """
        total = 0
        fred_key = os.environ.get("FRED_API_KEY", "")
        if not fred_key:
            logger.warning("FRED_API_KEY not set, skipping macro ingestion")
            return {"macro": 0}

        import httpx

        async with httpx.AsyncClient(timeout=30.0) as client:
            for series_id in _FRED_SERIES:
                try:
                    resp = await client.get(
                        "https://api.stlouisfed.org/fred/series/observations",
                        params={
                            "series_id": series_id,
                            "api_key": fred_key,
                            "file_type": "json",
                            "observation_start": (date.today() - timedelta(days=730)).isoformat(),
                        },
                    )
                    resp.raise_for_status()
                    data = resp.json()

                    observations = data.get("observations", [])
                    rows = []
                    for obs in observations:
                        val = obs.get("value", ".")
                        if val == ".":
                            continue
                        rows.append(
                            {
                                "date": obs["date"],
                                "value": float(val),
                            }
                        )

                    if rows:
                        df = pd.DataFrame(rows)
                        macro_dir = self._data_dir / "macro"
                        macro_dir.mkdir(parents=True, exist_ok=True)
                        path = macro_dir / f"{series_id}.parquet"
                        df["date"] = pd.to_datetime(df["date"], utc=True)
                        # Merge with existing data to preserve history beyond lookback
                        if path.exists():
                            existing = pd.read_parquet(path)
                            df = pd.concat([existing, df], ignore_index=True)
                        df = df.drop_duplicates(subset=["date"], keep="last")
                        df = df.sort_values("date").reset_index(drop=True)
                        df.to_parquet(path, index=False)
                        total += len(df)
                        logger.info("macro %s: %d observations", series_id, len(df))

                except Exception:
                    logger.warning("macro %s fetch failed", series_id, exc_info=True)
                await asyncio.sleep(_FRED_DELAY)

        return {"macro": total}

    # ── Tier 4: Unusual Whales ───────────────────────────────

    def _get_uw_client(self):
        """Lazy-initialize the shared Unusual Whales client."""
        if not hasattr(self, "_uw_client") or self._uw_client is None:
            from sibyl.domains.equities.data.uw_client import UnusualWhalesClient

            self._uw_client = UnusualWhalesClient()
        return self._uw_client

    async def _ingest_dark_pool(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch dark pool prints from Unusual Whales."""
        try:
            client = self._get_uw_client()
            if not client.has_key:
                logger.info("UNUSUAL_WHALES_API_KEY not set, skipping dark_pool")
                return {"dark_pool": 0}
        except Exception:
            logger.info("UW client init failed, skipping dark_pool")
            return {"dark_pool": 0}

        from sibyl.domains.equities.data.dark_pool_fetcher import DarkPoolFetcher

        fetcher = DarkPoolFetcher(client=client)

        async def _per_ticker(ticker: str) -> int:
            if self._is_fresh(ticker, "dark_pool"):
                return 0
            prints = await fetcher.fetch(ticker)
            if not prints:
                return 0
            df = pd.DataFrame(prints)
            saved = self._store.save_dark_pool(ticker, df)
            if self._alert_manager is not None:
                signals = DarkPoolFetcher.compute_dark_pool_signals(prints)
                self._check_dp_alerts(ticker, signals)
            return saved

        total = await self._parallel_uw_loop("dark_pool", tickers, _per_ticker)
        return {"dark_pool": total}

    async def _ingest_uw_flow(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch options flow from Unusual Whales."""
        try:
            client = self._get_uw_client()
            if not client.has_key:
                logger.info("UNUSUAL_WHALES_API_KEY not set, skipping uw_flow")
                return {"uw_flow": 0}
        except Exception:
            logger.info("UW client init failed, skipping uw_flow")
            return {"uw_flow": 0}

        from sibyl.domains.equities.data.uw_flow_fetcher import UWFlowFetcher

        fetcher = UWFlowFetcher(client=client)

        async def _per_ticker(ticker: str) -> int:
            if self._is_fresh(ticker, "uw_flow"):
                return 0
            flow = await fetcher.fetch_ticker_flow(ticker)
            if not flow:
                return 0
            df = pd.DataFrame(flow)
            saved = self._store.save_uw_flow(ticker, df)
            if self._alert_manager is not None:
                flow_signals = UWFlowFetcher.compute_flow_signals(flow)
                self._check_flow_alerts(ticker, flow_signals)
            return saved

        total = await self._parallel_uw_loop("uw_flow", tickers, _per_ticker)
        return {"uw_flow": total}

    async def _ingest_uw_congressional(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch congressional trades from Unusual Whales (House + Senate)."""
        try:
            client = self._get_uw_client()
            if not client.has_key:
                logger.info("UNUSUAL_WHALES_API_KEY not set, skipping uw_congressional")
                return {"uw_congressional": 0}
        except Exception:
            logger.info("UW client init failed, skipping uw_congressional")
            return {"uw_congressional": 0}

        from sibyl.domains.equities.data.uw_congressional_fetcher import (
            UWCongressionalFetcher,
        )

        fetcher = UWCongressionalFetcher(client=client)
        total = 0

        # Fetch all recent trades once, then distribute to per-ticker files.
        try:
            all_trades = await fetcher.fetch_trades()
        except Exception:
            logger.warning("uw_congressional fetch failed", exc_info=True)
            return {"uw_congressional": 0}

        # Group by ticker
        by_ticker: dict[str, list[dict]] = {}
        for t in all_trades:
            tk = t.get("ticker", "")
            if tk:
                by_ticker.setdefault(tk, []).append(t)

        # Save only tickers in our universe
        ticker_set = set(tickers)
        for ticker, trades in by_ticker.items():
            if ticker not in ticker_set:
                continue
            try:
                df = pd.DataFrame(trades)
                total += self._store.save_uw_congressional(ticker, df)
            except Exception:
                logger.warning("uw_congressional %s save failed", ticker, exc_info=True)

        logger.info(
            "uw_congressional: %d trades across %d tickers",
            len(all_trades),
            len(by_ticker),
        )
        return {"uw_congressional": total}

    async def _ingest_uw_market_tide(self) -> dict[str, int]:
        """Fetch market-wide flow gauge from Unusual Whales."""
        try:
            client = self._get_uw_client()
            if not client.has_key:
                logger.info("UNUSUAL_WHALES_API_KEY not set, skipping uw_market_tide")
                return {"uw_market_tide": 0}
        except Exception:
            logger.info("UW client init failed, skipping uw_market_tide")
            return {"uw_market_tide": 0}

        from sibyl.domains.equities.data.uw_flow_fetcher import UWFlowFetcher

        fetcher = UWFlowFetcher(client=client)
        try:
            tide = await fetcher.fetch_market_tide()
            if tide:
                df = pd.DataFrame([tide])
                total = self._store.save_uw_market_tide(df)
                logger.info("uw_market_tide: saved %d rows", total)
                return {"uw_market_tide": total}
        except Exception:
            logger.warning("uw_market_tide fetch failed", exc_info=True)
        return {"uw_market_tide": 0}

    # ── Sprint 1 UW fetchers ──────────────────────────────

    async def _ingest_uw_insider(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch insider transactions from Unusual Whales."""
        try:
            client = self._get_uw_client()
            if not client.has_key:
                return {"uw_insider": 0}
        except Exception:
            return {"uw_insider": 0}

        from sibyl.domains.equities.data.uw_insider_fetcher import UWInsiderFetcher

        fetcher = UWInsiderFetcher(client=client)

        async def _per_ticker(ticker: str) -> int:
            txns = await fetcher.fetch(ticker, limit=100)
            if not txns:
                return 0
            # One row per transaction date (as-of rolling window) PLUS the
            # now-anchored row. The now-anchored row is NOT redundant here:
            # when the newest transaction predates the lookback it is the
            # only row that reads "no insider activity in the last 90 days",
            # which a stale historical row would otherwise mask.
            series = UWInsiderFetcher.compute_signal_series(txns)
            _log_undated("uw_insider", ticker, series)
            today = _decision_session_day()
            # The now-anchored row goes LAST so merge-dedup (keep="last")
            # prefers it if it collides with a same-dated historical row.
            rows = [*series.rows, {"date": today, **UWInsiderFetcher.compute_signals(txns)}]
            return self._store.save_uw_insider(ticker, pd.DataFrame(rows))

        total = await self._parallel_uw_loop("uw_insider", tickers, _per_ticker)
        _write_last_check_sidecar(
            self._store._dir / "uw_insider",
            source="uw_insider",
            universe_size=len(tickers),
            tickers_with_signals=total,
        )
        return {"uw_insider": total}

    async def _ingest_uw_greeks(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch greek exposure (GEX) from Unusual Whales."""
        try:
            client = self._get_uw_client()
            if not client.has_key:
                return {"uw_greeks": 0}
        except Exception:
            return {"uw_greeks": 0}

        from sibyl.domains.equities.data.uw_greeks_fetcher import UWGreeksFetcher

        fetcher = UWGreeksFetcher(client=client)

        async def _per_ticker(ticker: str) -> int:
            records = await fetcher.fetch(ticker)
            if not records:
                return 0
            # One row per dated record. No now-anchored row: the newest
            # record already carries the values the old today-stamped row
            # held, on the date they actually belong to.
            series = UWGreeksFetcher.compute_signal_series(records)
            _log_undated("uw_greeks", ticker, series)
            if not series.rows:
                return 0
            return self._store.save_uw_greeks(ticker, pd.DataFrame(series.rows))

        total = await self._parallel_uw_loop("uw_greeks", tickers, _per_ticker)
        return {"uw_greeks": total}

    async def _ingest_uw_volatility(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch IV/RV data from Unusual Whales."""
        try:
            client = self._get_uw_client()
            if not client.has_key:
                return {"uw_volatility": 0}
        except Exception:
            return {"uw_volatility": 0}

        from sibyl.domains.equities.data.uw_volatility_fetcher import UWVolatilityFetcher

        fetcher = UWVolatilityFetcher(client=client)

        async def _per_ticker(ticker: str) -> int:
            data = await fetcher.fetch(ticker)
            if not data:
                return 0
            signals = UWVolatilityFetcher.compute_signals(data)
            today = _decision_session_day()
            df = pd.DataFrame([{"date": today, **signals}])
            return self._store.save_uw_volatility(ticker, df)

        total = await self._parallel_uw_loop("uw_volatility", tickers, _per_ticker)
        return {"uw_volatility": total}

    async def _ingest_uw_shorts(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch short interest/volume from Unusual Whales."""
        try:
            client = self._get_uw_client()
            if not client.has_key:
                return {"uw_shorts": 0}
        except Exception:
            return {"uw_shorts": 0}

        from sibyl.domains.equities.data.uw_shorts_fetcher import UWShortsFetcher

        fetcher = UWShortsFetcher(client=client)

        async def _per_ticker(ticker: str) -> int:
            data = await fetcher.fetch(ticker)
            if not data:
                return 0
            # Mixed lane: the dated `volume`/`ftds` streams backfill, while
            # `interest`/`borrow` are current-only snapshots that would
            # fabricate history if carried backwards. The now-anchored row
            # is where those snapshot features legitimately live, and goes
            # LAST so merge-dedup (keep="last") prefers it on a collision.
            series = UWShortsFetcher.compute_signal_series(data)
            _log_undated("uw_shorts", ticker, series)
            today = _decision_session_day()
            rows = [*series.rows, {"date": today, **UWShortsFetcher.compute_signals(data)}]
            return self._store.save_uw_shorts(ticker, pd.DataFrame(rows))

        total = await self._parallel_uw_loop("uw_shorts", tickers, _per_ticker)
        return {"uw_shorts": total}

    # ── Remaining UW P1 + P2 + FMP Extended ────────────────

    async def _parallel_uw_loop(
        self,
        name: str,
        tickers: list[str],
        per_ticker: Any,
        max_concurrent: int = 8,
    ) -> int:
        """Thin wrapper around `data._concurrency.parallel_per_ticker`.

        Kept on the EquityIngestion class as a stable instance method
        because the existing 6 UW stage callers reference `self._parallel_uw_loop`.
        The actual concurrency primitive lives in the shared util so other
        modules (e.g. crypto fetchers) can use the same pattern.
        """
        from sibyl.domains.equities.data._concurrency import parallel_per_ticker

        return await parallel_per_ticker(name, tickers, per_ticker, max_concurrent=max_concurrent)

    async def _ingest_generic_uw_ticker(
        self,
        name: str,
        fetcher_cls,
        signal_method,
        tickers: list[str],
    ) -> dict[str, int]:
        """Generic pattern for UW per-ticker fetchers.

        Concurrent within a stage: 8-way Semaphore (UW Premium permits ~120
        req/min sustained; 8 concurrent at ~600ms RTT ≈ 13 req/s, under cap).
        Pre-2026-04-19 this was a strict serial loop — single bottleneck of
        the equities ingestion pipeline (18 stages × 460 tickers serial =
        ~75 min for the UW lane alone). With 8-way concurrency the lane
        target drops to ~10-12 min.
        """
        try:
            client = self._get_uw_client()
            if not client.has_key:
                return {name: 0}
        except Exception:
            return {name: 0}

        fetcher = fetcher_cls(client=client)
        sem = asyncio.Semaphore(8)
        total = 0
        completed = 0
        skipped = 0
        # Slow-moving lanes (13F, seasonality) skip tickers whose parquet is
        # still within the per-lane TTL instead of refetching every daily run.
        ttl_s = _UW_LANE_TTL_S.get(name)
        # Lock both `total` and `completed` mutations + the periodic log so
        # the progress counter is consistent under concurrent updates.
        progress_lock = asyncio.Lock()

        async def _fetch_one(idx: int, ticker: str) -> None:
            nonlocal total, completed, skipped
            async with sem:
                if ttl_s is not None and self._lane_parquet_fresh(name, ticker, ttl_s):
                    # Fresh on disk — count as covered, don't spend an API call.
                    async with progress_lock:
                        total += 1
                        skipped += 1
                        completed += 1
                    return
                try:
                    raw = await fetcher.fetch(ticker)
                    if raw:
                        signals = signal_method(raw)
                        df = pd.DataFrame([{"date": _decision_session_day(), **signals}])
                        path = self._store._dir / name / f"{ticker.upper()}.parquet"
                        path.parent.mkdir(parents=True, exist_ok=True)
                        df.to_parquet(path, index=False)
                        async with progress_lock:
                            total += 1
                except Exception:
                    logger.debug("%s failed for %s", name, ticker, exc_info=True)
                async with progress_lock:
                    completed += 1
                    if completed % 50 == 0:
                        logger.info("%s [%d/%d]", name, completed, len(tickers))

        await asyncio.gather(*[_fetch_one(i, t) for i, t in enumerate(tickers)])
        if skipped:
            logger.info(
                "%s: %d/%d tickers served from fresh cache (TTL %.0fh) — %d UW calls saved",
                name,
                skipped,
                len(tickers),
                (ttl_s or 0) / 3600.0,
                skipped,
            )
        # Sidecar — see uw_analysts comment + _write_last_check_sidecar docstring.
        # All UW lanes that flow through this helper get sidecar freshness for
        # free; sparse coverage is the norm not the exception (insider txns,
        # institutional ownership, options vol all have ticker-by-ticker gaps).
        _write_last_check_sidecar(
            self._store._dir / name,
            source=name,
            universe_size=len(tickers),
            tickers_with_signals=total,
        )
        return {name: total}

    async def _ingest_uw_net_premium(self, tickers: list[str]) -> dict[str, int]:
        from sibyl.domains.equities.data.uw_options_fetcher import UWNetPremiumFetcher

        return await self._ingest_generic_uw_ticker(
            "uw_net_premium", UWNetPremiumFetcher, UWNetPremiumFetcher.compute_signals, tickers
        )

    async def _ingest_uw_max_pain(self, tickers: list[str]) -> dict[str, int]:
        from sibyl.domains.equities.data.uw_options_fetcher import UWMaxPainFetcher

        return await self._ingest_generic_uw_ticker(
            "uw_max_pain", UWMaxPainFetcher, UWMaxPainFetcher.compute_signals, tickers
        )

    async def _ingest_uw_oi_change(self, tickers: list[str]) -> dict[str, int]:
        from sibyl.domains.equities.data.uw_options_fetcher import UWOIChangeFetcher

        return await self._ingest_generic_uw_ticker(
            "uw_oi_change", UWOIChangeFetcher, UWOIChangeFetcher.compute_signals, tickers
        )

    async def _ingest_uw_options_volume(self, tickers: list[str]) -> dict[str, int]:
        from sibyl.domains.equities.data.uw_options_fetcher import UWOptionsVolumeFetcher

        return await self._ingest_generic_uw_ticker(
            "uw_options_volume",
            UWOptionsVolumeFetcher,
            UWOptionsVolumeFetcher.compute_signals,
            tickers,
        )

    async def _ingest_uw_gamma_walls(self, tickers: list[str]) -> dict[str, int]:
        from sibyl.domains.equities.data.uw_options_fetcher import UWGammaWallFetcher

        return await self._ingest_generic_uw_ticker(
            "uw_gamma_walls", UWGammaWallFetcher, UWGammaWallFetcher.compute_signals, tickers
        )

    async def _ingest_uw_inst_ownership(self, tickers: list[str]) -> dict[str, int]:
        from sibyl.domains.equities.data.uw_options_fetcher import UWInstitutionalOwnershipFetcher

        return await self._ingest_generic_uw_ticker(
            "uw_inst_ownership",
            UWInstitutionalOwnershipFetcher,
            UWInstitutionalOwnershipFetcher.compute_signals,
            tickers,
        )

    async def _ingest_uw_analysts(self, tickers: list[str]) -> dict[str, int]:
        """Analyst ratings — market-wide, filter per ticker in signal computation.

        Event-driven sparse data: UW's ``/screener/analysts?limit=500`` is
        hard-capped at 500 rows = ~1-2 days of analyst actions covering
        ~83% of the S&P 500. Tickers with no recent activity (e.g. AAPL
        going 5 days without an upgrade/downgrade) drop off the rolling
        window and get NaN signals → no parquet write → file mtime drifts
        past the dashboard's freshness threshold.

        That mtime drift is misleading because the parquet's content is
        still valid (just no newer events to update it with). The fix:
        write a ``.last_check`` sidecar at the end of each run regardless
        of per-ticker write count, then the dashboard reader takes
        ``max(canary_mtime, sidecar_mtime)``.
        """
        try:
            client = self._get_uw_client()
            if not client.has_key:
                return {"uw_analysts": 0}
        except Exception:
            return {"uw_analysts": 0}

        from sibyl.domains.equities.data.uw_options_fetcher import UWAnalystFetcher

        fetcher = UWAnalystFetcher(client=client)
        # Fetch all ratings once (screener endpoint is market-wide)
        all_ratings = await fetcher.fetch()
        total = 0
        dir_path = self._store._dir / "uw_analysts"
        dir_path.mkdir(parents=True, exist_ok=True)
        for ticker in tickers:
            signals = UWAnalystFetcher.compute_signals(all_ratings, ticker=ticker)
            if any(not math.isnan(v) for v in signals.values()):
                df = pd.DataFrame([{"date": _decision_session_day(), **signals}])
                path = dir_path / f"{ticker.upper()}.parquet"
                df.to_parquet(path, index=False)
                total += 1
        _write_last_check_sidecar(
            dir_path,
            source="uw_analysts",
            universe_size=len(tickers),
            tickers_with_signals=total,
            global_records_seen=len(all_ratings),
        )
        return {"uw_analysts": total}

    async def _ingest_uw_seasonality(self, tickers: list[str]) -> dict[str, int]:
        from sibyl.domains.equities.data.uw_options_fetcher import UWSeasonalityFetcher

        return await self._ingest_generic_uw_ticker(
            "uw_seasonality", UWSeasonalityFetcher, UWSeasonalityFetcher.compute_signals, tickers
        )

    async def _ingest_uw_market_wide(self) -> dict[str, int]:
        """Fetch all market-wide UW signals (non-ticker-specific)."""
        try:
            client = self._get_uw_client()
            if not client.has_key:
                return {"uw_market_wide": 0}
        except Exception:
            return {"uw_market_wide": 0}

        from sibyl.domains.equities.data.uw_market_fetcher import UWMarketWideFetcher

        fetcher = UWMarketWideFetcher(client=client)
        raw = await fetcher.fetch_all()
        signals = UWMarketWideFetcher.compute_market_signals(raw)
        df = pd.DataFrame([{"date": _decision_session_day(), **signals}])
        path = self._store._dir / "uw_market_wide" / "market.parquet"
        path.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(path, index=False)
        return {"uw_market_wide": 1}

    async def _ingest_uw_earnings(self, tickers: list[str]) -> dict[str, int]:
        """Fetch historical earnings reactions from UW."""
        try:
            client = self._get_uw_client()
            if not client.has_key:
                return {"uw_earnings": 0}
        except Exception:
            return {"uw_earnings": 0}

        from sibyl.domains.equities.data.uw_market_fetcher import UWMarketWideFetcher

        fetcher = UWMarketWideFetcher(client=client)
        total = 0
        for i, ticker in enumerate(tickers):
            try:
                raw = await fetcher.fetch_earnings(ticker)
                if raw:
                    signals = UWMarketWideFetcher.compute_earnings_signals(raw)
                    df = pd.DataFrame([{"date": _decision_session_day(), **signals}])
                    path = self._store._dir / "uw_earnings" / f"{ticker.upper()}.parquet"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    df.to_parquet(path, index=False)
                    total += 1
                if (i + 1) % 50 == 0:
                    logger.info("uw_earnings [%d/%d]", i + 1, len(tickers))
            except Exception:
                logger.debug("uw_earnings failed for %s", ticker, exc_info=True)
        return {"uw_earnings": total}

    async def _ingest_fmp_extended(self, tickers: list[str]) -> dict[str, int]:
        """Fetch extended FMP data (hist mcap, as-reported, sector PE, insider)."""
        from sibyl.domains.equities.data.fmp_extended_fetcher import FMPExtendedFetcher

        fetcher = FMPExtendedFetcher()
        total = 0
        try:
            for i, ticker in enumerate(tickers):
                try:
                    data = await fetcher.fetch(ticker)
                    if data:
                        signals = FMPExtendedFetcher.compute_signals(data)
                        df = pd.DataFrame([{"date": _decision_session_day(), **signals}])
                        path = self._store._dir / "fmp_extended" / f"{ticker.upper()}.parquet"
                        path.parent.mkdir(parents=True, exist_ok=True)
                        df.to_parquet(path, index=False)
                        total += 1
                    if (i + 1) % 50 == 0:
                        logger.info("fmp_extended [%d/%d]", i + 1, len(tickers))
                except Exception:
                    logger.debug("fmp_extended failed for %s", ticker, exc_info=True)
        finally:
            await fetcher.close()
        return {"fmp_extended": total}

    # ── UW Alert Checks ────────────────────────────────────

    def _check_dp_alerts(self, ticker: str, signals: dict[str, float]) -> None:
        """Fire alerts for significant dark pool activity."""
        import math

        if self._alert_manager is None:
            return

        from sibyl.monitoring.alert_manager import AlertLevel

        dp_vol_z = signals.get("dp_volume_zscore", float("nan"))
        dp_buy_ratio = signals.get("dp_buy_volume_ratio", float("nan"))
        dp_block = signals.get("dp_block_ratio", float("nan"))

        # Dark pool surge: extreme volume + directional buying
        if (
            not math.isnan(dp_vol_z)
            and not math.isnan(dp_buy_ratio)
            and dp_vol_z > 3.0
            and dp_buy_ratio > 0.65
        ):
            self._alert_manager.alert(
                AlertLevel.WARNING,
                f"Dark Pool Surge: {ticker}",
                f"DP volume z={dp_vol_z:.1f}, buy ratio={dp_buy_ratio:.2f}",
                metadata={
                    "ticker": ticker,
                    **{k: v for k, v in signals.items() if not math.isnan(v)},
                },
            )

        # Block trade concentration
        if not math.isnan(dp_block) and dp_block > 0.3:
            self._alert_manager.alert(
                AlertLevel.INFO,
                f"Dark Pool Block Activity: {ticker}",
                f"Block ratio={dp_block:.2f} (30%+ of DP prints are blocks)",
                metadata={"ticker": ticker, "dp_block_ratio": dp_block},
            )

    def _check_flow_alerts(self, ticker: str, signals: dict[str, float]) -> None:
        """Fire alerts for unusual options flow."""
        import math

        if self._alert_manager is None:
            return

        from sibyl.monitoring.alert_manager import AlertLevel

        prem_z = signals.get("uw_flow_premium_zscore", float("nan"))
        sweep_pct = signals.get("uw_flow_sweep_pct", float("nan"))

        if (
            not math.isnan(prem_z)
            and not math.isnan(sweep_pct)
            and prem_z > 2.5
            and sweep_pct > 0.4
        ):
            self._alert_manager.alert(
                AlertLevel.WARNING,
                f"Unusual Options Sweep: {ticker}",
                f"Premium z={prem_z:.1f}, sweep%={sweep_pct:.1%}",
                metadata={
                    "ticker": ticker,
                    **{k: v for k, v in signals.items() if not math.isnan(v)},
                },
            )

    # ── Helpers ───────────────────────────────────────────────

    @staticmethod
    def _merge_fundamentals(
        ratios: list[dict],
        key_metrics: list[dict],
        profile: dict,
        growth: list[dict] | None = None,
        income_statement: list[dict] | None = None,
    ) -> list[dict]:
        """Merge FMP ratios + key metrics + profile + growth into _FUNDAMENTAL_COLS schema.

        ``income_statement`` (optional) supplies the real SEC ``acceptedDate``
        per fiscal period, joined by the shared period-end ``date``, so each
        merged row gets a point-in-time ``available_date`` instead of leaking on
        the period-end. The ratio/key-metric endpoints carry no filing date, so
        propagating acceptedDate from the raw statement is the only honest source
        for their availability.
        """
        # Build rows keyed by date from ratios.
        by_date: dict[str, dict] = {}

        for r in ratios:
            d = r.get("date", "")
            if not d:
                continue
            row = by_date.setdefault(d, {"date": d})
            row["pe"] = r.get("priceToEarningsRatio")
            row["pb"] = r.get("priceToBookRatio")
            row["ps"] = r.get("priceToSalesRatio")
            row["roe"] = r.get("returnOnEquity")
            row["roa"] = r.get("returnOnAssets")
            row["debt_to_equity"] = r.get("debtToEquityRatio")
            row["current_ratio"] = r.get("currentRatio")
            row["gross_margin"] = r.get("grossProfitMargin")
            row["operating_margin"] = r.get("operatingProfitMargin")
            row["net_margin"] = r.get("netProfitMargin")
            row["dividend_yield"] = r.get("dividendYield")
            row["payout_ratio"] = r.get("dividendPayoutRatio")
            # Phase 2 additions from ratios:
            # C14: forwardPriceToEarningsGrowthRatio is PEG, not forward PE
            row["peg_ratio"] = r.get("forwardPriceToEarningsGrowthRatio")
            row["forward_pe"] = r.get("forwardPE")  # correct field for forward PE
            row["revenue_per_share"] = r.get("revenuePerShare")
            row["book_value_per_share"] = r.get("bookValuePerShare")

        for km in key_metrics:
            d = km.get("date", "")
            if not d:
                continue
            row = by_date.setdefault(d, {"date": d})
            row["ev_ebitda"] = km.get("evToEBITDA")
            # ROE/ROA moved to key_metrics in Stable API.
            if row.get("roe") is None:
                row["roe"] = km.get("returnOnEquity")
            if row.get("roa") is None:
                row["roa"] = km.get("returnOnAssets")
            # Phase 2 additions from key_metrics:
            row["roic"] = km.get("returnOnInvestedCapital")
            row["fcf_yield"] = km.get("freeCashFlowYield")
            row["tangible_book_per_share"] = km.get("tangibleBookValuePerShare")
            row["working_capital_per_share"] = km.get("workingCapital")
            row["ev_to_revenue"] = km.get("evToRevenue")

        # Merge financial growth data by date.
        if growth:
            for g in growth:
                d = g.get("date", "")
                if not d:
                    continue
                row = by_date.setdefault(d, {"date": d})
                row["revenue_growth_yoy"] = g.get("revenueGrowth")
                row["earnings_growth_yoy"] = g.get("epsgrowth")

        # Compute margin_expansion (operating margin QoQ change).
        sorted_dates = sorted(by_date.keys())
        for i, d in enumerate(sorted_dates):
            if i > 0:
                prev = by_date[sorted_dates[i - 1]]
                curr_margin = by_date[d].get("operating_margin")
                prev_margin = prev.get("operating_margin")
                if curr_margin is not None and prev_margin is not None:
                    try:
                        by_date[d]["margin_expansion"] = float(curr_margin) - float(prev_margin)
                    except (ValueError, TypeError):
                        pass

        # Profile is a snapshot — fill missing values in most recent period.
        if profile and by_date:
            most_recent = max(by_date.keys())
            row = by_date[most_recent]
            for feat, profile_key in [("pe", "pe"), ("pb", "priceToBookRatio")]:
                if row.get(feat) is None:
                    val = profile.get(profile_key)
                    if val is not None:
                        row[feat] = val

        # Point-in-time availability — stamped UNCONDITIONALLY. A filing's
        # numbers are usable only after the SEC accepts it, not on the fiscal
        # period-end, and a column that exists only when a flag is set is a
        # column production does not have (verified 2026-08-01: zero of 7,587
        # sampled stored rows carried it, so flipping the read flag was a no-op).
        #
        # ``income_statement`` supplies the real acceptedDate, joined on a
        # NORMALISED period-end so a "2024-12-31" vs "2024-12-31 00:00:00"
        # format mismatch can't silently miss. Absent it — or where the vendor's
        # value is merely the period end again — the row falls back to the
        # conservative SEC-deadline lag and is marked ``assumed_lag``, so a
        # deadline is never mistaken downstream for a filing timestamp. An
        # unparseable date fails CLOSED to a far-future sentinel.
        #
        # Quarterly growth-only rows get the annual (+90d) fallback: that is
        # over-conservative (it delays availability) but never leaks; the FMP
        # income statement is fetched annual, so there is no quarterly
        # acceptedDate to join against.
        from sibyl.domains.equities.data.pit_availability import (
            AVAILABLE_DATE_COL,
            AVAILABLE_SOURCE_COL,
            SOURCE_VENDOR,
            available_date_with_source,
            to_iso_date,
        )

        accepted_by_period: dict[str, str] = {}
        for stmt in income_statement or []:
            key = to_iso_date(stmt.get("date"))
            accepted = (
                stmt.get("acceptedDate")
                or stmt.get("filingDate")
                or stmt.get("fillingDate")  # FMP's historical mis-spelling
            )
            if key is not None and accepted:
                accepted_by_period[key] = accepted

        vendor_dated = 0
        for d, row in by_date.items():
            norm = to_iso_date(d)
            accepted = accepted_by_period.get(norm) if norm is not None else None
            avail, source = available_date_with_source(d, accepted, period_type="annual")
            row[AVAILABLE_DATE_COL] = avail
            row[AVAILABLE_SOURCE_COL] = source
            if source == SOURCE_VENDOR:
                vendor_dated += 1
        logger.info(
            "pit availability: %d/%d fundamentals rows carry a real filing timestamp",
            vendor_dated,
            len(by_date),
        )

        return list(by_date.values())

    async def _ingest_peers(self, tickers: list[str]) -> dict[str, int]:
        """Fetch stock peers from FMP and save to parquet.

        Saves to {data_dir}/peers/{ticker}.parquet as a DataFrame with
        a single column 'peer' containing all peer symbols.
        """
        fetcher = self._get_peer_fetcher()
        peers_dir = self._data_dir / "peers"
        peers_dir.mkdir(parents=True, exist_ok=True)

        count = 0
        total = 0
        for ticker in tickers:
            try:
                peers = await fetcher.fetch_peers(ticker)
                if not peers:
                    continue

                df = pd.DataFrame({"peer": peers})
                total += self._store.save_peers(ticker, df)
                count += 1
                await asyncio.sleep(self._fmp_delay)
            except Exception as exc:
                logger.warning("Peer ingestion failed for %s: %s", ticker, exc)

        logger.info("Ingested peers for %d/%d tickers", count, len(tickers))
        return {"peers": count}

    # ─────────────────────────────────────────────────────────
    # Tier-1-3 fan-out ingest (added 2026-05-09 per ADR-004)
    # ─────────────────────────────────────────────────────────

    # Fixed ETF universe for uw_etf_holdings — same 16 we ingest OHLCV
    # for via scripts/ingest_alpaca_etfs.py. Sector-rotation analysis
    # only needs broad-market + GICS sector ETFs.
    _ETF_UNIVERSE: tuple[str, ...] = (
        "SPY",
        "QQQ",
        "GLD",
        "TLT",
        "AGG",
        "XLK",
        "XLF",
        "XLE",
        "XLV",
        "XLI",
        "XLY",
        "XLP",
        "XLU",
        "XLRE",
        "XLC",
        "XLB",
    )

    async def _ingest_uw_etf_holdings(
        self,
        _tickers: list[str] | None = None,
    ) -> dict[str, int]:
        """Fetch composition + per-holding option flow for sector ETFs.

        Iterates the fixed ETF universe, not the equity ticker list —
        the 'ticker' here is the ETF, and rows are its holdings.
        """
        try:
            client = self._get_uw_client()
            if not client.has_key:
                return {"uw_etf_holdings": 0}
        except Exception:
            return {"uw_etf_holdings": 0}

        from sibyl.domains.equities.data.uw_etf_holdings_fetcher import (
            UWETFHoldingsFetcher,
        )

        fetcher = UWETFHoldingsFetcher(client=client)

        async def _per_etf(etf: str) -> int:
            holdings = await fetcher.fetch(etf)
            if not holdings:
                return 0
            today = _decision_session_day()
            df = pd.DataFrame(
                [{"date": today, **{k: v for k, v in h.items() if k != "type"}} for h in holdings]
            )
            # Rename ticker -> holding_ticker to match _UW_ETF_HOLDINGS_COLS
            if "ticker" in df.columns:
                df = df.rename(columns={"ticker": "holding_ticker"})
            return self._store.save_uw_etf_holdings(etf, df)

        total = await self._parallel_uw_loop("uw_etf_holdings", list(self._ETF_UNIVERSE), _per_etf)
        _write_last_check_sidecar(
            self._store._dir / "uw_etf_holdings",
            source="uw_etf_holdings",
            universe_size=len(self._ETF_UNIVERSE),
            tickers_with_signals=total,
        )
        return {"uw_etf_holdings": total}

    async def _ingest_uw_insider_flow(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch per-ticker daily insider flow aggregates."""
        try:
            client = self._get_uw_client()
            if not client.has_key:
                return {"uw_insider_flow": 0}
        except Exception:
            return {"uw_insider_flow": 0}

        from sibyl.domains.equities.data.uw_insider_ticker_flow_fetcher import (
            UWInsiderTickerFlowFetcher,
        )

        fetcher = UWInsiderTickerFlowFetcher(client=client)

        async def _per_ticker(ticker: str) -> int:
            rows = await fetcher.fetch(ticker, limit=90)
            if not rows:
                return 0
            df = pd.DataFrame(rows)
            return self._store.save_uw_insider_flow(ticker, df)

        total = await self._parallel_uw_loop("uw_insider_flow", tickers, _per_ticker)
        _write_last_check_sidecar(
            self._store._dir / "uw_insider_flow",
            source="uw_insider_flow",
            universe_size=len(tickers),
            tickers_with_signals=total,
        )
        return {"uw_insider_flow": total}

    async def _ingest_fmp_forward_calendars(
        self,
        _tickers: list[str] | None = None,
    ) -> dict[str, int]:
        """Fetch FMP dividends + splits + IPO calendars (cross-ticker)."""
        from sibyl.domains.equities.data.fmp_forward_calendars import (
            FMPForwardCalendarsFetcher,
        )

        fetcher = FMPForwardCalendarsFetcher()
        total = 0
        try:
            divs = await fetcher.fetch_dividends_calendar(days_ahead=60)
            if divs:
                df = pd.DataFrame(divs)
                df["date"] = df["date"].fillna("")
                total += self._store.save_fmp_dividends_calendar(df)

            splits = await fetcher.fetch_splits_calendar(days_ahead=60)
            if splits:
                df = pd.DataFrame(splits)
                df["date"] = df["date"].fillna("")
                total += self._store.save_fmp_splits_calendar(df)

            ipos = await fetcher.fetch_ipo_calendar(days_ahead=60)
            if ipos:
                df = pd.DataFrame(ipos)
                df["date"] = df["date"].fillna("")
                total += self._store.save_fmp_ipos_calendar(df)
        finally:
            await fetcher.close()
        # Cross-ticker source — universe_size=0 here is a marker for
        # "no per-ticker fan-out, just the 3 calendar files".
        _write_last_check_sidecar(
            self._store._dir / "fmp_calendars",
            source="fmp_forward_calendars",
            universe_size=0,
            tickers_with_signals=total,
        )
        return {"fmp_forward_calendars": total}

    async def _ingest_sec_8k_events(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch SEC EDGAR 8-K event filings classified by item code."""
        from sibyl.domains.equities.data.sec_events_fetcher import SECEventsFetcher

        fetcher = SECEventsFetcher(fetcher=self._get_filing_fetcher())
        count = 0
        for ticker in tickers:
            try:
                events = await fetcher.fetch_8k_events(ticker, limit=25)
                if not events:
                    continue
                # Serialize list-of-strings columns to comma-delimited
                # so parquet handles them cleanly.
                rows = []
                for e in events:
                    rows.append(
                        {
                            "filing_date": e["filing_date"],
                            "accession_number": e["accession_number"],
                            "raw_items": e["raw_items"],
                            "item_codes": ",".join(e["item_codes"]),
                            "categories": ",".join(e["categories"]),
                            "is_high_impact": e["is_high_impact"],
                        }
                    )
                df = pd.DataFrame(rows)
                count += self._store.save_sec_8k_events(ticker, df)
            except Exception as exc:
                logger.warning("SEC 8-K ingest failed for %s: %s", ticker, exc)
        _write_last_check_sidecar(
            self._store._dir / "sec_8k",
            source="sec_8k_events",
            universe_size=len(tickers),
            tickers_with_signals=count,
        )
        return {"sec_8k_events": count}

    async def _ingest_sec_13d_filings(
        self,
        tickers: list[str],
    ) -> dict[str, int]:
        """Fetch SEC EDGAR Schedule 13D activist filings."""
        from sibyl.domains.equities.data.sec_events_fetcher import SECEventsFetcher

        fetcher = SECEventsFetcher(fetcher=self._get_filing_fetcher())
        count = 0
        for ticker in tickers:
            try:
                rows = await fetcher.fetch_13d_filings(ticker, limit=10)
                if not rows:
                    continue
                df = pd.DataFrame(rows)
                count += self._store.save_sec_13d_filings(ticker, df)
            except Exception as exc:
                logger.warning("SEC 13D ingest failed for %s: %s", ticker, exc)
        _write_last_check_sidecar(
            self._store._dir / "sec_13d",
            source="sec_13d_filings",
            universe_size=len(tickers),
            tickers_with_signals=count,
        )
        return {"sec_13d_filings": count}

    async def _ingest_finnhub_earnings_calendar(
        self,
        _tickers: list[str] | None = None,
    ) -> dict[str, int]:
        """Fetch the cross-ticker forward earnings calendar from Finnhub."""
        from sibyl.domains.equities.data.finnhub_earnings_calendar_fetcher import (
            FinnhubEarningsCalendarFetcher,
        )

        fetcher = FinnhubEarningsCalendarFetcher()
        n = 0
        try:
            rows = await fetcher.fetch_calendar(days_ahead=21)
            if rows:
                df = pd.DataFrame(rows)
                df["date"] = df["date"].fillna("")
                n = self._store.save_finnhub_earnings_calendar(df)
        finally:
            await fetcher.close()
        # Cross-ticker source — sidecar still written even when no rows
        # so the panel reflects "ingest ran, calendar was empty" as fresh.
        _write_last_check_sidecar(
            self._store._dir / "finnhub_earnings",
            source="finnhub_earnings_calendar",
            universe_size=0,
            tickers_with_signals=n,
        )
        return {"finnhub_earnings_calendar": n}

    @staticmethod
    def _compute_eps_revision(estimates: list[dict], idx: int) -> float | None:
        """Compute EPS revision percentage for estimate at index idx.

        Compares current estimate to the previous period's estimate for
        the same future quarter.

        H16 FIX: Caller must sort estimates by date descending before calling.
        This method assumes estimates[idx] is more recent than estimates[idx+1].
        """
        if idx + 1 >= len(estimates):
            return None
        current = estimates[idx].get("estimatedEpsAvg")
        previous = estimates[idx + 1].get("estimatedEpsAvg")
        if current is None or previous is None or previous == 0:
            return None
        try:
            return (float(current) - float(previous)) / abs(float(previous)) * 100
        except (ValueError, TypeError, ZeroDivisionError):
            return None
