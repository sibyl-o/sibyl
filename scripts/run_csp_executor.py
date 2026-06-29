#!/usr/bin/env python3
"""Festina CSP executor — weekly oneshot entrypoint.

Replaces the OCaml ``sibyl-dx-paper`` CSP loop. Reads conviction directly from
Postgres (the authoritative Festina allocation, not the race-clobbered IPC
JSON), fetches Alpaca put chains, computes real signed greeks, and sells
cash-secured puts on Festina HOLD/WATCH names — once per run, triggered after
the weekly ``sibyl-festina-execute``.

A oneshot, NOT a persistent poll loop: a CSP is a weekly decision, so there is
no long-running process to hang or SIGKILL on shutdown.

    sibyl-paper safety: forces ALPACA_PAPER=true before reading creds.

Usage:
    python scripts/run_csp_executor.py --dry-run   # log intended orders only
    python scripts/run_csp_executor.py --live      # place orders
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("csp-executor")


async def run(*, dry_run: bool) -> int:
    # Force paper before reading creds — this surface must never touch live.
    os.environ["ALPACA_PAPER"] = "true"

    from sibyl.domains.equities.data.universe import _SECTOR_MAP
    from sibyl.exchanges.alpaca.auth import AlpacaAuth
    from sibyl.exchanges.alpaca.client import AlpacaClient
    from sibyl.execution.csp_executor.alpaca_ports import (
        AlpacaBookSource,
        AlpacaBroker,
        AlpacaChainSource,
        AlpacaSpotSource,
    )
    from sibyl.execution.csp_executor.conviction import PgConvictionSource, StaleConvictionError
    from sibyl.execution.csp_executor.events import load_earnings_dates, load_market_event_dates
    from sibyl.execution.csp_executor.ledger import (
        DEFAULT_LEDGER_PATH,
        JsonlTradeLedger,
        read_open_lots,
    )
    from sibyl.execution.csp_executor.shell import FestinaCSPExecutor
    from sibyl.ipc.bridge import DXBridge

    client = AlpacaClient(auth=AlpacaAuth.from_env())
    if not client.is_paper:  # belt-and-suspenders
        logger.error("refusing to run CSP executor against a LIVE Alpaca endpoint")
        return 3

    sector_of = dict(_SECTOR_MAP)
    ledger = JsonlTradeLedger()
    bridge = DXBridge()
    executor = FestinaCSPExecutor(
        conviction=PgConvictionSource(),
        chains=AlpacaChainSource(client),
        broker=AlpacaBroker(client),
        book=AlpacaBookSource(client, sector_of),
        ledger=ledger,
        sector_of=sector_of,
        spot=AlpacaSpotSource(client),
        lot_source=lambda: read_open_lots(DEFAULT_LEDGER_PATH),
        market_event_dates=load_market_event_dates(),
        earnings_dates=load_earnings_dates(bridge),
    )
    try:
        # Settle any expirations from prior runs FIRST (realized P&L → the
        # expectancy scorer), then sell this week's new puts.
        settled = await executor.settle_expired()
        if settled:
            logger.info("csp-executor settled %d expired CSP(s)", len(settled))
        res = await executor.run_once(dry_run=dry_run)
    except StaleConvictionError as exc:
        logger.error("stale conviction — aborting without selling: %s", exc)
        return 2
    finally:
        await client.close()

    logger.info(
        "csp-executor done: run_id=%d dry_run=%s eligible=%d orders=%d placed=%d degenerate=%s",
        res.run_id,
        res.dry_run,
        res.n_eligible,
        res.n_orders,
        res.n_placed,
        res.degenerate,
    )
    if res.degenerate:
        logger.warning(
            "DEGENERATE: %d conviction names but 0 orders — reasons: %s",
            res.n_eligible,
            "; ".join(f"{t}:{r}" for t, r in res.rejections[:12]),
        )
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Festina CSP executor (weekly oneshot)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="log intended orders, place nothing")
    mode.add_argument("--live", action="store_true", help="place orders on Alpaca paper")
    args = parser.parse_args()
    # Default to dry-run unless --live is explicit (fail-safe).
    dry_run = not args.live
    sys.exit(asyncio.run(run(dry_run=dry_run)))


if __name__ == "__main__":
    main()
