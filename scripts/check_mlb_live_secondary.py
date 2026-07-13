#!/usr/bin/env python3
"""ADR-025 §4 live-secondary validation check (MLB) — manual-run report.

Compares the promoted candidate's live Brier over its first N settled GAMES
against the incumbent's Brier over the preceding same-length window (tolerance
+0.01 — candidate may be at most 0.01 worse). Read-only; the verdict is
operator input, not an automatic demotion.

Two ledger hazards are filtered (see sibyl.autopilot.live_secondary):
  1. re-scoring — one game has dozens of correlated rows → collapse to one
     pre-game forecast per game;
  2. non-forecasts — rows "predicted" at/after game start (incl. a 2026-07-12
     backfill burst that re-scored already-SETTLED June/July markets) are
     dropped, since scoring a known outcome is lookahead.
The game start is parsed from the Kalshi ticker (ET). Both windows are anchored
on that game start, not settled_at (scrambled by backfill) or predicted_at
(a re-scan-cadence artifact). Dropped-row counts are reported.

Run on gmk (needs /etc/sibyl/env for PG):
    set -a; . /etc/sibyl/env; set +a
    uv run python scripts/check_mlb_live_secondary.py
    # explicit ids / knobs:
    uv run python scripts/check_mlb_live_secondary.py \
        --candidate mlb_20260712 --incumbent mlb_honest2_20260711 \
        --n-target 100 --tolerance 0.01 --json /tmp/adr025_check.json

Exit codes: 0 = PASS or INSUFFICIENT_N (report-only), 2 = REGRESSION.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from sibyl.autopilot.live_secondary import (  # noqa: E402
    DEFAULT_N_TARGET,
    DEFAULT_TOLERANCE,
    build_windows,
    evaluate_live_secondary,
    reduce_pregame_events,
)


def _open_db():
    """SibylDatabase.from_env() — the bare constructor defaults to an empty
    password and fails against gmk's Postgres (same footgun as
    scripts/backfill_settlement_event_orphans.py::_open_db)."""
    from sibyl.db import SibylDatabase

    return SibylDatabase.from_env()


def _resolve_one(db, domain: str, status: str, before_reg=None):
    """Resolve (model_id, version) for the newest registration of `status`,
    optionally registered before `before_reg`. Returns None if none."""
    if before_reg is None:
        return db.fetch_one_dict(
            "SELECT model_id, version FROM model_registry "
            "WHERE domain = %s AND status = %s "
            "ORDER BY registered_at DESC, model_id DESC LIMIT 1",
            (domain, status),
        )
    return db.fetch_one_dict(
        "SELECT model_id, version FROM model_registry "
        "WHERE domain = %s AND status = %s AND registered_at < %s "
        "ORDER BY registered_at DESC, model_id DESC LIMIT 1",
        (domain, status, before_reg),
    )


def _resolve_models(db, domain: str, candidate: str | None, incumbent: str | None):
    """Resolve (model_id, version) for both sides.

    Default candidate = newest registry 'production'. Default incumbent = the
    most recently REGISTERED 'deprecated' model registered before the
    candidate — the registry keeps no durable promotion audit, so this
    heuristic reconstructs "the model the promotion demoted". `updated_at` is
    NOT used: unrelated registry sweeps touch it (observed: mlb_v2 outranked
    the real incumbent mlb_honest2_20260711). Override either with --candidate
    / --incumbent. Versions are pinned so ledger rows from a same-model_id
    different-version (or an unrelated identity like mlb_v1) can't leak in.
    """
    if candidate is None:
        row = _resolve_one(db, domain, "production")
        if row is None:
            raise SystemExit(f"no production model in registry for domain={domain}")
        candidate, cand_ver = row["model_id"], int(row["version"])
    else:
        row = db.fetch_one_dict(
            "SELECT version FROM model_registry WHERE model_id = %s", (candidate,)
        )
        cand_ver = int(row["version"]) if row else 0

    # registered_at of the candidate, used to bound the incumbent search
    cand_reg = db.fetch_one_dict(
        "SELECT registered_at FROM model_registry WHERE model_id = %s", (candidate,)
    )
    before = cand_reg["registered_at"] if cand_reg else None

    if incumbent is None:
        row = _resolve_one(db, domain, "deprecated", before_reg=before)
        if row is None:
            raise SystemExit(
                f"no deprecated model registered before {candidate}; pass --incumbent explicitly"
            )
        incumbent, inc_ver = row["model_id"], int(row["version"])
        print(
            f"  note: incumbent auto-resolved to {incumbent} (most recent "
            "deprecated registration before the candidate; heuristic — "
            "override with --incumbent if wrong)"
        )
    else:
        row = db.fetch_one_dict(
            "SELECT version FROM model_registry WHERE model_id = %s", (incumbent,)
        )
        inc_ver = int(row["version"]) if row else 0

    return (candidate, cand_ver), (incumbent, inc_ver)


def _fetch_settled_rows(db, domain, model_id, version):
    """All settled, non-backtest ledger rows for a (model_id, version), as
    (event_ticker, predicted_prob, outcome, predicted_at) tuples. Bounded by a
    model's lifetime; the pure reduce_pregame_events collapses re-scores and
    drops non-forecasts."""
    rows = db.fetch_all_dicts(
        "SELECT event_ticker, predicted_prob AS p, outcome AS y, predicted_at "
        "FROM alpha_event_ledger "
        "WHERE domain = %s AND model_id = %s AND model_version = %s "
        "AND NOT is_backtest AND outcome IS NOT NULL AND settled_at IS NOT NULL "
        # deterministic order → reduce_pregame_events' tie-break on equal
        # predicted_at within a game is reproducible run-to-run
        "ORDER BY predicted_at ASC, contract_id ASC",
        (domain, model_id, version),
    )
    return [(r["event_ticker"], r["p"], r["y"], r["predicted_at"]) for r in rows]


def _fetch_windows(db, domain, candidate, incumbent, n_target):
    """Fetch + reduce both sides to pre-game, per-game forecasts, then window.

    Returns (cand_pairs, inc_pairs, boundary_game_start, cand_stats, inc_stats)
    where *_stats = (n_raw_rows, n_games, n_nonforecast_dropped,
    n_unparseable_dropped). The drop counts surface the lookahead
    contamination + any ticker-parse gaps to the operator.
    """
    cand_id, cand_ver = candidate
    inc_id, inc_ver = incumbent

    cand_raw = _fetch_settled_rows(db, domain, cand_id, cand_ver)
    inc_raw = _fetch_settled_rows(db, domain, inc_id, inc_ver)
    cand_events, cand_nf, cand_unp = reduce_pregame_events(cand_raw)
    inc_events, inc_nf, inc_unp = reduce_pregame_events(inc_raw)

    cand_pairs, inc_pairs = build_windows(cand_events, inc_events, n_target)
    boundary = cand_events[0].game_start if cand_events else None
    cand_stats = (len(cand_raw), len(cand_events), cand_nf, cand_unp)
    inc_stats = (len(inc_raw), len(inc_events), inc_nf, inc_unp)
    return cand_pairs, inc_pairs, boundary, cand_stats, inc_stats


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--domain", default="mlb")
    ap.add_argument("--candidate", default=None, help="default: registry production")
    ap.add_argument("--incumbent", default=None, help="default: most recently deprecated")
    ap.add_argument("--n-target", type=int, default=DEFAULT_N_TARGET)
    ap.add_argument("--tolerance", type=float, default=DEFAULT_TOLERANCE)
    ap.add_argument("--json", default=None, help="also write the verdict JSON here")
    args = ap.parse_args()

    db = _open_db()
    candidate, incumbent = _resolve_models(db, args.domain, args.candidate, args.incumbent)
    cand, inc, boundary, cand_stats, inc_stats = _fetch_windows(
        db, args.domain, candidate, incumbent, args.n_target
    )
    verdict = evaluate_live_secondary(cand, inc, n_target=args.n_target, tolerance=args.tolerance)

    cand_id, cand_ver = candidate
    inc_id, inc_ver = incumbent
    c_rows, c_games, c_nf, c_unp = cand_stats
    i_rows, i_games, i_nf, i_unp = inc_stats
    print(f"ADR-025 live-secondary check — domain={args.domain}")
    print(
        f"  candidate: {cand_id} v{cand_ver} — {c_games} pre-game forecast GAMES "
        f"(from {c_rows} settled rows; dropped {c_nf} non-forecast "
        f"[in-play/post-settle], {c_unp} unparseable-ticker)"
    )
    print(
        f"  incumbent: {inc_id} v{inc_ver} — {i_games} pre-game forecast GAMES "
        f"(from {i_rows} settled rows; dropped {i_nf} non-forecast, "
        f"{i_unp} unparseable-ticker)"
    )
    print(f"  boundary (candidate's first live game start, UTC): {boundary}")
    print(f"  compared over {verdict.n_compared} games (Brier per game, pre-game only)")
    print(
        "  note: candidate & incumbent windows are DIFFERENT game sets (first-N vs "
        "preceding-N across the handover) — delta reflects skill + market drift"
    )
    if c_nf or i_nf:
        print(
            f"  ⚠ {c_nf + i_nf} ledger rows were non-forecasts (predicted at/after "
            "game start — a paper-trader backfill re-scored already-settled markets); "
            "excluded so they can't corrupt Brier. Worth a data-quality look."
        )
    print(f"  VERDICT: {verdict.verdict}")
    print(f"  {verdict.reason}")

    if args.json:
        payload = verdict.to_dict() | {
            "domain": args.domain,
            "candidate": cand_id,
            "candidate_version": cand_ver,
            "incumbent": inc_id,
            "incumbent_version": inc_ver,
            "candidate_rows_settled": c_rows,
            "candidate_games_pregame": c_games,
            "candidate_nonforecast_dropped": c_nf,
            "candidate_unparseable_dropped": c_unp,
            "incumbent_rows_settled": i_rows,
            "incumbent_games_pregame": i_games,
            "incumbent_nonforecast_dropped": i_nf,
            "incumbent_unparseable_dropped": i_unp,
            "unit": "game",
            "boundary_game_start_utc": str(boundary) if boundary else None,
        }
        Path(args.json).write_text(json.dumps(payload, indent=2) + "\n")
        print(f"  json → {args.json}")

    return 2 if verdict.verdict == "REGRESSION" else 0


if __name__ == "__main__":
    raise SystemExit(main())
