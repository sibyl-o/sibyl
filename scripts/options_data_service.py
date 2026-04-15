#!/usr/bin/env python3
"""Options data service — feeds UW/FMP signals to OCaml via IPC.

Reads the current equities portfolio from paper_equities_state.json,
then periodically writes options market data (IV, GEX, max pain, etc.)
for each held ticker to /tmp/sibyl-dx/options_market_data.json.

The OCaml DX engine reads this file to make options overlay decisions
(covered calls, CSPs, iron condors, VRP harvest).

Usage:
    uv run python scripts/options_data_service.py
    uv run python scripts/options_data_service.py --interval 900
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
STATE_FILE = PROJECT_ROOT / "data" / "paper_equities_state.json"


def get_portfolio_tickers() -> list[str]:
    """Read current holdings from paper equities state."""
    if not STATE_FILE.exists():
        logger.warning("No equities state file, using default universe")
        return [
            "AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA",
            "JPM", "V", "UNH", "HD", "PG", "MA", "JNJ", "LLY",
            "ABBV", "MRK", "AVGO", "COST", "TMO",
        ]
    state = json.loads(STATE_FILE.read_text())
    tickers = list(state.get("positions", {}).keys())
    if not tickers:
        logger.warning("No positions in state file, using default universe")
        return ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN"]
    logger.info("Loaded %d tickers from portfolio", len(tickers))
    return tickers


async def run(interval: float) -> None:
    from sibyl.execution.options_data_writer import OptionsDataWriter
    from sibyl.ipc.bridge import DXBridge

    tickers = get_portfolio_tickers()
    writer = OptionsDataWriter(DXBridge(), interval_seconds=interval)

    # Handle shutdown
    loop = asyncio.get_event_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, writer.stop)

    await writer.run(tickers)


def main() -> None:
    parser = argparse.ArgumentParser(description="Options data service (UW/FMP → IPC)")
    parser.add_argument("--interval", type=float, default=900.0,
                        help="Update interval in seconds (default: 900 = 15 min)")
    args = parser.parse_args()
    asyncio.run(run(args.interval))


if __name__ == "__main__":
    main()
