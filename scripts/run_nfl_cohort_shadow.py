"""CLI entry — load NFLCohortShadowDaemonConfig + run_forever.

Mirrors ``scripts/run_crypto_v17_cohort_shadow.py``. Owned by the
``sibyl-paper-nfl-cohort.service`` systemd unit. Bayesian loader class
is wired here (NFLBayesianExpert) so the daemon module stays
domain-agnostic.

Usage::

    python scripts/run_nfl_cohort_shadow.py --config /etc/sibyl/paper-nfl-cohort.toml

Idle on missing config — exits 0 with a logged message so the unit's
Restart=always doesn't burn restart credits while operator stages the
config file.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--config",
        type=Path,
        default=Path("configs/paper_nfl_cohort.toml"),
        help="Path to the cohort TOML config.",
    )
    p.add_argument(
        "--max-cycles",
        type=int,
        default=None,
        help="Bound run_forever to N cycles (testing only; production omits this).",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logger = logging.getLogger("nfl_cohort_shadow")
    args = _build_parser().parse_args(argv)

    if not args.config.is_file():
        logger.warning(
            "config %s not found — exit 0 to avoid burning Restart= credits "
            "while operator stages the file",
            args.config,
        )
        return 0

    from sibyl.domains.nfl.bayesian_expert import NFLBayesianExpert
    from sibyl.domains.nfl.cohort_shadow import NFLCohortShadowRunner
    from sibyl.domains.nfl.cohort_shadow_daemon import (
        NFLCohortShadowDaemon,
        NFLCohortShadowDaemonConfig,
    )

    try:
        config = NFLCohortShadowDaemonConfig.from_toml(args.config)
    except Exception:  # noqa: BLE001
        logger.exception("failed to load cohort config from %s", args.config)
        return 2

    # Build predictors first — fail-fast if a model artifact is missing
    # (operator runbook: run the trainer or seed_nfl_cohort.py first).
    try:
        predictors = NFLCohortShadowDaemon.build_predictors(
            config,
            bayesian_loader_cls=NFLBayesianExpert,
        )
    except FileNotFoundError as exc:
        logger.warning("daemon load deferred: %s", exc)
        return 0

    runner = NFLCohortShadowRunner(
        predictors=predictors,
        decisions_path=config.decisions_path,
    )

    # Wire the live scanner + extractor. Constructor signatures vary
    # by deploy — keeping them out of the daemon module means a Kalshi
    # client / DB-session change here doesn't ripple into unit tests.
    scan_contracts, extract_features = _build_live_io()

    daemon = NFLCohortShadowDaemon(
        runner=runner,
        scan_contracts=scan_contracts,
        extract_features=extract_features,
        base_signal=dict(config.base_signal),
        cycle_seconds=config.cycle_seconds,
    )

    logger.info(
        "nfl cohort daemon: starting with %d predictors, cycle_seconds=%d",
        len(runner.model_ids),
        config.cycle_seconds,
    )
    daemon.run_forever(max_cycles=args.max_cycles)
    return 0


def _build_live_io():  # type: ignore[no-untyped-def]
    """Construct live (scanner, extractor) callables for production.

    Operator runbook: the NFL scanner + extractor each need their own
    constructor args (Kalshi client, PG connection) that vary per
    deploy. This helper centralizes those calls so the daemon module
    stays free of network/DB imports.

    Stub fallback: when the upstream constructors raise (missing PG,
    missing Kalshi key), return no-op callables that log + return
    empty. The systemd unit's Restart=always then re-enters cycle()
    every cycle_seconds without restart-storming.
    """
    import logging

    log = logging.getLogger("nfl_cohort_shadow.io")

    try:
        from sibyl.db import get_db
        from sibyl.domains.nfl.features.extractor import NFLFeatureExtractor
        from sibyl.domains.nfl.market_scanner import NFLMarketScanner
        from sibyl.exchanges.kalshi.client import KalshiClient

        client = KalshiClient.from_env()
        scanner = NFLMarketScanner(client=client)
        extractor = NFLFeatureExtractor(db=get_db())
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "live IO unavailable (%s) — daemon will idle (empty contract list per cycle). "
            "Operator: ensure KALSHI_API_KEY + DB_* env vars are set in /etc/sibyl/env.",
            exc,
        )

        def _idle_scan():  # type: ignore[no-untyped-def]
            return []

        def _idle_extract(h: str, a: str, s: int, w: int) -> dict[str, float]:
            return {}

        return _idle_scan, _idle_extract

    def _scan():  # type: ignore[no-untyped-def]
        results = []
        for r in scanner.scan_today():
            results.append(
                {
                    "contract_id": getattr(r, "contract_id", ""),
                    "home_team": getattr(r, "home_team", ""),
                    "away_team": getattr(r, "away_team", ""),
                    "season": int(getattr(r, "season", 0)),
                    "week": int(getattr(r, "week", 0)),
                    "price_cents": int(getattr(r, "price_cents", 0)),
                    "side": getattr(r, "side", "yes"),
                    "edge_cents": int(getattr(r, "edge_cents", 0)),
                }
            )
        return results

    def _extract(home: str, away: str, season: int, week: int) -> dict[str, float]:
        result = extractor.extract(home, away, season, week)
        return dict(result)  # ensure plain dict[str, float]

    return _scan, _extract


if __name__ == "__main__":
    sys.exit(main())
