"""CLI entry — load NFLCohortShadowDaemonConfig + run_forever.

Mirrors ``scripts/run_crypto_v17_cohort_shadow.py``. Owned by the
``sibyl-paper-nfl-cohort.service`` systemd unit. Bayesian loader class
is wired here (NFLBayesianExpert) so the daemon module stays
domain-agnostic.

Usage::

    python scripts/run_nfl_cohort_shadow.py --config /etc/sibyl/paper-nfl-cohort.toml

Idle on missing config / missing models — the entrypoint stays ALIVE
(``load_cohort_until_ready`` sleeps + re-checks) instead of exiting 0.
The unit is ``Restart=always`` (postmortem 2026-05-13 §C3); a clean
exit-0 under ``=always`` restart-storms to start-limit-hit (the NFL
cohort flap, 2026-06-04), so we never exit on a staging gap — we idle
in place and self-heal when the operator stages the config / trains the
models.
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

    from sibyl.domains.nfl.bayesian_expert import NFLBayesianExpert
    from sibyl.domains.nfl.cohort_shadow import NFLCohortShadowRunner
    from sibyl.domains.nfl.cohort_shadow_daemon import (
        NFLCohortShadowDaemon,
        NFLCohortShadowDaemonConfig,
    )
    from sibyl.domains.shared.cohort_runner import load_cohort_until_ready

    def _attempt() -> tuple[NFLCohortShadowDaemonConfig, list] | None:
        # build_predictors() skips members whose model artifact is missing
        # (logs a warning) and returns the survivors, so one stale model_id
        # no longer aborts the whole cohort. Returns falsy → not ready
        # (idle); a malformed TOML raises → surfaces a real failure.
        cfg = NFLCohortShadowDaemonConfig.from_toml(args.config)
        preds = NFLCohortShadowDaemon.build_predictors(
            cfg,
            bayesian_loader_cls=NFLBayesianExpert,
        )
        return (cfg, preds) if preds else None

    # Idle in place (never exit-0) until config + ≥1 predictor are ready.
    # See module docstring: exit-0 under Restart=always restart-storms.
    config, predictors = load_cohort_until_ready(
        config_path=args.config,
        attempt=_attempt,
        log=logger,
    )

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
    import asyncio
    import logging

    log = logging.getLogger("nfl_cohort_shadow.io")

    try:
        from sibyl.db import get_db
        from sibyl.domains.nfl.features.extractor import NFLFeatureExtractor
        from sibyl.domains.nfl.market_scanner import NFLMarketScanner
        from sibyl.exchanges.kalshi.auth import KalshiAuth
        from sibyl.exchanges.kalshi.client import KalshiClient

        # KalshiAuth.from_env() is the factory; KalshiClient takes the
        # auth instance + optional config (the daemon doesn't care
        # about config knobs — defaults suffice for the read-only scan).
        auth = KalshiAuth.from_env()
        client = KalshiClient(auth=auth)
        scanner = NFLMarketScanner(client=client)
        extractor = NFLFeatureExtractor(db=get_db())
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "live IO unavailable (%s) — daemon will idle (empty contract list per cycle). "
            "Operator: ensure KALSHI_KEY_ID + KALSHI_PRIVATE_KEY + DB_* env vars are "
            "set in /etc/sibyl/env.",
            exc,
        )

        def _idle_scan():  # type: ignore[no-untyped-def]
            return []

        def _idle_extract(h: str, a: str, s: int, w: int) -> dict[str, float]:
            return {}

        return _idle_scan, _idle_extract

    def _scan():  # type: ignore[no-untyped-def]
        # NFLMarketScanner.scan() is async — wrap with asyncio.run for
        # the sync daemon loop. The scanner returns a ScanSummary with
        # .markets (list[ScanResult]); each has a .parsed
        # ContractMetadata sidecar with home_team / away_team / season /
        # week when the NFL parser recognized the ticker.
        try:
            summary = asyncio.run(scanner.scan(status="open"))
        except Exception:  # noqa: BLE001 — daemon.cycle() also catches, but log here for visibility
            log.exception("scan failed")
            return []

        rows: list[dict] = []
        for m in summary.markets:
            parsed = getattr(m, "parsed", None)
            if parsed is None:
                continue  # parser couldn't recognize this ticker at all
            home = getattr(parsed, "home_team", "") or ""
            away = getattr(parsed, "away_team", "") or ""
            season = int(getattr(parsed, "season", 0) or 0)
            week = int(getattr(parsed, "week", 0) or 0)
            # Skip futures + season-long markets (MVP, Super Bowl, AFC/NFC
            # winner, division champion, prepack parlays). The NFL parser
            # currently populates ContractMetadata with empty strings +
            # zeros for those tickers rather than returning None, so
            # filter here on the four game-level fields rather than
            # relying on parser-level None — observed on gmk 2026-05-18:
            # 231 KXNFLMVP-* rows landed in validator_decisions.jsonl
            # before this filter, all with home="" and season=0.
            if not home or not away or season == 0 or week == 0:
                continue
            rows.append(
                {
                    "contract_id": getattr(m, "ticker", ""),
                    "home_team": home,
                    "away_team": away,
                    "season": season,
                    "week": week,
                    # Mid of yes_bid/yes_ask as the price; YES side default.
                    "price_cents": int(
                        (int(getattr(m, "yes_bid", 0)) + int(getattr(m, "yes_ask", 0))) // 2
                    ),
                    "side": "yes",
                    "edge_cents": 0,
                }
            )
        return rows

    def _extract(home: str, away: str, season: int, week: int) -> dict[str, float]:
        result = extractor.extract(home, away, season, week)
        return dict(result)  # ensure plain dict[str, float]

    return _scan, _extract


if __name__ == "__main__":
    sys.exit(main())
