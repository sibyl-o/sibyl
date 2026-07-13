#!/usr/bin/env python3
"""ADR-025 §4 live-secondary validation check (MLB) — manual-run report.

Compares the promoted candidate's live Brier over its first N settled GAMES
against the incumbent's Brier over the preceding same-length window (tolerance
+0.01 — candidate may be at most 0.01 worse). Read-only; the verdict is
operator input, not an automatic demotion.

"Game", not "row": the MLB paper trader re-scores each contract every cycle,
so the ledger holds many correlated rows per event (dozens for one game). This
check collapses to ONE representative row per game (the final prediction before
settlement) so n reflects the ADR's "~12-15/day settled" games, not the raw
re-prediction count. Both windows are anchored on prediction time (a clean
production handover makes predicted_at contemporaneous; settled_at is scrambled
by backfill bursts).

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
    evaluate_live_secondary,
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


# One representative row per GAME. The MLB paper trader re-scores each contract
# every cycle, so the ledger holds many correlated rows per event (e.g. 42 rows
# for one game); scoring per-row would (a) inflate n far past the ADR's
# "~12-15/day settled" games and (b) weight games by how often they were
# re-predicted. DISTINCT ON collapses to the LAST prediction per event (the
# model's final committed forecast before settlement). Deterministic
# tiebreakers make the window reproducible across runs.
_PER_EVENT_CTE = """
    SELECT DISTINCT ON (COALESCE(event_ticker, contract_id))
        COALESCE(event_ticker, contract_id) AS evt,
        predicted_prob AS p, outcome AS y, predicted_at
    FROM alpha_event_ledger
    WHERE domain = %s AND model_id = %s AND model_version = %s AND NOT is_backtest
        AND outcome IS NOT NULL AND settled_at IS NOT NULL
        {extra}
    ORDER BY COALESCE(event_ticker, contract_id), predicted_at DESC, contract_id DESC
"""


def _raw_row_count(db, domain, model_id, version, extra_sql="", extra_params=()):
    row = db.fetch_one_dict(
        "SELECT COUNT(*) AS n FROM alpha_event_ledger "
        "WHERE domain = %s AND model_id = %s AND model_version = %s AND NOT is_backtest "
        "AND outcome IS NOT NULL AND settled_at IS NOT NULL " + extra_sql,
        (domain, model_id, version, *extra_params),
    )
    return int(row["n"]) if row else 0


def _fetch_windows(db, domain, candidate, incumbent, n_target):
    """Both windows are ONE representative row per game, anchored on
    prediction time (a clean production handover — the incumbent stops
    predicting when deprecated, the candidate starts when promoted — so
    predicted_at gives adjacent, contemporaneous windows; settled_at would be
    scrambled by backfill bursts).

    Candidate: its first n_target games by predicted_at (the games it called
    first that have since settled). Incumbent: its last n_target games
    predicted before the candidate's first prediction. Returns
    (cand_pairs, inc_pairs, boundary, cand_raw_rows, inc_raw_rows).
    """
    cand_id, cand_ver = candidate
    inc_id, inc_ver = incumbent

    boundary_row = db.fetch_one_dict(
        "SELECT MIN(predicted_at) AS first_pred FROM alpha_event_ledger "
        "WHERE domain = %s AND model_id = %s AND model_version = %s AND NOT is_backtest",
        (domain, cand_id, cand_ver),
    )
    boundary = boundary_row["first_pred"] if boundary_row else None
    if boundary is None:
        return [], [], None, 0, 0

    cand_rows = db.fetch_all_dicts(
        f"WITH per_event AS ({_PER_EVENT_CTE.format(extra='')}) "
        "SELECT p, y FROM per_event ORDER BY predicted_at ASC, evt ASC LIMIT %s",
        (domain, cand_id, cand_ver, n_target),
    )
    inc_rows = db.fetch_all_dicts(
        f"WITH per_event AS ({_PER_EVENT_CTE.format(extra='AND predicted_at < %s')}) "
        "SELECT p, y FROM per_event ORDER BY predicted_at DESC, evt DESC LIMIT %s",
        (domain, inc_id, inc_ver, boundary, n_target),
    )
    inc_rows.reverse()  # back to chronological

    cand_raw = _raw_row_count(db, domain, cand_id, cand_ver)
    inc_raw = _raw_row_count(db, domain, inc_id, inc_ver, "AND predicted_at < %s", (boundary,))

    cand = [(float(r["p"]), bool(r["y"])) for r in cand_rows]
    inc = [(float(r["p"]), bool(r["y"])) for r in inc_rows]
    return cand, inc, boundary, cand_raw, inc_raw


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
    cand, inc, boundary, cand_raw, inc_raw = _fetch_windows(
        db, args.domain, candidate, incumbent, args.n_target
    )
    verdict = evaluate_live_secondary(cand, inc, n_target=args.n_target, tolerance=args.tolerance)

    cand_id, cand_ver = candidate
    inc_id, inc_ver = incumbent
    print(f"ADR-025 live-secondary check — domain={args.domain}")
    print(
        f"  candidate: {cand_id} v{cand_ver} — {len(cand)} settled GAMES "
        f"(from {cand_raw} ledger rows; one final prediction per game)"
    )
    print(
        f"  incumbent: {inc_id} v{inc_ver} — {len(inc)} settled GAMES "
        f"predicted before boundary (from {inc_raw} ledger rows)"
    )
    print(f"  boundary (candidate's first predicted_at): {boundary}")
    print(f"  compared over {verdict.n_compared} games (Brier per game)")
    print(f"  VERDICT: {verdict.verdict}")
    print(f"  {verdict.reason}")

    if args.json:
        payload = verdict.to_dict() | {
            "domain": args.domain,
            "candidate": cand_id,
            "candidate_version": cand_ver,
            "incumbent": inc_id,
            "incumbent_version": inc_ver,
            "candidate_raw_rows": cand_raw,
            "incumbent_raw_rows": inc_raw,
            "unit": "game",
            "boundary": str(boundary) if boundary else None,
        }
        Path(args.json).write_text(json.dumps(payload, indent=2) + "\n")
        print(f"  json → {args.json}")

    return 2 if verdict.verdict == "REGRESSION" else 0


if __name__ == "__main__":
    raise SystemExit(main())
