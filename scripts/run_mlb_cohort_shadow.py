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
    from sibyl.domains.shared.cohort_live_io import run_daemon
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

    scan_contracts, extract_features, close_live_io = _build_live_io()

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
    # Close the Kalshi client, then its loop, on the normal exit AND on SIGTERM (#2338).
    run_daemon(daemon, max_cycles=args.max_cycles, close=close_live_io)
    return 0


def _build_live_io():  # type: ignore[no-untyped-def]
    """Construct live (scanner, extractor) callables for MLB.

    Stub fallback: when upstream constructors raise (missing PG,
    missing Kalshi key), return no-op callables that log + return
    empty. Restart=always then re-enters cycle() every cycle_seconds
    without restart-storming.
    """
    import logging
    from collections import Counter

    log = logging.getLogger("mlb_cohort_shadow.io")

    try:
        from sibyl.db import get_db
        from sibyl.domains.mlb.features.extractor import MLBFeatureExtractor
        from sibyl.domains.mlb.market_scanner import MLBMarketScanner
        from sibyl.domains.shared.cohort_live_io import PersistentLoop
        from sibyl.exchanges.kalshi.auth import KalshiAuth
        from sibyl.exchanges.kalshi.client import KalshiClient

        # Everything that can fail is built BEFORE anything that must be closed: the idle
        # branch below closes nothing, so a raise after the loop existed leaked it.
        extractor = MLBFeatureExtractor(db=get_db())
        auth = KalshiAuth.from_env()
        client = KalshiClient(auth=auth)
        scanner = MLBMarketScanner(client=client)
        # ONE loop for the daemon's lifetime, built LAST: the client's pooled connections are
        # bound to the loop that opened them (asyncio.run per cycle broke every later cycle,
        # #2338). A raise before this point leaves at most a client that never connected.
        live = PersistentLoop(client)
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

        return _idle_scan, _idle_extract, lambda: None

    def _scan():  # type: ignore[no-untyped-def]
        try:
            summary = live.run(scanner.scan(status="open"))
        except Exception:  # noqa: BLE001
            log.exception("mlb scan failed")
            return []
        # Read each game from the parser's ``extra`` exactly as MLBModel does (#2338):
        # ContractMetadata has no top-level home_team/away_team/game_date/season, so the old
        # getattr() read "" for every game and dropped them all.
        rows: list[dict] = []
        skipped: Counter[str] = Counter()
        for m in summary.markets:
            parsed = getattr(m, "parsed", None)
            if parsed is None or parsed.contract_type != "win":
                skipped["not_a_game"] += 1  # futures and season-long markets
                continue
            extra = parsed.extra
            game = {
                "home_team": extra.get("home_team") or "",
                "away_team": extra.get("away_team") or "",
                "game_date": extra.get("game_date") or "",
                "season": int(extra.get("season") or 0),
            }
            if not game["home_team"] or not game["away_team"] or game["season"] == 0:
                skipped["no_matchup"] += 1
                continue
            rows.append(
                {
                    "contract_id": getattr(m, "ticker", ""),
                    "game": game,
                    # carried for #2315, which flips MLBModel and this cohort TOGETHER; the
                    # MLB daemon deliberately does not orient on it until then
                    "is_home": extra.get("is_home"),
                    "price_cents": int(
                        (int(getattr(m, "yes_bid", 0)) + int(getattr(m, "yes_ask", 0))) // 2
                    ),
                    "side": "yes",
                    "edge_cents": 0,
                }
            )
        log.info(
            "mlb cohort scan: %d markets -> %d game rows; skipped %s",
            len(summary.markets),
            len(rows),
            dict(skipped),
        )
        return rows

    def _extract(game: dict) -> dict[str, float]:
        try:
            result = extractor.extract(game)
        except Exception:  # noqa: BLE001
            log.debug("mlb extract failed", exc_info=True)
            return {}
        # Drop None values; daemon expects dict[str, float]
        return {k: float(v) for k, v in result.items() if v is not None}

    return _scan, _extract, live.close


if __name__ == "__main__":
    sys.exit(main())
