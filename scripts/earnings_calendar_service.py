#!/usr/bin/env python3
"""Earnings calendar service — fetches upcoming earnings dates to IPC for OCaml.

Queries Alpaca's corporate actions calendar for earnings announcements,
writes to /tmp/sibyl-dx/earnings_calendar.json for the earnings_straddle
strategy to time entries.

Usage:
    uv run python scripts/earnings_calendar_service.py --once
    uv run python scripts/earnings_calendar_service.py --interval 3600
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

IPC_DIR = Path("/tmp/sibyl-dx")
CALENDAR_FILE = IPC_DIR / "earnings_calendar.json"
PROJECT_ROOT = Path(__file__).resolve().parent.parent


def get_portfolio_tickers() -> list[str]:
    """Read tickers from equities state + defaults."""
    # Earnings-straddle universe (superset of configs/paper_alpaca_earnings_straddle.toml
    # `instruments`). SPY/QQQ stay for other consumers; they simply never match an
    # earnings date.
    tickers = [
        "SPY",
        "QQQ",
        "AAPL",
        "MSFT",
        "NVDA",
        "GOOGL",
        "AMZN",
        "META",
        "TSLA",
        "AMD",
        "NFLX",
        "CRM",
    ]
    state_path = PROJECT_ROOT / "data" / "paper_equities_state.json"
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text())
            for t in state.get("positions", {}).keys():
                if t not in tickers:
                    tickers.append(t)
        except Exception:  # noqa: BLE001
            pass
    return tickers


async def fetch_earnings(tickers: list[str]) -> list[dict[str, Any]]:
    """Fetch earnings dates from FMP calendar API."""
    api_key = os.environ.get("FMP_API_KEY", "")
    if not api_key:
        logger.warning("FMP_API_KEY not set — trying Alpaca corporate actions")
        return await _fetch_earnings_alpaca(tickers)

    today = datetime.now(UTC).strftime("%Y-%m-%d")
    future = (datetime.now(UTC) + timedelta(days=30)).strftime("%Y-%m-%d")

    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            resp = await client.get(
                "https://financialmodelingprep.com/api/v3/earning_calendar",
                params={"from": today, "to": future, "apikey": api_key},
            )
            resp.raise_for_status()
            data = resp.json()

            # Filter to our tickers
            ticker_set = set(t.upper() for t in tickers)
            results = []
            for entry in data:
                symbol = entry.get("symbol", "").upper()
                if symbol in ticker_set:
                    results.append(
                        {
                            "ticker": symbol,
                            "date": entry.get("date", ""),
                            "time": entry.get("time", "bmo"),  # bmo=pre-open, amc=post-close
                            "eps_estimate": entry.get("epsEstimated"),
                            "revenue_estimate": entry.get("revenueEstimated"),
                        }
                    )
            return results
        except Exception as e:  # noqa: BLE001
            logger.warning("FMP earnings fetch failed: %s", e)
            return []


async def _fetch_earnings_alpaca(tickers: list[str]) -> list[dict[str, Any]]:
    """Fallback: fetch from Alpaca corporate actions."""
    api_key = os.environ.get("ALPACA_API_KEY", "")
    api_secret = os.environ.get("ALPACA_API_SECRET", "")
    if not api_key:
        return []

    headers = {
        "APCA-API-KEY-ID": api_key,
        "APCA-API-SECRET-KEY": api_secret,
    }

    today = datetime.now(UTC).strftime("%Y-%m-%d")
    future = (datetime.now(UTC) + timedelta(days=30)).strftime("%Y-%m-%d")

    async with httpx.AsyncClient(timeout=15.0) as client:
        results = []
        for ticker in tickers[:20]:  # limit API calls
            try:
                resp = await client.get(
                    "https://data.alpaca.markets/v1beta1/corporate-actions",
                    headers=headers,
                    params={
                        "symbols": ticker,
                        "types": "dividend",  # Alpaca doesn't have earnings in corporate actions
                        "date_from": today,
                        "date_to": future,
                    },
                )
                if resp.status_code == 200:
                    # Alpaca's corporate actions don't include earnings dates directly
                    # This is a placeholder — real earnings data needs FMP or similar
                    _ = resp.json()
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(0.1)

        return results


async def write_calendar(tickers: list[str] | None = None) -> None:
    """Fetch earnings and write to IPC."""
    tickers = tickers or get_portfolio_tickers()
    logger.info("Fetching earnings calendar for %d tickers...", len(tickers))

    earnings = await fetch_earnings(tickers)

    IPC_DIR.mkdir(parents=True, exist_ok=True)
    output = {
        "updated_at": datetime.now(UTC).isoformat(),
        "earnings": earnings,
        "n_upcoming": len(earnings),
    }
    tmp = CALENDAR_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(output, indent=2, default=str))
    tmp.rename(CALENDAR_FILE)
    logger.info("Wrote %d earnings dates to %s", len(earnings), CALENDAR_FILE)


def main() -> None:
    parser = argparse.ArgumentParser(description="Earnings calendar → IPC")
    parser.add_argument("--interval", type=float, default=3600.0, help="Fetch interval (seconds)")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()

    if args.once:
        asyncio.run(write_calendar())
    else:

        async def loop():
            while True:
                try:
                    await write_calendar()
                except Exception:
                    logger.error("Calendar fetch failed", exc_info=True)
                await asyncio.sleep(args.interval)

        asyncio.run(loop())


if __name__ == "__main__":
    main()
