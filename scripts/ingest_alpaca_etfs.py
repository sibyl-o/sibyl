#!/usr/bin/env python3
"""Ingest daily ETF prices via Alpaca IEX feed.

Fetches 6+ years of daily OHLCV for sector ETFs (GICS), broad market
(SPY/QQQ), and safe-haven assets (GLD/TLT/AGG).  These are used by:
  - Dual-momentum backtest (scripts/backtest_dual_momentum.py)
  - Equities Bayesian expert (sector regime model)
  - Portfolio allocation benchmarking

Usage:
    uv run python scripts/ingest_alpaca_etfs.py
    uv run python scripts/ingest_alpaca_etfs.py --start 2024-01-01

End date defaults to today (UTC). The script is idempotent at the parquet
level — each run overwrites the per-ticker file with the full history.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import time
from datetime import UTC, date, datetime

import httpx
import pandas as pd

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

ALPACA_DATA_URL = "https://data.alpaca.markets"
DEFAULT_START_DATE = "2020-01-01"
DATA_DIR = "data/equities/prices"
RATE_DELAY = 0.35  # ~170 req/min, well under 200/min limit

# 11 GICS sector ETFs + broad market + safe haven
ETF_TICKERS = [
    # Sector ETFs
    "XLK", "XLF", "XLE", "XLV", "XLI", "XLY", "XLP", "XLU", "XLRE", "XLC", "XLB",
    # Broad market
    "SPY", "QQQ",
    # Safe haven / alternatives
    "GLD", "TLT", "AGG",
]


async def fetch_bars(
    client: httpx.AsyncClient,
    ticker: str,
    api_key: str,
    api_secret: str,
    start_date: str,
    end_date: str,
) -> pd.DataFrame:
    """Fetch all daily bars for a ticker from Alpaca IEX feed."""
    headers = {
        "APCA-API-KEY-ID": api_key,
        "APCA-API-SECRET-KEY": api_secret,
    }
    params = {
        "timeframe": "1Day",
        "start": start_date,
        "end": end_date,
        "limit": 10000,
        "feed": "iex",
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
        return pd.DataFrame(columns=["date", "open", "high", "low", "close", "volume", "vwap"])

    rows = []
    for bar in all_bars:
        rows.append({
            "date": datetime.fromisoformat(bar["t"].replace("Z", "+00:00")),
            "open": float(bar["o"]),
            "high": float(bar["h"]),
            "low": float(bar["l"]),
            "close": float(bar["c"]),
            "volume": float(bar["v"]),
            "vwap": float(bar.get("vw", 0.0)),
        })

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
    api_key = (
        os.environ.get("ALPACA_API_KEY")
        or os.environ.get("APCA_API_KEY_ID")
        or ""
    )
    api_secret = (
        os.environ.get("ALPACA_API_SECRET")
        or os.environ.get("APCA_API_SECRET_KEY")
        or ""
    )

    if not api_key or not api_secret:
        logger.error("ALPACA_API_KEY (or APCA_API_KEY_ID) + secret required")
        return

    logger.info(
        "Ingesting %d ETF tickers from Alpaca IEX (%s to %s)",
        len(ETF_TICKERS), start_date, end_date,
    )

    os.makedirs(DATA_DIR, exist_ok=True)

    total_rows = 0
    errors = 0
    t0 = time.monotonic()

    async with httpx.AsyncClient(base_url=ALPACA_DATA_URL, timeout=30.0) as client:
        for i, ticker in enumerate(ETF_TICKERS):
            try:
                df = await fetch_bars(
                    client, ticker, api_key, api_secret, start_date, end_date
                )
                if not df.empty:
                    path = os.path.join(DATA_DIR, f"{ticker}.parquet")
                    df.to_parquet(path, index=False)
                    total_rows += len(df)
                    logger.info(
                        "[%d/%d] %s: %d bars (total: %d)",
                        i + 1, len(ETF_TICKERS), ticker, len(df), total_rows,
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
        len(ETF_TICKERS), total_rows, errors, elapsed,
    )


if __name__ == "__main__":
    today_utc = datetime.now(UTC).date().isoformat()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--start",
        default=DEFAULT_START_DATE,
        help=f"Start date YYYY-MM-DD (default {DEFAULT_START_DATE})",
    )
    parser.add_argument(
        "--end",
        default=today_utc,
        help="End date YYYY-MM-DD (default: today UTC)",
    )
    args = parser.parse_args()
    asyncio.run(main(args.start, args.end))
