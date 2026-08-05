#!/usr/bin/env python3
"""Ingest daily ETF prices via the Alpaca feed resolved by `resolve_price_feed()`.

Fetches 6+ years of daily OHLCV for sector ETFs (GICS), broad market
(SPY/QQQ), and safe-haven assets (GLD/TLT/AGG).  These are used by:
  - Dual-momentum backtest (scripts/backtest_dual_momentum.py)
  - Equities Bayesian expert (sector regime model)
  - Portfolio allocation benchmarking

Usage:
    uv run python scripts/ingest_alpaca_etfs.py
    uv run python scripts/ingest_alpaca_etfs.py --start 2024-01-01

End date defaults to YESTERDAY (UTC), not today — see `--end` below. The script
is idempotent at the parquet level: each run atomically replaces the per-ticker
file with the full history.
"""

from __future__ import annotations

import argparse
import asyncio
import glob
import logging
import os
import time
from datetime import UTC, datetime, timedelta

import httpx
import pandas as pd

from sibyl.domains.equities.data.price_fetcher import (
    resolve_price_feed,
    volume_basis_for_feed,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

ALPACA_DATA_URL = "https://data.alpaca.markets"
DEFAULT_START_DATE = "2020-01-01"
DATA_DIR = "data/equities/prices"
RATE_DELAY = 0.35  # ~170 req/min, well under 200/min limit

# 11 GICS sector ETFs + broad market + safe haven
ETF_TICKERS = [
    # Sector ETFs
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
    # Broad market
    "SPY",
    "QQQ",
    # Safe haven / alternatives
    "GLD",
    "TLT",
    "AGG",
]


async def fetch_bars(
    client: httpx.AsyncClient,
    ticker: str,
    api_key: str,
    api_secret: str,
    start_date: str,
    end_date: str,
    feed: str,
    basis: str,
) -> pd.DataFrame:
    """Fetch all daily bars for a ticker from the resolved Alpaca feed."""
    # Same three defects as scripts/ingest_alpaca_prices.py, in a script that writes
    # the SAME directory: a hardcoded feed, no basis stamp, and a truncating write.
    # These 16 ETF files (SPY/QQQ/GLD/TLT/AGG + the 11 sector SPDRs) are the ones the
    # 2026-08-02 SIP re-ingest could NOT fix, because they are not in the equity
    # universe that script iterates — they surfaced only because the new
    # `volume_basis` column was ABSENT from exactly these files.
    headers = {
        "APCA-API-KEY-ID": api_key,
        "APCA-API-SECRET-KEY": api_secret,
    }
    params = {
        "timeframe": "1Day",
        "start": start_date,
        "end": end_date,
        "limit": 10000,
        "feed": feed,
        "adjustment": "all",  # split + dividend adjusted
    }

    all_bars: list[dict] = []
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
                "volume_basis": basis,
            }
        )

    return pd.DataFrame(rows)


async def main(start_date: str, end_date: str) -> None:
    # Load .env into os.environ (handles quotes, comments, etc.)
    try:
        from dotenv import load_dotenv

        load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))
    except ImportError:
        pass

    # Accept both Alpaca-canonical and Sibyl-canonical env var names.
    # /etc/sibyl/env on gmk uses ALPACA_API_KEY/ALPACA_API_SECRET.
    api_key = os.environ.get("ALPACA_API_KEY") or os.environ.get("APCA_API_KEY_ID") or ""
    api_secret = os.environ.get("ALPACA_API_SECRET") or os.environ.get("APCA_API_SECRET_KEY") or ""

    if not api_key or not api_secret:
        logger.error("ALPACA_API_KEY (or APCA_API_KEY_ID) + secret required")
        return

    # Resolved ONCE per run, not per ticker (see ingest_alpaca_prices.py) — and
    # BEFORE the banner, so the banner can name what was actually resolved.
    feed = resolve_price_feed()
    basis = volume_basis_for_feed(feed)

    # NAMES THE FEED IT ACTUALLY USES. This said "from Alpaca IEX" while the request
    # below resolved SIP — positive confirmation of the wrong thing, which is worse
    # than no banner, and is exactly what the sibling ingester's test forbids.
    logger.info(
        "Ingesting %d ETF tickers from Alpaca feed=%s basis=%s (%s to %s)",
        len(ETF_TICKERS),
        feed,
        basis,
        start_date,
        end_date,
    )

    os.makedirs(DATA_DIR, exist_ok=True)
    # Sweep temps orphaned by a SIGKILL between `to_parquet` and `os.replace`. The
    # `finally` in the write path covers an exception; it cannot cover a kill, and
    # nothing else ever removes these. Harmless individually, but they accumulate
    # silently in the same directory readers glob.
    for _orphan in glob.glob(os.path.join(DATA_DIR, "*.parquet.tmp-*")):
        try:
            os.unlink(_orphan)
            logger.info("removed orphaned temp %s", os.path.basename(_orphan))
        except OSError:  # another run owns it, or it vanished — either is fine
            pass

    total_rows = 0
    errors = 0
    t0 = time.monotonic()

    async with httpx.AsyncClient(base_url=ALPACA_DATA_URL, timeout=30.0) as client:
        for i, ticker in enumerate(ETF_TICKERS):
            try:
                df = await fetch_bars(
                    client, ticker, api_key, api_secret, start_date, end_date, feed, basis
                )
                if not df.empty:
                    path = os.path.join(DATA_DIR, f"{ticker}.parquet")
                    # Atomic: live services read this store during a re-ingest.
                    tmp = f"{path}.tmp-{os.getpid()}"
                    try:
                        df.to_parquet(tmp, index=False)
                        os.replace(tmp, path)
                    finally:
                        if os.path.exists(tmp):
                            os.unlink(tmp)
                    total_rows += len(df)
                    logger.info(
                        "[%d/%d] %s: %d bars (total: %d)",
                        i + 1,
                        len(ETF_TICKERS),
                        ticker,
                        len(df),
                        total_rows,
                    )
                else:
                    logger.warning("[%d/%d] %s: no data", i + 1, len(ETF_TICKERS), ticker)
            except Exception:
                errors += 1
                logger.warning("[%d/%d] %s: FAILED", i + 1, len(ETF_TICKERS), ticker, exc_info=True)

            await asyncio.sleep(RATE_DELAY)

    elapsed = time.monotonic() - t0
    logger.info(
        "Done: %d tickers, %d total rows, %d errors, %.1f seconds",
        len(ETF_TICKERS),
        total_rows,
        errors,
        elapsed,
    )


if __name__ == "__main__":
    # YESTERDAY, not today — the same SIP recency gate documented at length in
    # ingest_alpaca_prices.py, and this script now resolves the SAME feed. An `end`
    # of today returns HTTP 403 "subscription does not permit querying recent SIP
    # data" for EVERY ticker; the per-ticker handler swallows it and the run walks
    # all 16 ETFs writing nothing.
    #
    # This default was `today` while the request was hardcoded to IEX, where it was
    # harmless. Switching the feed made a previously-fine default a guaranteed
    # total failure — the coupling is invisible from either change alone, which is
    # why it is spelled out here rather than left to the next reader to rediscover.
    yesterday_utc = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--start",
        default=DEFAULT_START_DATE,
        help=f"Start date YYYY-MM-DD (default {DEFAULT_START_DATE})",
    )
    parser.add_argument(
        "--end",
        default=yesterday_utc,
        help="End date YYYY-MM-DD (default: yesterday UTC — SIP is recency-gated)",
    )
    args = parser.parse_args()
    asyncio.run(main(args.start, args.end))
