#!/usr/bin/env python3
"""Daily mark-to-market settle job (WS-FLY FLY-2).

Once per session close — after the CME official settle window — pull the EOD
settlement price for each held futures contract, compute the day's P&L, and
publish ``MarkToMarketEvent``s onto the SettlementBus MTM channel, where the
WS-FLY consumers pick them up: ``MtmAnomalySubscriber`` (outsized daily losses →
research tickets, ADR-015) and ``LedgerMtmSubscriber`` (daily variation margin →
paper-ledger fold when ``SIBYL_PAPER_LEDGER_SHADOW=1``).

Idempotent at ``(instrument, settlement_date)`` — a re-run publishes
``daily_pnl=0``. Graceful no-op when the IBKR gateway is unreachable or no
futures are held, so the systemd timer never fails a quiet day.

    uv run python scripts/run_mtm_settle.py [--config CFG] [--live] [--date YYYY-MM-DD]
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from datetime import UTC, date, datetime

logger = logging.getLogger("mtm_settle")


def _build_mtm_bus():  # noqa: ANN202
    """A SettlementBus with the two WS-FLY MTM consumers registered."""
    from sibyl.learning.paper_ledger_mtm import LedgerMtmSubscriber
    from sibyl.learning.settlement_bus import SettlementBus

    bus = SettlementBus()
    bus.subscribe_mtm(LedgerMtmSubscriber(domain="futures", account="paper"))
    try:
        from sibyl.learning.anomaly_to_ticket import MtmAnomalySubscriber
        from sibyl.research.queue import ResearchQueue

        bus.subscribe_mtm(MtmAnomalySubscriber(queue=ResearchQueue()))
    except Exception:  # noqa: BLE001 — ResearchQueue/PG optional; ledger still flows
        logger.debug("MtmAnomalySubscriber not wired (PG unavailable?)", exc_info=True)
    return bus


async def _run(config_path: str, paper: bool, settlement_date: date) -> int:
    from sibyl.cli.factory import create_market_client
    from sibyl.config.loader import load_config
    from sibyl.learning.mtm_producer import build_mtm_settler, gather_settlement_prices

    config = load_config(config_path)
    client = create_market_client(config, exchange="ibkr", paper=paper)
    try:
        await client.connect()
        positions = await client.get_positions()
    except Exception:  # noqa: BLE001 — gateway down / no positions → quiet no-op
        logger.warning("MtM settle: IBKR unreachable or no positions; no-op", exc_info=True)
        return 0

    prices = await gather_settlement_prices(client, positions, settlement_date)
    settler = build_mtm_settler(_build_mtm_bus(), price_by_contract=prices)
    events = settler.settle(positions, settlement_date)
    logger.info(
        "MtM settle %s: marked %d futures contract(s) (%d settle prices available)",
        settlement_date,
        len(events),
        len(prices),
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--config", default="configs/paper_futures.toml", help="Trader config (for the client)."
    )
    p.add_argument(
        "--live", action="store_true", help="Use the live IBKR account (default: paper)."
    )
    p.add_argument("--date", default=None, help="Settlement date YYYY-MM-DD (default: today UTC).")
    args = p.parse_args(argv)
    settlement_date = date.fromisoformat(args.date) if args.date else datetime.now(UTC).date()
    return asyncio.run(_run(args.config, not args.live, settlement_date))


if __name__ == "__main__":
    raise SystemExit(main())
