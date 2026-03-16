#!/usr/bin/env python3
"""Bulk ingest insider transactions from SEC EDGAR Form 4 filings.

Fetches Form 4 data for all S&P 500 tickers and saves to parquet store.
SEC EDGAR is free and has no API key requirement (just a User-Agent).

Rate limit: 10 requests/second (SEC fair use policy).
Uses semaphore-based concurrency to maximize throughput within rate limits.

Usage:
    uv run python scripts/ingest_insider_edgar.py
    uv run python scripts/ingest_insider_edgar.py --days 365 --max-form4s 10
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta

import httpx
import pandas as pd

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

USER_AGENT = "Sibyl/1.0 research@example.com"
EDGAR_SUBMISSIONS = "https://data.sec.gov/submissions"
COMPANY_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"


class RateLimiter:
    """Token-bucket rate limiter for SEC's 10 req/sec limit."""

    def __init__(self, rate: float = 8.0):
        self._rate = rate
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def acquire(self) -> None:
        async with self._lock:
            now = asyncio.get_event_loop().time()
            wait = max(0.0, (1.0 / self._rate) - (now - self._last))
            if wait > 0:
                await asyncio.sleep(wait)
            self._last = asyncio.get_event_loop().time()


async def rate_get(
    client: httpx.AsyncClient,
    url: str,
    limiter: RateLimiter,
) -> httpx.Response:
    """GET with rate limiting."""
    await limiter.acquire()
    return await client.get(url)


async def load_cik_map(client: httpx.AsyncClient, limiter: RateLimiter) -> dict[str, str]:
    """Build ticker -> CIK mapping from SEC company_tickers.json."""
    resp = await rate_get(client, COMPANY_TICKERS_URL, limiter)
    resp.raise_for_status()
    data = resp.json()
    mapping: dict[str, str] = {}
    for entry in data.values():
        ticker = entry.get("ticker", "").upper()
        cik = str(entry.get("cik_str", "")).zfill(10)
        if ticker and cik:
            mapping[ticker] = cik
    logger.info("Loaded CIK map: %d tickers", len(mapping))
    return mapping


async def fetch_insider_for_ticker(
    client: httpx.AsyncClient,
    limiter: RateLimiter,
    ticker: str,
    cik: str,
    days: int,
    max_form4s: int,
) -> list[dict]:
    """Fetch insider transactions for a single ticker via EDGAR."""
    from sibyl.domains.equities.data.insider_fetcher import InsiderFetcher

    cutoff = datetime.now(UTC) - timedelta(days=days)

    # Step 1: Get submissions listing (1 request)
    try:
        resp = await rate_get(client, f"{EDGAR_SUBMISSIONS}/CIK{cik}.json", limiter)
        resp.raise_for_status()
        data = resp.json()
    except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException):
        return []

    recent = data.get("filings", {}).get("recent", {})
    forms = recent.get("form", [])
    dates = recent.get("filingDate", [])
    accessions = recent.get("accessionNumber", [])

    # Collect Form 4 accessions within window
    form4s: list[tuple[str, str]] = []
    for i, form in enumerate(forms):
        if form != "4" or i >= len(dates):
            continue
        try:
            fd = datetime.strptime(dates[i], "%Y-%m-%d").replace(tzinfo=UTC)
        except ValueError:
            continue
        if fd < cutoff:
            continue
        form4s.append((dates[i], accessions[i]))

    if not form4s:
        return []

    form4s = form4s[:max_form4s]
    cik_num = cik.lstrip("0") or "0"

    # Step 2: Fetch each Form 4 (2 requests each: index + XML)
    all_txns: list[dict] = []
    for filing_date_str, accession in form4s:
        acc_clean = accession.replace("-", "")
        base = f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{acc_clean}"

        # Get index to find XML filename
        try:
            resp = await rate_get(client, f"{base}/index.json", limiter)
            resp.raise_for_status()
            idx = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException):
            continue

        xml_name = ""
        for item in idx.get("directory", {}).get("item", []):
            name = item.get("name", "")
            if name.endswith(".xml") and "primary_doc" not in name.lower():
                xml_name = name
                break
        if not xml_name:
            continue

        # Fetch XML
        try:
            resp = await rate_get(client, f"{base}/{xml_name}", limiter)
            resp.raise_for_status()
            txns = InsiderFetcher._extract_transactions_from_xml(resp.text, filing_date_str)
            all_txns.extend(txns)
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException):
            continue

    return all_txns


async def process_ticker(
    client: httpx.AsyncClient,
    limiter: RateLimiter,
    sem: asyncio.Semaphore,
    store: object,
    ticker: str,
    cik: str,
    days: int,
    max_form4s: int,
    stats: dict,
) -> None:
    """Process a single ticker with semaphore concurrency control."""
    async with sem:
        try:
            txns = await fetch_insider_for_ticker(
                client,
                limiter,
                ticker,
                cik,
                days,
                max_form4s,
            )
            if txns:
                df = pd.DataFrame(txns)
                df["date"] = pd.to_datetime(df["date"], utc=True)
                store.save_insider_txns(ticker, df)  # type: ignore[attr-defined]
                stats["fetched"] += 1
                stats["rows"] += len(txns)
            else:
                stats["skipped"] += 1
        except Exception:
            stats["errors"] += 1
            logger.warning("[insider] %s FAILED", ticker, exc_info=True)
        finally:
            stats["done"] += 1


async def main() -> None:
    parser = argparse.ArgumentParser(description="Bulk ingest insider data from SEC EDGAR")
    parser.add_argument("--days", type=int, default=730, help="Look back N days (default: 730)")
    parser.add_argument(
        "--max-form4s", type=int, default=10, help="Max Form 4s per ticker (default: 10)"
    )
    parser.add_argument("--max-tickers", type=int, default=0, help="Limit tickers (0=all)")
    parser.add_argument(
        "--concurrency", type=int, default=3, help="Concurrent tickers (default: 3)"
    )
    args = parser.parse_args()

    from sibyl.domains.equities.data.store import EquityDataStore
    from sibyl.domains.equities.data.universe import EquityUniverse

    store = EquityDataStore("data/equities")
    tickers = EquityUniverse().get_tickers()
    if args.max_tickers > 0:
        tickers = tickers[: args.max_tickers]

    limiter = RateLimiter(rate=8.0)  # 8 req/s (below SEC's 10/s limit)
    sem = asyncio.Semaphore(args.concurrency)
    stats: dict[str, int] = {"fetched": 0, "rows": 0, "skipped": 0, "errors": 0, "done": 0}

    async with httpx.AsyncClient(
        timeout=30.0,
        headers={"User-Agent": USER_AGENT},
        follow_redirects=True,
        limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
    ) as client:
        cik_map = await load_cik_map(client, limiter)

        # Launch all tickers concurrently (semaphore limits parallelism)
        tasks = []
        for ticker in tickers:
            cik = cik_map.get(ticker)
            if not cik:
                stats["skipped"] += 1
                stats["done"] += 1
                continue
            tasks.append(
                process_ticker(
                    client,
                    limiter,
                    sem,
                    store,
                    ticker,
                    cik,
                    args.days,
                    args.max_form4s,
                    stats,
                )
            )

        total = len(tickers)
        start = time.time()

        # Progress monitor
        async def monitor() -> None:
            while stats["done"] < total:
                await asyncio.sleep(15)
                elapsed = time.time() - start
                logger.info(
                    "[insider %d/%d] fetched=%d, rows=%d, errors=%d, elapsed=%.0fs, rate=%.1f/s",
                    stats["done"],
                    total,
                    stats["fetched"],
                    stats["rows"],
                    stats["errors"],
                    elapsed,
                    stats["done"] / max(elapsed, 1),
                )

        monitor_task = asyncio.create_task(monitor())
        await asyncio.gather(*tasks)
        monitor_task.cancel()

        elapsed = time.time() - start
        logger.info(
            "Done in %.0fs: %d tickers with data, %d transactions, %d skipped, %d errors",
            elapsed,
            stats["fetched"],
            stats["rows"],
            stats["skipped"],
            stats["errors"],
        )


if __name__ == "__main__":
    asyncio.run(main())
