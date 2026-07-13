#!/usr/bin/env python3
"""ADR-025 §4 live-secondary validation check (MLB) — manual-run report.

Compares the promoted candidate's live Brier over its first N settled
alpha-ledger events against the incumbent's Brier over the preceding
same-length window (tolerance +0.01). Read-only; the verdict is operator
input, not an automatic demotion.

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


def _resolve_models(db, domain: str, candidate: str | None, incumbent: str | None):
    """Default candidate = registry production. Default incumbent = the most
    recently REGISTERED 'deprecated' model registered before the candidate —
    the registry keeps no durable promotion audit, so this heuristic
    reconstructs "the model the promotion demoted". `updated_at` is NOT used:
    unrelated registry sweeps touch it (observed: mlb_v2 outranked the real
    incumbent mlb_honest2_20260711). Override with --incumbent when in doubt.
    """
    if candidate is None:
        row = db.fetch_one_dict(
            "SELECT model_id FROM model_registry "
            "WHERE domain = %s AND status = 'production' "
            "ORDER BY registered_at DESC LIMIT 1",
            (domain,),
        )
        if row is None:
            raise SystemExit(f"no production model in registry for domain={domain}")
        candidate = row["model_id"]
    if incumbent is None:
        row = db.fetch_one_dict(
            "SELECT model_id FROM model_registry "
            "WHERE domain = %s AND status = 'deprecated' "
            "AND registered_at < (SELECT registered_at FROM model_registry "
            "                     WHERE model_id = %s) "
            "ORDER BY registered_at DESC LIMIT 1",
            (domain, candidate),
        )
        if row is None:
            raise SystemExit(
                f"no deprecated model registered before {candidate}; pass --incumbent explicitly"
            )
        incumbent = row["model_id"]
        print(
            f"  note: incumbent auto-resolved to {incumbent} (most recent "
            "deprecated registration before the candidate; heuristic — "
            "override with --incumbent if wrong)"
        )
    return candidate, incumbent


def _fetch_windows(db, domain: str, candidate: str, incumbent: str, n_target: int):
    """Candidate: its first n_target SETTLED events (settlement order, per the
    ADR's "first ~100 settled"). Incumbent: its last n_target settled events
    whose PREDICTED_AT precedes the candidate's first prediction — anchoring
    the incumbent on prediction time (the games it called just before the
    handover) rather than settlement time, because settlement backfill bursts
    (e.g. the 07-12 settle sweep) interleave settled_at across both models and
    would starve the "preceding" window."""
    boundary_row = db.fetch_one_dict(
        "SELECT MIN(predicted_at) AS first_pred FROM alpha_event_ledger "
        "WHERE domain = %s AND model_id = %s AND NOT is_backtest",
        (domain, candidate),
    )
    boundary = boundary_row["first_pred"] if boundary_row else None
    cand_rows = db.fetch_all_dicts(
        "SELECT predicted_prob, outcome FROM alpha_event_ledger "
        "WHERE domain = %s AND model_id = %s AND NOT is_backtest "
        "AND outcome IS NOT NULL AND settled_at IS NOT NULL "
        "ORDER BY settled_at ASC LIMIT %s",
        (domain, candidate, n_target),
    )
    if not cand_rows or boundary is None:
        return [], [], boundary
    inc_rows = db.fetch_all_dicts(
        "SELECT predicted_prob, outcome FROM alpha_event_ledger "
        "WHERE domain = %s AND model_id = %s AND NOT is_backtest "
        "AND outcome IS NOT NULL AND settled_at IS NOT NULL "
        "AND predicted_at < %s "
        "ORDER BY predicted_at DESC LIMIT %s",
        (domain, incumbent, boundary, n_target),
    )
    inc_rows.reverse()  # back to chronological
    cand = [(float(r["predicted_prob"]), bool(r["outcome"])) for r in cand_rows]
    inc = [(float(r["predicted_prob"]), bool(r["outcome"])) for r in inc_rows]
    return cand, inc, boundary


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
    cand, inc, boundary = _fetch_windows(db, args.domain, candidate, incumbent, args.n_target)
    verdict = evaluate_live_secondary(cand, inc, n_target=args.n_target, tolerance=args.tolerance)

    print(f"ADR-025 live-secondary check — domain={args.domain}")
    print(f"  candidate: {candidate} (first {len(cand)} settled)")
    print(f"  incumbent: {incumbent} ({len(inc)} settled before boundary)")
    print(f"  boundary (candidate's first predicted_at): {boundary}")
    print(f"  VERDICT: {verdict.verdict}")
    print(f"  {verdict.reason}")

    if args.json:
        payload = verdict.to_dict() | {
            "domain": args.domain,
            "candidate": candidate,
            "incumbent": incumbent,
            "boundary": str(boundary) if boundary else None,
        }
        Path(args.json).write_text(json.dumps(payload, indent=2) + "\n")
        print(f"  json → {args.json}")

    return 2 if verdict.verdict == "REGRESSION" else 0


if __name__ == "__main__":
    raise SystemExit(main())
