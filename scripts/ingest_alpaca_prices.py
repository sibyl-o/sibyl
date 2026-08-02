#!/usr/bin/env python3
"""Bulk ingest 5+ years of daily prices via the Alpaca consolidated (SIP) feed.

Replaces the Polygon-sourced 2-year price data with 6+ years from Alpaca,
enabling proper train(3yr) + val(1yr) + test(6mo) temporal splits.

Usage:
    uv run python scripts/ingest_alpaca_prices.py
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import UTC, datetime

import httpx
import pandas as pd

from sibyl.domains.equities.data.price_fetcher import resolve_price_feed, volume_basis_for_feed

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

ALPACA_DATA_URL = "https://data.alpaca.markets"
START_DATE = "2020-01-01"
END_DATE = datetime.now(UTC).date().isoformat()
DATA_DIR = "data/equities/prices"
RATE_DELAY = 0.35  # ~170 req/min, well under 200/min limit


async def fetch_bars(
    client: httpx.AsyncClient,
    ticker: str,
    api_key: str,
    api_secret: str,
) -> pd.DataFrame:
    """Fetch all daily bars for a ticker from the resolved Alpaca feed."""
    feed = resolve_price_feed()
    basis = volume_basis_for_feed(feed)
    headers = {
        "APCA-API-KEY-ID": api_key,
        "APCA-API-SECRET-KEY": api_secret,
    }
    params = {
        "timeframe": "1Day",
        "start": START_DATE,
        "end": END_DATE,
        "limit": 10000,
        # RESOLVED, never hardcoded. This script WRITES the parquet store that is
        # the trainer's source of truth, so the feed it requests decides the volume
        # basis of every future model — `volume` and `vwap` are FEED-SCOPED (Alpaca
        # derives both from the trades the selected feed reports).
        #
        # It said "iex" until 2026-08-02. PR #1635 moved the SERVING fetcher to the
        # consolidated tape but missed this one, so the two halves disagreed and a
        # "re-ingest to fix the IEX volume defect" would have faithfully rewritten
        # the defect across all 899 tickers. One resolver, one convention: a
        # deliberate downgrade now has to go through SIBYL_EQUITY_PRICE_FEED, which
        # logs a WARNING naming the consequence.
        "feed": feed,
        "adjustment": "all",  # split + dividend adjusted
    }

    all_bars = []
    page_token = None

    while True:
        if page_token:
            params["page_token"] = page_token

        resp = await client.get(
            f"/v2/stocks/{ticker}/bars",
            headers=headers,
            params=params,
        )
        resp.raise_for_status()
        data = resp.json()

        bars = data.get("bars") or []
        all_bars.extend(bars)

        page_token = data.get("next_page_token")
        if not page_token:
            break

    if not all_bars:
        return pd.DataFrame(
            columns=["date", "open", "high", "low", "close", "volume", "vwap", "volume_basis"]
        )

    rows = []
    for bar in all_bars:
        rows.append(
            {
                "date": datetime.fromisoformat(bar["t"].replace("Z", "+00:00")),
                "open": float(bar["o"]),
                "high": float(bar["h"]),
                "low": float(bar["l"]),
                "close": float(bar["c"]),
                "volume": float(bar["v"]),
                "vwap": float(bar.get("vw", 0.0)),
                # WHICH TAPE these numbers came off, stored beside them. `volume`
                # and `vwap` are feed-scoped, so a store written by two different
                # runs is a store with two different units in one column — and an
                # interrupted re-ingest produces exactly that, silently. The seam
                # DETECTOR (`price_fetcher.detect_volume_basis_seam`) infers a
                # boundary after the fact; this records the fact itself, so a
                # half-migrated store is readable rather than reconstructable.
                "volume_basis": basis,
            }
        )

    return pd.DataFrame(rows)


async def main() -> None:
    # Load .env into os.environ (handles quotes, comments, etc.)
    try:
        from dotenv import load_dotenv

        load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))
    except ImportError:
        pass

    api_key = os.environ.get("APCA_API_KEY_ID", "")
    api_secret = os.environ.get("APCA_API_SECRET_KEY", "")

    if not api_key or not api_secret:
        logger.error("APCA_API_KEY_ID and APCA_API_SECRET_KEY required")
        return

    # Load universe
    from sibyl.domains.equities.data.universe import EquityUniverse

    universe = EquityUniverse()
    tickers = universe.get_tickers()
    feed = resolve_price_feed()
    logger.info(
        "Ingesting %d tickers from Alpaca feed=%s basis=%s (%s to %s)",
        len(tickers),
        feed,
        volume_basis_for_feed(feed),
        START_DATE,
        END_DATE,
    )

    os.makedirs(DATA_DIR, exist_ok=True)

    total_rows = 0
    errors = 0
    t0 = time.monotonic()

    async with httpx.AsyncClient(base_url=ALPACA_DATA_URL, timeout=30.0) as client:
        for i, ticker in enumerate(tickers):
            try:
                df = await fetch_bars(client, ticker, api_key, api_secret)
                if not df.empty:
                    path = os.path.join(DATA_DIR, f"{ticker}.parquet")
                    # ATOMIC. Live paper-equities services read this exact store
                    # while a re-ingest is running, and `to_parquet` truncates the
                    # destination before it finishes writing — so a crash, an OOM,
                    # or a reader arriving mid-write sees a partial file rather
                    # than either the old one or the new one. Same-directory temp
                    # + os.replace makes the swap a single rename.
                    tmp = f"{path}.tmp-{os.getpid()}"
                    try:
                        df.to_parquet(tmp, index=False)
                        os.replace(tmp, path)
                    finally:
                        if os.path.exists(tmp):
                            os.unlink(tmp)
                    total_rows += len(df)
                    if (i + 1) % 50 == 0 or i == 0:
                        elapsed = time.monotonic() - t0
                        rate = (i + 1) / elapsed * 60
                        logger.info(
                            "[%d/%d] %s: %d bars (total: %d, %.0f tickers/min)",
                            i + 1,
                            len(tickers),
                            ticker,
                            len(df),
                            total_rows,
                            rate,
                        )
                else:
                    logger.warning("[%d/%d] %s: no data", i + 1, len(tickers), ticker)
            except Exception:
                errors += 1
                logger.warning("[%d/%d] %s: FAILED", i + 1, len(tickers), ticker, exc_info=True)

            await asyncio.sleep(RATE_DELAY)

    elapsed = time.monotonic() - t0
    logger.info(
        "Done: %d tickers, %d total rows, %d errors, %.1f seconds",
        len(tickers),
        total_rows,
        errors,
        elapsed,
    )


if __name__ == "__main__":
    asyncio.run(main())
