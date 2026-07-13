#!/usr/bin/env python3
"""Flag lookahead-contaminated MLB alpha_event_ledger rows out of measurement.

The MLB paper daemon recorded rows whose `predicted_at` is at/after the game's
scheduled start (the 07-11/12 burst; producer root cause addressed by #1337 +
the game-start guard). These inflate the ADR-021 scoreboard with fabricated
forecast skill. This sets `quarantined = TRUE` (migration 052) on the provably-
contaminated rows so every scoreboard read excludes them — WITHOUT deleting the
rows (forensics preserved). Fully reversible via `--restore`.

Game start is parsed from the Kalshi MLB ticker (ET) by the shared WS2 primitive
`sibyl.autopilot.live_secondary.mlb_game_start_utc` — one source of truth for
"when did the game start". A row is contaminated iff `predicted_at >= game_start`.
Rows with an UNPARSEABLE ticker are REPORTED but not auto-flagged (can't prove
lookahead; review manually) — MLB tickers have historically all parsed.

Idempotent (skips already-quarantined). Dry-run by default.

Run on gmk (needs /etc/sibyl/env for PG):
    set -a; . /etc/sibyl/env; set +a
    uv run python scripts/quarantine_mlb_lookahead_rows.py                 # dry-run
    uv run python scripts/quarantine_mlb_lookahead_rows.py --execute       # apply
    uv run python scripts/quarantine_mlb_lookahead_rows.py --restore --execute  # undo

Exit code: 0 always (report tool).
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from sibyl.autopilot.live_secondary import mlb_game_start_utc  # noqa: E402

_REASON = "predicted_at>=game_start (MLB lookahead, migration 052)"


def _open_db():
    """SibylDatabase.from_env() — the bare constructor defaults to an empty
    password and fails against gmk's Postgres (documented footgun)."""
    from sibyl.db import SibylDatabase

    return SibylDatabase.from_env()


def classify(rows):
    """Split ledger rows into (to_quarantine prediction_ids, n_pregame, n_unparseable).

    ``rows``: dicts with prediction_id, event_ticker, contract_id, predicted_at.
    A row is lookahead iff its game start is parseable and predicted_at >= it.
    Pure — no DB, unit-tested."""
    to_quarantine: list = []
    n_pregame = 0
    n_unparseable = 0
    for r in rows:
        game_start = mlb_game_start_utc(r.get("event_ticker") or r.get("contract_id"))
        predicted_at = r.get("predicted_at")
        if game_start is None or predicted_at is None:
            n_unparseable += 1  # can't prove lookahead — leave for manual review
            continue
        # The ledger column is TIMESTAMPTZ (aware), game_start is aware UTC; guard a
        # naive value defensively so a comparison can never raise mid-batch.
        if predicted_at.tzinfo is None:
            predicted_at = predicted_at.replace(tzinfo=UTC)
        if predicted_at >= game_start:  # made at/after first pitch — not a forecast
            to_quarantine.append(r["prediction_id"])
        else:
            n_pregame += 1
    return to_quarantine, n_pregame, n_unparseable


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--domain", default="mlb")
    ap.add_argument("--execute", action="store_true", help="apply (default: dry-run)")
    ap.add_argument("--restore", action="store_true", help="UNFLAG previously-quarantined rows")
    args = ap.parse_args()

    db = _open_db()

    if args.restore:
        n = db.fetch_one_dict(
            "SELECT COUNT(*) AS n FROM alpha_event_ledger "
            "WHERE domain = %s AND quarantine_reason = %s",
            (args.domain, _REASON),
        )
        count = int(n["n"]) if n else 0
        print(f"restore: {count} quarantined {args.domain} rows to un-flag")
        if args.execute and count:
            db.execute(
                "UPDATE alpha_event_ledger SET quarantined = FALSE, "
                "quarantine_reason = NULL "
                "WHERE domain = %s AND quarantine_reason = %s",
                (args.domain, _REASON),
            )
            print(f"restore: un-flagged {count} rows")
            print(
                "  NEXT: run `python scripts/rescore_scoreboard.py` to rebuild the "
                "series with the restored rows"
            )
        elif not args.execute:
            print("restore: DRY-RUN (pass --execute to apply)")
        return 0

    rows = db.fetch_all_dicts(
        "SELECT prediction_id, event_ticker, contract_id, predicted_at "
        "FROM alpha_event_ledger "
        "WHERE domain = %s AND NOT COALESCE(quarantined, FALSE)",
        (args.domain,),
    )
    to_quarantine, n_pregame, n_unparseable = classify(rows)

    print(f"quarantine scan — domain={args.domain}")
    print(f"  scanned (un-quarantined) rows: {len(rows)}")
    print(f"  genuine pre-game forecasts (kept): {n_pregame}")
    print(f"  unparseable ticker (kept, review manually): {n_unparseable}")
    print(f"  LOOKAHEAD → to quarantine: {len(to_quarantine)}")

    if not args.execute:
        print("  DRY-RUN — pass --execute to flag them")
        return 0

    if to_quarantine:
        db.execute(
            "UPDATE alpha_event_ledger SET quarantined = TRUE, quarantine_reason = %s "
            # prediction_id is UUID; fetch_all_dicts returns it as str, so cast the
            # text array or psycopg2 sends `uuid = text` (no such operator).
            "WHERE prediction_id = ANY(%s::uuid[])",
            (_REASON, [str(p) for p in to_quarantine]),
        )
        print(f"  flagged {len(to_quarantine)} rows quarantined")
    else:
        print("  nothing new to flag")

    # CRITICAL heal step: the scoreboard reads now exclude quarantined rows, but
    # model_performance_series already holds the FAKE points (keyed on old
    # window_anchors) — a rescore inserts NEW clean points but never overwrites the
    # old ones, so the ADR-021 portal headline would keep reporting fabricated MLB
    # skill. Delete the stale domain points so the follow-up rescore regenerates a
    # clean (likely INSUFFICIENT — few genuine forecasts) series. domain-wide is
    # correct here: EVERY MLB model's series is built from contaminated rows.
    cnt = db.fetch_one_dict(
        "SELECT COUNT(*) AS n FROM model_performance_series WHERE domain = %s",
        (args.domain,),
    )
    n_series = int(cnt["n"]) if cnt else 0
    db.execute("DELETE FROM model_performance_series WHERE domain = %s", (args.domain,))
    print(f"  purged {n_series} stale {args.domain} model_performance_series points")
    print("  NEXT: run `python scripts/rescore_scoreboard.py` to regenerate the clean series")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
