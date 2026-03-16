#!/usr/bin/env python3
"""Bulk ingest equities data from FMP Premium API.

Orchestrates all FMP fetchers to populate data directories for 445 tickers.
Designed for weekly cron execution with incremental refresh.

FMP Premium tier: 750 calls/min, 50GB bandwidth.
Budget per run: ~3,100 calls (~4.5 min at full rate).

Phases (run sequentially to manage rate limiting):
  1. Estimates   — /analyst-estimates   (~445 calls)
  2. Grades      — /grade/{symbol}      (~445 calls)
  3. Growth      — /financial-growth    (~445 calls)
  4. Institutional — /institutional-holder (~445 calls)
  5. Short Interest — /shares-float     (~445 calls)
  6. Insider     — /insider-trading     (~445 calls)
  7. Fundamentals (skip if recent)
  8. Earnings    (skip if recent)

Usage:
    uv run python scripts/ingest_equities.py
    uv run python scripts/ingest_equities.py --phases estimates,grades
    uv run python scripts/ingest_equities.py --phases all --dry-run
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import time

import httpx
import pandas as pd

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger(__name__)

FMP_BASE = "https://financialmodelingprep.com/stable"
DATA_DIR = "data/equities"
# 750 calls/min → ~80ms per call minimum, use 100ms for safety
RATE_DELAY = 0.10


def _load_env() -> str:
    """Load FMP_API_KEY from env or .env file."""
    key = os.environ.get("FMP_API_KEY", "")
    if key:
        return key
    env_path = os.path.join(os.path.dirname(__file__), "..", ".env")
    if os.path.exists(env_path):
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if line.startswith("FMP_API_KEY="):
                    return line.split("=", 1)[1].strip("\"'")
    return ""


async def ingest_estimates(
    client: httpx.AsyncClient,
    tickers: list[str],
    api_key: str,
    dry_run: bool,
) -> dict[str, int]:
    """Fetch analyst estimates for all tickers."""
    from sibyl.domains.equities.data.estimates_fetcher import EstimatesFetcher
    from sibyl.domains.equities.data.store import EquityDataStore

    store = EquityDataStore(DATA_DIR)
    fetcher = EstimatesFetcher(api_key=api_key)
    stats = {"fetched": 0, "rows": 0, "errors": 0, "skipped": 0}

    try:
        for i, ticker in enumerate(tickers):
            if dry_run:
                stats["skipped"] += 1
                continue
            try:
                data = await fetcher.fetch_estimates(ticker, limit=8)
                if data:
                    df = pd.DataFrame(data)
                    store.save_estimates(ticker, df)
                    stats["rows"] += len(data)
                    stats["fetched"] += 1
                else:
                    stats["skipped"] += 1

                if (i + 1) % 100 == 0:
                    logger.info(
                        "[estimates %d/%d] fetched=%d, rows=%d, errors=%d",
                        i + 1,
                        len(tickers),
                        stats["fetched"],
                        stats["rows"],
                        stats["errors"],
                    )
            except Exception:
                stats["errors"] += 1
                logger.warning("[estimates] %s FAILED", ticker, exc_info=True)

            await asyncio.sleep(RATE_DELAY)
    finally:
        await fetcher.close()

    return stats


async def ingest_grades(
    client: httpx.AsyncClient,
    tickers: list[str],
    api_key: str,
    dry_run: bool,
) -> dict[str, int]:
    """Fetch analyst grades for all tickers."""
    from sibyl.domains.equities.data.grades_fetcher import GradesFetcher
    from sibyl.domains.equities.data.store import EquityDataStore

    store = EquityDataStore(DATA_DIR)
    fetcher = GradesFetcher(api_key=api_key)
    stats = {"fetched": 0, "rows": 0, "errors": 0, "skipped": 0}

    try:
        for i, ticker in enumerate(tickers):
            if dry_run:
                stats["skipped"] += 1
                continue
            try:
                data = await fetcher.fetch_grades(ticker, limit=50)
                if data:
                    df = pd.DataFrame(data)
                    store.save_grades(ticker, df)
                    stats["rows"] += len(data)
                    stats["fetched"] += 1
                else:
                    stats["skipped"] += 1

                if (i + 1) % 100 == 0:
                    logger.info(
                        "[grades %d/%d] fetched=%d, rows=%d, errors=%d",
                        i + 1,
                        len(tickers),
                        stats["fetched"],
                        stats["rows"],
                        stats["errors"],
                    )
            except Exception:
                stats["errors"] += 1
                logger.warning("[grades] %s FAILED", ticker, exc_info=True)

            await asyncio.sleep(RATE_DELAY)
    finally:
        await fetcher.close()

    return stats


async def ingest_growth(
    client: httpx.AsyncClient,
    tickers: list[str],
    api_key: str,
    dry_run: bool,
) -> dict[str, int]:
    """Fetch financial growth for all tickers."""
    from sibyl.domains.equities.data.growth_fetcher import GrowthFetcher
    from sibyl.domains.equities.data.store import EquityDataStore

    store = EquityDataStore(DATA_DIR)
    fetcher = GrowthFetcher(api_key=api_key)
    stats = {"fetched": 0, "rows": 0, "errors": 0, "skipped": 0}

    try:
        for i, ticker in enumerate(tickers):
            if dry_run:
                stats["skipped"] += 1
                continue
            try:
                data = await fetcher.fetch_financial_growth(ticker, period="quarter", limit=12)
                if data:
                    df = pd.DataFrame(data)
                    store.save_growth(ticker, df)
                    stats["rows"] += len(data)
                    stats["fetched"] += 1
                else:
                    stats["skipped"] += 1

                if (i + 1) % 100 == 0:
                    logger.info(
                        "[growth %d/%d] fetched=%d, rows=%d, errors=%d",
                        i + 1,
                        len(tickers),
                        stats["fetched"],
                        stats["rows"],
                        stats["errors"],
                    )
            except Exception:
                stats["errors"] += 1
                logger.warning("[growth] %s FAILED", ticker, exc_info=True)

            await asyncio.sleep(RATE_DELAY)
    finally:
        await fetcher.close()

    return stats


async def ingest_institutional(
    client: httpx.AsyncClient,
    tickers: list[str],
    api_key: str,
    dry_run: bool,
) -> dict[str, int]:
    """Fetch institutional holdings for all tickers."""
    from sibyl.domains.equities.data.institutional_fetcher import InstitutionalFetcher
    from sibyl.domains.equities.data.store import EquityDataStore

    store = EquityDataStore(DATA_DIR)
    fetcher = InstitutionalFetcher(api_key=api_key)
    stats = {"fetched": 0, "rows": 0, "errors": 0, "skipped": 0}

    try:
        for i, ticker in enumerate(tickers):
            if dry_run:
                stats["skipped"] += 1
                continue
            try:
                data = await fetcher.fetch_institutional_holdings(ticker)
                if data:
                    df = pd.DataFrame(data)
                    store.save_institutional(ticker, df)
                    stats["rows"] += len(data)
                    stats["fetched"] += 1
                else:
                    stats["skipped"] += 1

                if (i + 1) % 100 == 0:
                    logger.info(
                        "[institutional %d/%d] fetched=%d, rows=%d, errors=%d",
                        i + 1,
                        len(tickers),
                        stats["fetched"],
                        stats["rows"],
                        stats["errors"],
                    )
            except Exception:
                stats["errors"] += 1
                logger.warning("[institutional] %s FAILED", ticker, exc_info=True)

            await asyncio.sleep(RATE_DELAY)
    finally:
        await fetcher.close()

    return stats


async def ingest_short_interest(
    client: httpx.AsyncClient,
    tickers: list[str],
    api_key: str,
    dry_run: bool,
) -> dict[str, int]:
    """Fetch short interest data for all tickers."""
    from sibyl.domains.equities.data.short_interest_fetcher import ShortInterestFetcher
    from sibyl.domains.equities.data.store import EquityDataStore

    store = EquityDataStore(DATA_DIR)
    fetcher = ShortInterestFetcher(api_key=api_key)
    stats = {"fetched": 0, "rows": 0, "errors": 0, "skipped": 0}

    try:
        for i, ticker in enumerate(tickers):
            if dry_run:
                stats["skipped"] += 1
                continue
            try:
                data = await fetcher.fetch_short_interest(ticker)
                if data:
                    df = pd.DataFrame(data)
                    store.save_short_interest(ticker, df)
                    stats["rows"] += len(data)
                    stats["fetched"] += 1
                else:
                    stats["skipped"] += 1

                if (i + 1) % 100 == 0:
                    logger.info(
                        "[short_interest %d/%d] fetched=%d, rows=%d, errors=%d",
                        i + 1,
                        len(tickers),
                        stats["fetched"],
                        stats["rows"],
                        stats["errors"],
                    )
            except Exception:
                stats["errors"] += 1
                logger.warning("[short_interest] %s FAILED", ticker, exc_info=True)

            await asyncio.sleep(RATE_DELAY)
    finally:
        await fetcher.close()

    return stats


async def ingest_insider(
    client: httpx.AsyncClient,
    tickers: list[str],
    api_key: str,
    dry_run: bool,
) -> dict[str, int]:
    """Fetch insider trading from FMP for all tickers.

    Uses FMP /insider-trading instead of SEC EDGAR to get
    broader coverage (SEC parser only found 5/445 tickers).
    """
    from sibyl.domains.equities.data.store import EquityDataStore

    store = EquityDataStore(DATA_DIR)
    stats = {"fetched": 0, "rows": 0, "errors": 0, "skipped": 0}

    for i, ticker in enumerate(tickers):
        if dry_run:
            stats["skipped"] += 1
            continue
        try:
            resp = await client.get(
                "/insider-trading",
                params={"symbol": ticker.upper(), "limit": "100", "apikey": api_key},
            )
            resp.raise_for_status()
            data = resp.json()

            if not isinstance(data, list) or not data:
                stats["skipped"] += 1
                await asyncio.sleep(RATE_DELAY)
                continue

            rows = []
            for entry in data:
                rows.append(
                    {
                        "date": entry.get("filingDate", entry.get("transactionDate", "")),
                        "insider_name": entry.get("reportingName", ""),
                        "title": entry.get("typeOfOwner", ""),
                        "transaction_type": entry.get("transactionType", ""),
                        "shares": entry.get("securitiesTransacted", 0) or 0,
                        "price": entry.get("price", 0) or 0,
                        "value": (entry.get("securitiesTransacted", 0) or 0)
                        * (entry.get("price", 0) or 0),
                        "shares_owned_after": entry.get("securitiesOwned", 0) or 0,
                    }
                )

            if rows:
                df = pd.DataFrame(rows)
                store.save_insider_txns(ticker, df)
                stats["rows"] += len(rows)
                stats["fetched"] += 1

            if (i + 1) % 100 == 0:
                logger.info(
                    "[insider %d/%d] fetched=%d, rows=%d, errors=%d",
                    i + 1,
                    len(tickers),
                    stats["fetched"],
                    stats["rows"],
                    stats["errors"],
                )
        except Exception:
            stats["errors"] += 1
            logger.warning("[insider] %s FAILED", ticker, exc_info=True)

        await asyncio.sleep(RATE_DELAY)

    return stats


ALL_PHASES = [
    "estimates",
    "grades",
    "growth",
    "institutional",
    "short_interest",
    "insider",
]

PHASE_FUNCTIONS = {
    "estimates": ingest_estimates,
    "grades": ingest_grades,
    "growth": ingest_growth,
    "institutional": ingest_institutional,
    "short_interest": ingest_short_interest,
    "insider": ingest_insider,
}


async def main() -> None:
    parser = argparse.ArgumentParser(description="Bulk ingest equities data from FMP")
    parser.add_argument(
        "--phases",
        default="all",
        help="Comma-separated phases to run (or 'all'). Options: " + ", ".join(ALL_PHASES),
    )
    parser.add_argument("--dry-run", action="store_true", help="Print plan without fetching")
    parser.add_argument(
        "--tickers", default="", help="Comma-separated tickers (default: full universe)"
    )
    args = parser.parse_args()

    api_key = _load_env()
    if not api_key:
        logger.error("FMP_API_KEY required. Set env var or add to .env")
        return

    # Resolve phases
    if args.phases == "all":
        phases = ALL_PHASES
    else:
        phases = [p.strip() for p in args.phases.split(",")]
        invalid = [p for p in phases if p not in PHASE_FUNCTIONS]
        if invalid:
            logger.error("Unknown phases: %s. Valid: %s", invalid, ALL_PHASES)
            return

    # Resolve tickers
    if args.tickers:
        tickers = [t.strip().upper() for t in args.tickers.split(",")]
    else:
        from sibyl.domains.equities.data.universe import EquityUniverse

        universe = EquityUniverse()
        tickers = universe.get_tickers()

    logger.info(
        "Ingestion plan: %d tickers, phases=%s, dry_run=%s",
        len(tickers),
        phases,
        args.dry_run,
    )
    logger.info(
        "Estimated API calls: ~%d (%.1f min at 750 calls/min)",
        len(tickers) * len(phases),
        len(tickers) * len(phases) / 750,
    )

    t0 = time.monotonic()
    all_stats: dict[str, dict[str, int]] = {}

    async with httpx.AsyncClient(base_url=FMP_BASE, timeout=30.0) as client:
        for phase in phases:
            logger.info("=== Phase: %s ===", phase)
            phase_t0 = time.monotonic()

            fn = PHASE_FUNCTIONS[phase]
            stats = await fn(client, tickers, api_key, args.dry_run)
            all_stats[phase] = stats

            elapsed = time.monotonic() - phase_t0
            logger.info(
                "Phase %s done in %.1fs: fetched=%d, rows=%d, errors=%d, skipped=%d",
                phase,
                elapsed,
                stats["fetched"],
                stats["rows"],
                stats["errors"],
                stats["skipped"],
            )

    total_elapsed = time.monotonic() - t0
    total_fetched = sum(s["fetched"] for s in all_stats.values())
    total_rows = sum(s["rows"] for s in all_stats.values())
    total_errors = sum(s["errors"] for s in all_stats.values())

    logger.info("=" * 60)
    logger.info(
        "All phases complete in %.1fs: %d fetched, %d rows, %d errors",
        total_elapsed,
        total_fetched,
        total_rows,
        total_errors,
    )

    # Summary table
    for phase, stats in all_stats.items():
        logger.info(
            "  %-15s fetched=%-4d rows=%-6d errors=%-3d skipped=%-4d",
            phase,
            stats["fetched"],
            stats["rows"],
            stats["errors"],
            stats["skipped"],
        )


if __name__ == "__main__":
    asyncio.run(main())
