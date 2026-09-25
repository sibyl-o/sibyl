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
    from sibyl.domains.shared.cohort_live_io import run_daemon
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
    scan_contracts, extract_features, close_live_io = _build_live_io()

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
    # Close the Kalshi client, then its loop, on the normal exit AND on SIGTERM (#2338).
    run_daemon(daemon, max_cycles=args.max_cycles, close=close_live_io)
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
    from collections import Counter

    log = logging.getLogger("nfl_cohort_shadow.io")

    try:
        from sibyl.db import get_db
        from sibyl.domains.nfl.features.extractor import NFLFeatureExtractor
        from sibyl.domains.nfl.market_scanner import NFLMarketScanner
        from sibyl.domains.nfl.season_week import Unresolved, resolve_season_week
        from sibyl.domains.nfl.teams import team_for_db
        from sibyl.domains.shared.cohort_live_io import PersistentLoop
        from sibyl.exchanges.kalshi.auth import KalshiAuth
        from sibyl.exchanges.kalshi.client import KalshiClient

        # Everything that can fail is built BEFORE anything that must be closed: the idle
        # branch below closes nothing, so a raise after the loop existed leaked it.
        db = get_db()
        extractor = NFLFeatureExtractor(db=db)
        # KalshiAuth.from_env() is the factory; KalshiClient takes the
        # auth instance + optional config (the daemon doesn't care
        # about config knobs — defaults suffice for the read-only scan).
        auth = KalshiAuth.from_env()
        client = KalshiClient(auth=auth)
        scanner = NFLMarketScanner(client=client)
        # ONE loop for the daemon's lifetime, built LAST: the client's pooled connections are
        # bound to the loop that opened them (asyncio.run per cycle broke every later cycle,
        # #2338). A raise before this point leaves at most a client that never connected.
        live = PersistentLoop(client)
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

        return _idle_scan, _idle_extract, lambda: None

    def _scan():  # type: ignore[no-untyped-def]
        # NFLMarketScanner.scan() is async — run it on the daemon's ONE
        # persistent loop (see PersistentLoop). The scanner returns a ScanSummary with
        # .markets (list[ScanResult]); each has a .parsed ContractMetadata whose game
        # fields live in ``.extra`` (home_team, away_team, season, game_date, is_home).
        # It carries NO week: that comes from the schedule.
        try:
            summary = live.run(scanner.scan(status="open"))
        except Exception:  # noqa: BLE001 — daemon.cycle() also catches, but log here for visibility
            log.exception("scan failed")
            return []

        # Read each game from the parser's ``extra`` exactly as NFLModel does (#2338):
        # ContractMetadata has no top-level home_team/away_team/season/week, so the old
        # getattr() read "" for every game and dropped them all. The week comes from the
        # schedule (resolve_season_week), never from a second derivation, and an unplaceable
        # game is SKIPPED and COUNTED, never guessed.
        rows: list[dict] = []
        skipped: Counter[str] = Counter()
        for m in summary.markets:
            parsed = getattr(m, "parsed", None)
            if parsed is None or parsed.contract_type != "moneyline":
                skipped["not_a_game"] += 1  # futures, season-long markets, parlays
                continue
            extra = parsed.extra
            is_home = extra.get("is_home")
            if not isinstance(is_home, bool):
                skipped["no_is_home"] += 1
                continue
            address = resolve_season_week(
                db,
                home_team=team_for_db(extra.get("home_team") or ""),
                away_team=team_for_db(extra.get("away_team") or ""),
                game_date=extra.get("game_date"),
            )
            if isinstance(address, Unresolved):
                skipped[f"unresolved:{address.value}"] += 1
                continue
            rows.append(
                {
                    "contract_id": getattr(m, "ticker", ""),
                    "home_team": address.home_team,
                    "away_team": address.away_team,
                    "season": address.season,
                    "week": address.week,
                    "is_home": is_home,
                    # Mid of yes_bid/yes_ask as the price; YES side default.
                    "price_cents": int(
                        (int(getattr(m, "yes_bid", 0)) + int(getattr(m, "yes_ask", 0))) // 2
                    ),
                    "side": "yes",
                    "edge_cents": 0,
                }
            )
        log.info(
            "nfl cohort scan: %d markets -> %d game rows; skipped %s",
            len(summary.markets),
            len(rows),
            dict(skipped),
        )
        return rows

    def _extract(home: str, away: str, season: int, week: int) -> dict[str, float]:
        result = extractor.extract(home, away, season, week)
        return dict(result)  # ensure plain dict[str, float]

    return _scan, _extract, live.close


if __name__ == "__main__":
    sys.exit(main())
