#!/usr/bin/env python3
"""Festina CSP executor — weekly oneshot entrypoint.

Replaces the OCaml ``sibyl-dx-paper`` CSP loop. Reads conviction directly from
Postgres (the authoritative Festina allocation, not the race-clobbered IPC
JSON), fetches real put chains + inline greeks from **Public.com** (the Alpaca
paper feed lacked an OPRA subscription → bid=0/iv=0), and records cash-secured
puts on Festina HOLD/WATCH names — once per run, after ``sibyl-festina-execute``.

A oneshot, NOT a persistent poll loop: a CSP is a weekly decision, so there is
no long-running process to hang or SIGKILL on shutdown.

Simulation: with the broker-independent sim wiring (LedgerBookSource + NoopBroker)
it records intended opens to the ledger and settles them at expiry against real
Public spot — producing real closed-trade data with zero live money. Live
placement (a real PublicBroker) is a separate, deliberate step.

Usage:
    python scripts/run_csp_executor.py --dry-run   # simulate (default)
    python scripts/run_csp_executor.py --live      # (live placement not yet wired)
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("csp-executor")


async def run(*, dry_run: bool) -> int:
    from sibyl.domains.equities.data.universe import _SECTOR_MAP
    from sibyl.exchanges.public.auth import PublicAuth
    from sibyl.exchanges.public.client import PublicClient
    from sibyl.execution.csp_executor.conviction import PgConvictionSource, StaleConvictionError
    from sibyl.execution.csp_executor.events import load_earnings_dates, load_market_event_dates
    from sibyl.execution.csp_executor.ledger import (
        DEFAULT_LEDGER_PATH,
        JsonlTradeLedger,
        read_open_lots,
    )
    from sibyl.execution.csp_executor.public_ports import PublicChainSource, PublicSpotSource
    from sibyl.execution.csp_executor.shell import FestinaCSPExecutor
    from sibyl.execution.csp_executor.sim_ports import LedgerBookSource, NoopBroker
    from sibyl.ipc.bridge import DXBridge

    # Live placement via a real broker is not wired yet (NoopBroker guards it).
    # Don't silently no-op a --live request — run the simulation and say so.
    if not dry_run:
        logger.warning(
            "live placement is not wired (Public broker pending) — running --dry-run simulation"
        )
        dry_run = True

    # Public.com is the data source: real option chains + inline greeks at $0
    # (the Alpaca paper feed lacked an OPRA subscription → bid=0/iv=0). The book
    # comes from the LEDGER's open lots and the broker is a NoopBroker, so the
    # simulation is fully broker-independent: real data in → sim opens → settle at
    # expiry vs real spot → real closed-trade data for the scorer/optimizer.
    client = PublicClient(auth=PublicAuth.from_env())
    sector_of = dict(_SECTOR_MAP)
    ledger = JsonlTradeLedger()
    bridge = DXBridge()
    executor = FestinaCSPExecutor(
        conviction=PgConvictionSource(),
        chains=PublicChainSource(client),
        broker=NoopBroker(),
        book=LedgerBookSource(lambda: read_open_lots(DEFAULT_LEDGER_PATH), sector_of),
        ledger=ledger,
        sector_of=sector_of,
        spot=PublicSpotSource(client),
        lot_source=lambda: read_open_lots(DEFAULT_LEDGER_PATH),
        market_event_dates=load_market_event_dates(),
        earnings_dates=load_earnings_dates(bridge),
    )
    try:
        # Settle expirations from prior runs FIRST (realized P&L → the expectancy
        # scorer), then record this week's new (simulated) opens.
        settled = await executor.settle_expired()
        if settled:
            logger.info("csp-executor settled %d expired CSP(s)", len(settled))
            # ADR-015/021: refresh the per-(config_id, params_version) expectancy
            # series (+ data/options/rolling_ic.jsonl mirror). sim=True — the
            # NoopBroker stream is an honest measurement OF A SIM, marked ':sim'.
            # Fail-soft inside; a measurement failure never aborts the run.
            from sibyl.execution.csp_executor.measurement import persist_csp_expectancy_points

            points = persist_csp_expectancy_points(sim=True)
            if points:
                logger.info("csp-executor persisted %d expectancy series point(s)", len(points))
        res = await executor.run_once(dry_run=dry_run)
    except StaleConvictionError as exc:
        logger.error("stale conviction — aborting without selling: %s", exc)
        return 2
    finally:
        close = getattr(client, "close", None)
        if close is not None:
            try:
                await close()
            except Exception:  # noqa: BLE001 — best-effort cleanup
                logger.debug("public client close failed", exc_info=True)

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
