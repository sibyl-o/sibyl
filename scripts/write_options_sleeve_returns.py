#!/usr/bin/env python3
"""Oneshot: options trade log → per-strategy sleeve NAV → returns → tournament + scoreboard.

Phase 0 of the fast-domain flywheel (see docs/superpowers/specs/
2026-07-04-flywheel-fast-domain-design.md). SOLE WRITER of the sleeve
checkpoints. Per-sleeve fail-soft: an unmarkable sleeve WITHHOLDS today's point
(never fabricates a mark — ADR-021) but keeps its replayed checkpoint. Exit 0
unless the trade log itself is unreadable.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.research.strategy_tournament import StrategyTournament, global_deflated_sharpe
from sibyl.research.tournament import default_state_path
from sibyl.trading.sleeves.options_sleeve import (
    OptionsSleeveLedger,
    SleeveMarkUnavailable,
    SleeveState,
    load_states,
    load_trade_log,
    mark_sleeve,
    save_state,
)
from sibyl.trading.sleeves.returns_writer import append_nav_point, write_returns_jsonl
from sibyl.trading.sleeves.scoring import persist_sleeve_point, score_sleeve

logger = logging.getLogger("options_sleeves")

DEFAULT_TRADE_LOG = "data/options_trades.jsonl"
DEFAULT_SLEEVES_DIR = "data/sleeves"
DEFAULT_OUT_DIR = "data/research/options_sleeve_returns"
DEFAULT_STATE_PATH = str(default_state_path("options"))


async def run_once(
    *,
    trade_log: Path,
    sleeves_dir: Path,
    out_dir: Path,
    state_path: str,
    as_of: str,
    snapshot_fn,
    db: Any,
    pre_registered: list[str] | None = None,
    family_size: int | None = None,
    data_root: Path = Path("data"),
) -> dict[str, Any]:
    """One full pass; returns a summary dict (tested directly, ports injected)."""
    ledger = OptionsSleeveLedger(load_states(sleeves_dir))
    states = ledger.replay(load_trade_log(trade_log))
    # Phase-4 pre-registration: every ACTIVE manifest arm is a live hypothesis
    # from day one — an untraded arm still accrues a (flat) NAV series, and the
    # PSR family below covers the PRE-REGISTERED family, not just traded arms.
    for name in pre_registered or []:
        states.setdefault(name, SleeveState(strategy=name))
    tournament = StrategyTournament(domain="options", state_path=state_path)
    processed: list[str] = []
    withheld: list[str] = []
    scored: list[tuple[str, str]] = []  # (strategy, returns_path)
    for strategy in sorted(states):
        state = states[strategy]
        try:
            nav = await mark_sleeve(state, snapshot_fn, as_of=as_of)
        except SleeveMarkUnavailable as exc:
            logger.warning("sleeve %s: unmarkable (%s) — point WITHHELD today", strategy, exc)
            save_state(state, sleeves_dir)  # replay survives; the POINT is withheld
            withheld.append(strategy)
            continue
        except Exception:  # noqa: BLE001 — per-sleeve fail-soft: a mark error must not kill other sleeves
            logger.warning("sleeve %s: mark FAILED — point WITHHELD today", strategy, exc_info=True)
            save_state(state, sleeves_dir)
            withheld.append(strategy)
            continue
        save_state(state, sleeves_dir)
        hist = sleeves_dir / f"history_{strategy}.jsonl"
        append_nav_point(hist, as_of, nav)
        rp = out_dir / f"ocaml_{strategy}.jsonl"
        n = write_returns_jsonl(hist, rp)
        processed.append(strategy)
        if n > 0:
            scored.append((strategy, str(rp)))
    # The hypothesis family is EVERY sleeve in the ledger, not just the ones that
    # scored today — a mark failure/withhold must shrink the family, and thus the
    # multiple-testing penalty, for NOTHING (PSR integrity: today's marking
    # failures must not make tomorrow's surviving sleeve look more significant).
    # `family_size` (the DOMAIN-scoped ACTIVE manifest family — includes the
    # Python vrp_harvest_paper arm competing in the SAME options tournament)
    # can only RAISE the deflation, never lower it below the observed sleeve
    # count — conservative direction.
    n_trials = max(1, len(states), family_size or 0)
    points_written = 0
    for strategy, returns_path in scored:
        rr = score_sleeve(
            tournament, strategy=strategy, returns_path=returns_path, as_of=as_of, n_trials=n_trials
        )
        if rr is None or db is None:
            continue
        # Phase-5 W1-B: GLOBAL-counter DSR beside the family-deflated PSR.
        # global_deflated_sharpe is fail-soft (None on any failure) by contract.
        dsr = global_deflated_sharpe(returns_path=returns_path, db=db)
        anchor = datetime.fromisoformat(as_of).replace(tzinfo=UTC)
        if persist_sleeve_point(
            db,
            strategy=strategy,
            round_result=rr,
            window_anchor=anchor,
            n_observations=rr.n_observations,
            dsr=dsr,
            data_root=data_root,
        ):
            points_written += 1
    tournament.compute_leaderboard()
    return {
        "sleeves_processed": processed,
        "sleeves_withheld": withheld,
        "rounds_scored": len(scored),
        "points_written": points_written,
    }


def _real_ports(no_db: bool, no_mark: bool):
    """Wire production snapshot_fn + db (import here: keep run_once test-pure).

    DB acquisition uses ``get_db()`` (the ``from_env()``-configured shared
    singleton), NOT a bare ``SibylDatabase()`` — the latter defaults to
    host=localhost/password="" (db.py:97-101), which is refused on gmk
    (``DB_HOST=127.0.0.1`` + a real password) and silently produces "no
    password supplied" against production Postgres. Same footgun documented
    at ``scripts/backfill_settlement_event_orphans.py::_open_db``,
    ``src/sibyl/push/device_store.py::DeviceStore.__init__``, and the
    ``festina/shadow-pnl`` portal route's 2026-06-03 fix; mirrors the sibling
    scoreboard-tap writer's own acquisition (``csp_executor/measurement.py``).
    """
    if no_mark:

        async def _no_quotes(symbols):  # saved-mark fallback only
            return {}

        snapshot_fn = _no_quotes
    else:
        from sibyl.exchanges.alpaca.auth import AlpacaAuth
        from sibyl.exchanges.alpaca.client import AlpacaClient

        client = AlpacaClient(auth=AlpacaAuth.from_env())  # options_proxy.py:108 pattern
        snapshot_fn = client.get_options_snapshot
    db = None
    if not no_db:
        try:
            from sibyl.db import get_db

            db = get_db()
        except Exception:  # noqa: BLE001 — scoreboard tap is fail-soft off the hot path
            logger.warning("options sleeves: DB unavailable — scoreboard points skipped")
    return snapshot_fn, db


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--trade-log", default=DEFAULT_TRADE_LOG)
    p.add_argument("--sleeves-dir", default=DEFAULT_SLEEVES_DIR)
    p.add_argument("--out-dir", default=DEFAULT_OUT_DIR)
    p.add_argument("--state-path", default=DEFAULT_STATE_PATH)
    p.add_argument("--as-of", default=datetime.now(UTC).date().isoformat())
    p.add_argument("--no-db", action="store_true", help="skip scoreboard persistence")
    p.add_argument("--no-mark", action="store_true", help="saved-mark fallback only (no API)")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    pre_registered: list[str] = []
    family: int | None = None
    try:
        from sibyl.trading.sleeves.manifest import family_size, get_active, load_manifest

        rows = load_manifest()
        pre_registered = [r.name for r in get_active(rows, runner="ocaml", domain="options")]
        # DOMAIN-scoped PSR family: every ACTIVE options hypothesis (OCaml arms
        # + the Python vrp_harvest_paper tap — same tournament, same selection set).
        family = family_size(rows, domain="options")
    except Exception:  # noqa: BLE001 — measurement oneshot is fail-soft off the hot path
        logger.warning(
            "strategy manifest unreadable — sleeve family falls back to traded sleeves",
            exc_info=True,
        )
    snapshot_fn, db = _real_ports(args.no_db, args.no_mark)
    summary = asyncio.run(
        run_once(
            trade_log=Path(args.trade_log),
            sleeves_dir=Path(args.sleeves_dir),
            out_dir=Path(args.out_dir),
            state_path=args.state_path,
            as_of=args.as_of,
            snapshot_fn=snapshot_fn,
            db=db,
            pre_registered=pre_registered,
            family_size=family,
        )
    )
    logger.info("options sleeves: %s", summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
