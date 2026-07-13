#!/usr/bin/env python3
"""ADR-023 Phase-3 ECE re-gate recheck (crypto Bayesian recal layer) — manual run.

Codifies the previously ad-hoc gate (original pre-#1217 run + the 2026-07-09
re-run) so the pre-registered ~Jul-20 recheck at n>=150 settled events runs
the SAME computation. Read-only report; KILL/REVISIT is operator input.

Run on gmk (needs /etc/sibyl/env for PG):
    set -a; . /etc/sibyl/env; set +a
    uv run python scripts/recheck_crypto_ece_regate.py
    # knobs:
    uv run python scripts/recheck_crypto_ece_regate.py \
        --production crypto_v16b --shadow crypto_20260704_1900 \
        --since 2026-07-07T18:00:00+00:00 --n-floor 150 --json /tmp/ece_regate.json

Exit code: always 0 (report tool).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from sibyl.domains.crypto.diagnostics.ece_regate import (  # noqa: E402
    DEFAULT_N_FLOOR,
    DEFAULT_SINCE,
    compute_model_stats,
    evaluate_ece_regate,
)


def _open_db():
    """SibylDatabase.from_env() — the bare constructor defaults to an empty
    password and fails against gmk's Postgres (documented footgun)."""
    from sibyl.db import SibylDatabase

    return SibylDatabase.from_env()


def _fetch_rows(db, model_id: str, since: str):
    rows = db.fetch_all_dicts(
        "SELECT predicted_prob, outcome, COALESCE(event_ticker, contract_id) AS evt "
        "FROM alpha_event_ledger "
        "WHERE domain = 'crypto' AND model_id = %s AND NOT is_backtest "
        "AND outcome IS NOT NULL AND settled_at IS NOT NULL "
        "AND predicted_at >= %s",
        (model_id, since),
    )
    return [(float(r["predicted_prob"]), bool(r["outcome"]), str(r["evt"])) for r in rows]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--production", default="crypto_v16b")
    ap.add_argument("--shadow", default="crypto_20260704_1900")
    ap.add_argument("--no-shadow", action="store_true", help="skip the shadow leg")
    ap.add_argument(
        "--since",
        default=DEFAULT_SINCE,
        help="predicted_at floor (default = the #1217 vol-fix deploy; earlier "
        "bracket probs are known-degenerate)",
    )
    ap.add_argument("--n-floor", type=int, default=DEFAULT_N_FLOOR)
    ap.add_argument("--json", default=None, help="also write the report JSON here")
    args = ap.parse_args()

    db = _open_db()
    prod_stats = compute_model_stats(args.production, _fetch_rows(db, args.production, args.since))
    shadow_stats = None
    if not args.no_shadow:
        shadow_stats = compute_model_stats(args.shadow, _fetch_rows(db, args.shadow, args.since))

    report = evaluate_ece_regate(prod_stats, shadow_stats, n_floor=args.n_floor)

    print(f"ADR-023 ECE re-gate recheck — since predicted_at >= {args.since}")
    print(
        "  (skill = climatology variance − Brier, a signed difference — NOT a "
        "[0,1] skill ratio; metric is per-row to match the recorded gate, "
        "n_floor is on distinct settled events)"
    )
    for label, s in (("production", prod_stats), ("shadow", shadow_stats)):
        if s is None:
            continue
        if s.brier is None:
            print(f"  {label} {s.model_id}: NO ROWS in window")
            continue
        print(
            f"  {label} {s.model_id}: n_events={s.n_events} n_rows={s.n_rows} "
            f"brier={s.brier:.4f} clim_var={s.clim_var:.4f} "
            f"skill={s.skill:+.4f} ece={s.ece:.4f}"
        )
    print(f"  VERDICT: {report.verdict}")
    print(f"  {report.reason}")

    if args.json:
        payload = report.to_dict() | {"since": args.since}
        Path(args.json).write_text(json.dumps(payload, indent=2) + "\n")
        print(f"  json → {args.json}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
