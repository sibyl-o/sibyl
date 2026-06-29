#!/usr/bin/env python3
"""Options data service — feeds UW/FMP signals to OCaml via IPC.

Builds the feed universe as ``current holdings ∪ Festina conviction set`` and
periodically writes options market data (IV, GEX, max pain, etc.) for each name
to /tmp/sibyl-dx/options_market_data.json.

The OCaml DX engine reads this file to make options overlay decisions
(covered calls, CSPs, iron condors, VRP harvest). CRITICAL: the OCaml CSP
strategy builds candidates by intersecting THIS feed with the Festina conviction
gate (festina_conviction.json). Sourcing the feed only from current holdings
made that intersection empty by construction — a CSP enters names you do NOT yet
hold (the 2026-06-29 "74 cycles, 0 orders" bug). We therefore union the
conviction set in, guaranteeing feed ⊇ gate. The universe is re-resolved every
cycle so a newly-convicted name starts getting data without a restart.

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
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
STATE_FILE = PROJECT_ROOT / "data" / "paper_equities_state.json"

# Cold-start fallback only — used when there are no holdings AND no conviction
# IPC yet. Once Festina has run, the conviction set drives the universe.
DEFAULT_UNIVERSE = [
    "AAPL",
    "MSFT",
    "NVDA",
    "GOOGL",
    "AMZN",
    "META",
    "TSLA",
    "JPM",
    "V",
    "UNH",
    "HD",
    "PG",
    "MA",
    "JNJ",
    "LLY",
    "ABBV",
    "MRK",
    "AVGO",
    "COST",
    "TMO",
]


def get_holdings_tickers() -> list[str]:
    """Read current holdings from paper equities state (no default baked in).

    Returns [] when the state file is absent or holds no positions — the caller
    unions this with the Festina conviction set and falls back to
    DEFAULT_UNIVERSE only when both are empty.
    """
    if not STATE_FILE.exists():
        return []
    try:
        state = json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        logger.warning("Failed to read %s; treating holdings as empty", STATE_FILE)
        return []
    return list(state.get("positions", {}).keys())


def get_conviction_tickers(bridge) -> list[str]:
    """Read the Festina conviction universe (HOLD/WATCH names) from the IPC.

    These are the names the OCaml CSP strategy will sell puts on — the feed MUST
    cover them or the candidate scan (feed ∩ conviction) is empty. Fail-soft:
    a missing/unparseable IPC yields [] (we still feed holdings + default).
    """
    try:
        queue = bridge.read_festina_conviction()
    except Exception:
        logger.warning("Failed to read festina_conviction IPC for universe", exc_info=True)
        return []
    if queue is None:
        return []
    return [fc.ticker for fc in queue.tickers if getattr(fc, "ticker", "")]


async def run(interval: float) -> None:
    from sibyl.execution.options_data_writer import OptionsDataWriter, resolve_feed_universe
    from sibyl.ipc.bridge import DXBridge

    bridge = DXBridge()

    def resolve_universe() -> list[str]:
        holdings = get_holdings_tickers()
        conviction = get_conviction_tickers(bridge)
        universe = resolve_feed_universe(holdings, conviction, default=DEFAULT_UNIVERSE)
        logger.info(
            "Options-data universe: %d holdings ∪ %d conviction → %d names",
            len(holdings),
            len(conviction),
            len(universe),
        )
        return universe

    writer = OptionsDataWriter(bridge, interval_seconds=interval)

    # Handle shutdown
    loop = asyncio.get_event_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, writer.stop)

    # Re-resolve the universe every cycle so a newly-convicted name (or a new
    # holding) starts getting options data without a service restart.
    await writer.run(resolve_universe(), universe_provider=resolve_universe)


def main() -> None:
    parser = argparse.ArgumentParser(description="Options data service (UW/FMP → IPC)")
    parser.add_argument(
        "--interval",
        type=float,
        default=900.0,
        help="Update interval in seconds (default: 900 = 15 min)",
    )
    args = parser.parse_args()
    asyncio.run(run(args.interval))


if __name__ == "__main__":
    main()
