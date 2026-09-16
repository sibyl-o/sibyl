"""CLI entry for NHL cohort shadow daemon. Mirrors MLB pattern."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config", type=Path, default=Path("configs/paper_nhl_cohort.toml"))
    p.add_argument("--max-cycles", type=int, default=None)
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    logger = logging.getLogger("nhl_cohort_shadow")
    args = _build_parser().parse_args(argv)

    from sibyl.domains.nhl.bayesian_expert import NHLBayesianExpert
    from sibyl.domains.nhl.cohort_shadow import NHLCohortShadowRunner
    from sibyl.domains.nhl.cohort_shadow_daemon import (
        NHLCohortShadowDaemon,
        NHLCohortShadowDaemonConfig,
    )
    from sibyl.domains.shared.cohort_runner import load_cohort_until_ready

    def _attempt() -> tuple[NHLCohortShadowDaemonConfig, list] | None:
        cfg = NHLCohortShadowDaemonConfig.from_toml(args.config)
        try:
            preds = NHLCohortShadowDaemon.build_predictors(
                cfg, bayesian_loader_cls=NHLBayesianExpert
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

    runner = NHLCohortShadowRunner(predictors=predictors, decisions_path=config.decisions_path)
    scan_contracts, extract_features = _build_live_io()
    daemon = NHLCohortShadowDaemon(
        runner=runner,
        scan_contracts=scan_contracts,
        extract_features=extract_features,
        base_signal=dict(config.base_signal),
        cycle_seconds=config.cycle_seconds,
    )
    logger.info(
        "nhl cohort daemon: starting with %d predictors, cycle_seconds=%d",
        len(runner.model_ids),
        config.cycle_seconds,
    )
    daemon.run_forever(max_cycles=args.max_cycles)
    return 0


def _build_live_io():  # type: ignore[no-untyped-def]
    import logging
    from typing import cast

    log = logging.getLogger("nhl_cohort_shadow.io")

    try:
        from sibyl.domains.nhl.market_scanner import NHLMarketScanner
        from sibyl.domains.nhl.model import NHLPredictionModel
        from sibyl.domains.nhl.plugin import NHLDomainPlugin
        from sibyl.exchanges.kalshi.auth import KalshiAuth
        from sibyl.exchanges.kalshi.client import KalshiClient

        auth = KalshiAuth.from_env()
        client = KalshiClient(auth=auth)
        scanner = NHLMarketScanner(client=client)
        plugin = NHLDomainPlugin()
        feature_model = cast(NHLPredictionModel, plugin.get_model())
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "live IO unavailable (%s) — nhl cohort daemon will idle. "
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
            log.exception("nhl scan failed")
            return []
        rows: list[dict] = []
        for m in summary.markets:
            parsed = getattr(m, "parsed", None)
            if parsed is None or parsed.contract_type != "moneyline":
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
            raise ValueError("unrecognized nhl cohort contract")
        context = plugin.get_prediction_context(metadata)
        games_df = context.get("games_df")
        if games_df is None or games_df.empty:
            raise ValueError("nhl cohort has no game history")
        result = feature_model._extract_features(game, context)
        return {k: float(v) if v is not None else float("nan") for k, v in result.items()}

    return _scan, _extract


if __name__ == "__main__":
    sys.exit(main())
