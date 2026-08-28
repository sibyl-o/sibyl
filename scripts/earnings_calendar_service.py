#!/usr/bin/env python3
"""Earnings calendar service — fetches upcoming earnings dates to IPC for OCaml.

Queries FMP's earnings calendar (the `stable` API; the legacy
`/api/v3/earning_calendar` endpoint now returns 403) and writes
/tmp/sibyl-dx/earnings_calendar.json. Consumed by the earnings-aware overlays
(covered_call / csp event-risk gating, ADR-018 P1) and — only behind
SIBYL_ADR002_OVERRIDE — the retired standalone earnings_straddle. Fail-closed:
any fetch failure writes an empty calendar so every downstream strategy no-ops
rather than trading on stale/absent earnings data.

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
            # FMP migrated the earnings calendar to the `stable` API; the old
            # /api/v3/earning_calendar 403s on the current key/tier. `stable`
            # returns a JSON array of {symbol, date, epsEstimated, ...} (no
            # bmo/amc `time` field — default it below; the overlays key on the
            # DATE, not the session).
            resp = await client.get(
                "https://financialmodelingprep.com/stable/earnings-calendar",
                params={"from": today, "to": future, "apikey": api_key},
            )
            resp.raise_for_status()
            data = resp.json()

            # Fail-closed on an error/empty/non-array body (FMP returns a dict
            # like {"Error Message": ...} on auth/tier failure).
            if not isinstance(data, list):
                logger.warning(
                    "FMP earnings: unexpected body %s — empty calendar", type(data).__name__
                )
                return []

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
                            "time": entry.get("time", "bmo"),  # stable omits it → default pre-open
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
                    # Alpaca corporate actions don't carry earnings dates — FMP
                    # is the correct source. Intentionally empty (stub).
                    pass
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
