"""CLI entry — load MLBCohortShadowDaemonConfig + run_forever.

Mirrors ``scripts/run_nfl_cohort_shadow.py``. Owned by the
``sibyl-paper-mlb-cohort.service`` systemd unit. MLBBayesianExpert
loader is wired here so the daemon module stays domain-agnostic.

Live IO assembles a per-game dict + a Kalshi-side per-contract scan;
both stubbed to idle when env / data isn't available so the systemd
unit's Restart=always doesn't burn restart credits.

Usage::

    python scripts/run_mlb_cohort_shadow.py --config /etc/sibyl/paper-mlb-cohort.toml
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
        default=Path("configs/paper_mlb_cohort.toml"),
        help="Path to the cohort TOML config.",
    )
    p.add_argument(
        "--max-cycles",
        type=int,
        default=None,
        help="Bound run_forever to N cycles (testing only).",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logger = logging.getLogger("mlb_cohort_shadow")
    args = _build_parser().parse_args(argv)

    from sibyl.domains.mlb.bayesian_expert import MLBBayesianExpert
    from sibyl.domains.mlb.cohort_shadow import MLBCohortShadowRunner
    from sibyl.domains.mlb.cohort_shadow_daemon import (
        MLBCohortShadowDaemon,
        MLBCohortShadowDaemonConfig,
    )
    from sibyl.domains.shared.cohort_runner import load_cohort_until_ready

    def _attempt() -> tuple[MLBCohortShadowDaemonConfig, list] | None:
        cfg = MLBCohortShadowDaemonConfig.from_toml(args.config)
        try:
            preds = MLBCohortShadowDaemon.build_predictors(
                cfg,
                bayesian_loader_cls=MLBBayesianExpert,
            )
        except FileNotFoundError as exc:
            # Model artifact not staged yet → not ready (idle, don't exit-0).
            logger.warning("cohort model artifact missing: %s", exc)
            return None
        return (cfg, preds) if preds else None

    # Idle in place (never exit-0) until config + predictors are ready —
    # exit-0 under Restart=always restart-storms (NFL cohort flap 2026-06-04,
    # postmortem 2026-05-13 §C3).
    config, predictors = load_cohort_until_ready(
        config_path=args.config,
        attempt=_attempt,
        log=logger,
    )

    runner = MLBCohortShadowRunner(
        predictors=predictors,
        decisions_path=config.decisions_path,
    )

    scan_contracts, extract_features = _build_live_io()

    daemon = MLBCohortShadowDaemon(
        runner=runner,
        scan_contracts=scan_contracts,
        extract_features=extract_features,
        base_signal=dict(config.base_signal),
        cycle_seconds=config.cycle_seconds,
    )

    logger.info(
        "mlb cohort daemon: starting with %d predictors, cycle_seconds=%d",
        len(runner.model_ids),
        config.cycle_seconds,
    )
    daemon.run_forever(max_cycles=args.max_cycles)
    return 0


def _build_live_io():  # type: ignore[no-untyped-def]
    """Construct live (scanner, extractor) callables for MLB.

    Stub fallback: when upstream constructors raise (missing PG,
    missing Kalshi key), return no-op callables that log + return
    empty. Restart=always then re-enters cycle() every cycle_seconds
    without restart-storming.
    """
    import logging
    from typing import cast

    log = logging.getLogger("mlb_cohort_shadow.io")

    try:
        from sibyl.domains.mlb.market_scanner import MLBMarketScanner
        from sibyl.domains.mlb.model import MLBPredictionModel
        from sibyl.domains.mlb.plugin import MLBDomainPlugin
        from sibyl.exchanges.kalshi.auth import KalshiAuth
        from sibyl.exchanges.kalshi.client import KalshiClient

        auth = KalshiAuth.from_env()
        client = KalshiClient(auth=auth)
        scanner = MLBMarketScanner(client=client)
        plugin = MLBDomainPlugin()
        feature_model = cast(MLBPredictionModel, plugin.get_model())
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "live IO unavailable (%s) — mlb cohort daemon will idle. "
            "Operator: ensure KALSHI_KEY_ID + KALSHI_PRIVATE_KEY + DB_* are "
            "set in /etc/sibyl/env.",
            exc,
        )

        def _idle_scan():  # type: ignore[no-untyped-def]
            return []

        def _idle_extract(game: dict) -> dict[str, float]:
            return {}

        return _idle_scan, _idle_extract

    import asyncio

    def _scan():  # type: ignore[no-untyped-def]
        try:
            summary = asyncio.run(scanner.scan(status="open"))
        except Exception:  # noqa: BLE001
            log.exception("mlb scan failed")
            return []
        rows: list[dict] = []
        for m in summary.markets:
            parsed = getattr(m, "parsed", None)
            if parsed is None or parsed.contract_type != "win":
                continue
            game = dict(parsed.extra)
            if not all(game.get(key) for key in ("home_team", "away_team", "season", "game_date")):
                continue
            if not isinstance(game.get("is_home"), bool):
                continue
            game["contract_id"] = parsed.raw_id
            rows.append(
                {
                    "contract_id": getattr(m, "ticker", ""),
                    "game": game,
                    "is_home": game["is_home"],
                    "price_cents": int(
                        (int(getattr(m, "yes_bid", 0)) + int(getattr(m, "yes_ask", 0))) // 2
                    ),
                    "side": "yes",
                    "edge_cents": 0,
                }
            )
        return rows

    def _extract(game: dict) -> dict[str, float]:
        metadata = plugin.get_parser().parse(game["contract_id"])
        if metadata is None:
            raise ValueError("unrecognized mlb cohort contract")
        context = plugin.get_prediction_context(metadata)
        games_df = context.get("games_df")
        if games_df is None or games_df.empty:
            raise ValueError("mlb cohort has no game history")
        # Reuse serve-time augmentation and feature arguments, including
        # starter IDs and point-in-time boxscores, without loading model weights.
        game = dict(game)
        feature_model._augment_game_from_games_df(game, games_df)
        result = feature_model._extract_features(game, context)
        return {k: float(v) if v is not None else float("nan") for k, v in result.items()}

    return _scan, _extract


if __name__ == "__main__":
    sys.exit(main())
