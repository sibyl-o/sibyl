"""Daily reconciliation runner: per-paper-trader checkpoint vs exchange state.

Iterates a list of (config, exchange) pairs and runs DailyReconciler
for each. Exits non-zero if any reconciliation reports a mismatch — so
systemd flags the run as failed and the dashboard alerts pane surfaces
it. Each per-domain report is written to data/reconciliation/<date>.json
(latest run wins; multi-domain reports collide on date — acceptable
because we only reconcile the production-live paths).

Wired via deploy/systemd/sibyl-daily-reconciler.{service,timer} at
17:00 UTC daily. Add more domains here as they go live.

Usage::

    cd /home/sibyl/sibyl
    set -a && . .env && set +a
    uv run python scripts/daily_reconcile.py [--config CONFIG] [--domain DOMAIN]

With no flags, reconciles the default production-live set
(equities-Alpaca for Festina). With --config + --domain, reconciles
that single (config, domain) pair.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReconcileTarget:
    name: str
    config_path: str
    domain: str


# Default set: production-live paths only. Pure-simulation paper traders
# (where the "exchange" is just a PaperMarketClient) reconcile to themselves
# and don't need a daily check. Add an entry here when a domain goes live.
DEFAULT_TARGETS: tuple[ReconcileTarget, ...] = (
    ReconcileTarget(
        name="equities_alpaca",
        config_path="/etc/sibyl/paper_equities.toml",
        domain="equities",
    ),
)


async def reconcile_one(target: ReconcileTarget) -> tuple[str, bool, str]:
    """Run one reconciliation; return (name, clean, summary)."""
    from sibyl.cli.factory import create_market_client
    from sibyl.config.loader import load_config
    from sibyl.monitoring.reconciliation_report import DailyReconciler

    if not Path(target.config_path).exists():
        return (target.name, False, f"config not found: {target.config_path}")

    config = load_config(target.config_path)
    # We only need the client, not a full LiveTrader. Pull exchange from
    # config; default to "alpaca" for equities, "kalshi" for prediction
    # markets — but the config's [trader].exchange field always wins when
    # set.
    exchange = getattr(config.trader, "exchange", None) or (
        "alpaca" if target.domain == "equities" else "kalshi"
    )
    paper = config.trader.mode != "live"
    client = create_market_client(config, exchange=exchange, paper=paper)

    checkpoint_path = config.trader.checkpoint_path or f"data/paper_{target.domain}_state.json"

    reconciler = DailyReconciler(
        client=client,
        checkpoint_path=checkpoint_path,
        output_dir=f"data/reconciliation/{target.name}",
    )
    try:
        report = await reconciler.run()
    finally:
        # Always close the client to release sockets / DB connections
        close = getattr(client, "close", None)
        if close is not None:
            try:
                if asyncio.iscoroutinefunction(close):
                    await close()
                else:
                    close()
            except Exception:  # noqa: BLE001
                logger.debug("client.close() failed", exc_info=True)

    summary = (
        f"{target.name}: clean={report.clean} "
        f"pos_mismatches={len(report.position_mismatches)} "
        f"balance_diff_cents={report.balance_diff_cents}"
    )
    return (target.name, report.clean, summary)


async def reconcile_all(targets: tuple[ReconcileTarget, ...]) -> int:
    """Run all reconciliations; return number of mismatches."""
    n_mismatches = 0
    for target in targets:
        try:
            name, clean, summary = await reconcile_one(target)
            level = logger.info if clean else logger.warning
            level("Reconciled %s", summary)
            if not clean:
                n_mismatches += 1
        except Exception:  # noqa: BLE001 — never let one failure abort the rest
            logger.exception("Reconciliation failed for %s", target.name)
            n_mismatches += 1
    return n_mismatches


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument(
        "--config",
        type=str,
        help="Single config to reconcile (use with --domain). Skips DEFAULT_TARGETS.",
    )
    p.add_argument(
        "--domain",
        type=str,
        help="Domain for the single --config reconciliation.",
    )
    args = p.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    if args.config and args.domain:
        targets: tuple[ReconcileTarget, ...] = (
            ReconcileTarget(
                name=f"{args.domain}_custom", config_path=args.config, domain=args.domain
            ),
        )
    elif args.config or args.domain:
        logger.error("--config and --domain must be used together (or neither)")
        return 2
    else:
        targets = DEFAULT_TARGETS

    if not targets:
        logger.info("No reconciliation targets configured — exiting")
        return 0

    n_mismatches = asyncio.run(reconcile_all(targets))
    if n_mismatches:
        logger.warning("Reconciliation: %d/%d mismatches", n_mismatches, len(targets))
        return 1
    logger.info("All %d reconciliations clean", len(targets))
    return 0


if __name__ == "__main__":
    sys.exit(main())
