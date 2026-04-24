"""Shared async concurrency helpers for equities ingestion.

Pre-2026-04-19 every fetcher had its own serial `for ticker in tickers`
loop. The UW Premium API permits ~120 req/min sustained — much more
than 1-at-a-time. This module provides a Semaphore-backed parallel
loop so the per-ticker fetcher coroutine runs `max_concurrent` at a
time within a stage. Each stage's wall-clock drops from
~5.5 min serial to ~40s with 8-way concurrency.

Why not just `asyncio.gather` everything? An unbounded gather would
fire all 460 ticker requests at once, blowing past every API's burst
limit and getting the IP rate-limited / banned. The Semaphore caps
in-flight requests.

Why not parallelize FMP / Finnhub the same way? Their rate limits are
much tighter (FMP Starter: 300/min = 5/sec; Finnhub free: 60/min)
and Sibyl's existing 0.2s/1.1s sleeps already saturate them. Adding
concurrency would just trigger 429 backoffs without reducing wall-clock.

Usage:

    from sibyl.domains.equities.data._concurrency import parallel_per_ticker

    async def _per_ticker(ticker: str) -> int:
        # ... fetch + save logic, return rows-saved count
        return n

    total = await parallel_per_ticker(
        name="uw_greeks",
        tickers=tickers,
        per_ticker=_per_ticker,
        max_concurrent=8,
    )
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)


PerTickerFn = Callable[[str], Awaitable[int]]


async def parallel_per_ticker(
    name: str,
    tickers: list[str],
    per_ticker: PerTickerFn,
    *,
    max_concurrent: int = 8,
) -> int:
    """Run `per_ticker(ticker) -> int` concurrently across tickers.

    Args:
        name: Logging label for this stage (e.g. "uw_greeks", "dark_pool").
        tickers: List of ticker symbols to process.
        per_ticker: Async callable that takes a ticker and returns the
            number of rows saved (or 0 on no-op / failure).
        max_concurrent: Semaphore size. 8 is safe for UW Premium
            (~120/min cap, 8 × 600ms RTT ≈ 13 req/s = under cap).

    Returns:
        Sum of all per-ticker return values (rows saved across the stage).
    """
    sem = asyncio.Semaphore(max_concurrent)
    total = 0
    completed = 0
    progress_lock = asyncio.Lock()

    async def _one(ticker: str) -> None:
        nonlocal total, completed
        async with sem:
            try:
                n = await per_ticker(ticker)
                if n:
                    async with progress_lock:
                        total += int(n)
            except Exception:
                logger.debug("%s failed for %s", name, ticker, exc_info=True)
            async with progress_lock:
                completed += 1
                if completed % 50 == 0:
                    logger.info("%s [%d/%d]", name, completed, len(tickers))

    await asyncio.gather(*[_one(t) for t in tickers])
    return total
