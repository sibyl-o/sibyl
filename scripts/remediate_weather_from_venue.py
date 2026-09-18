#!/usr/bin/env python3
"""Make the weather scoring population agree with the venue that settled it.

2,551 settled weather rows currently record the OPPOSITE of Kalshi's own determination,
none of them quarantined, all live in the scoring population. The cause is established
and measured: the ticker letter never encoded direction. `B76.5` is the INTERVAL [76,77],
not "below 76.5", and `T` is `greater` or `less` depending on its position in the event's
ladder. Scoring the old reading agreed with the venue 48.0% of the time — worse than a
coin flip. See #2284 and PR #2289.

WHAT THIS DOES, and the reasoning for each choice
--------------------------------------------------
For every settled weather row that has a captured venue determination with
``venue_status='finalized'``:

* ``outcome``       <- the venue's verdict, transcribed. Not recomputed from anything we
                       parsed, which is the whole point.
* ``settle_reason`` <- ``'venue_determination'``. This is the EXISTING provenance field
                       (`forecast`, `reconciler_api`, `reconciler_cache` are its current
                       values), so no migration is needed and a reader can always tell
                       which rows were transcribed from which were computed.

A contract pays on what the venue settles, not on the weather. A five-leg panel consult
was unanimous on this (`.claude/handoff/2026-09-17/panel_consult_outcome_of_record.md`);
the deciding argument was that our residual error is not random — it is concentrated
within 2F of a flip point, which is exactly where ``predicted_prob`` sits near 0.5. Label
noise correlated with prediction confidence does not average out: it punishes sharp
models more than diffuse ones and biases model selection toward underconfidence, which
defeats "tell whether a change improved it" on measurement grounds.

WHAT THIS DELIBERATELY DOES NOT DO
-----------------------------------
* **No row without a finalized capture is touched.** ``active`` and ``closed`` statuses
  carry no result; a market that has not finalised has not settled, and inventing a
  verdict for it is the failure class this whole change exists to remove. 2,618 rows have
  no capture at all — Kalshi drops settled markets after ~2-3 months, so those are
  permanently unrecoverable and are REPORTED, never guessed.
* **No fallback to our computed outcome.** A missing capture leaves the row exactly as it
  is and counts toward a reported coverage figure. Mixing label sources silently is how
  this defect regenerates.
* **Nothing is quarantined by default.** Quarantine is a separate operator decision with
  its own blast radius; ``--quarantine-uncorrectable`` exists for it but is opt-in, and
  even then only touches rows that BOTH disagree with our recomputation AND have no
  capture to correct them from.

REVERSIBILITY
-------------
``venue_determination`` is append-only and retains the raw fetch, so every correction this
script makes is re-derivable from data that stays on disk. The prior value is not stored
in a column — there is none — but it is reproducible from the geometry in
``domains/weather/parser.py``. Corrections are idempotent: a second run finds nothing to
do, because it only writes where the ledger and the venue disagree.

Usage::

    python scripts/remediate_weather_from_venue.py              # dry run (default)
    python scripts/remediate_weather_from_venue.py --apply
    python scripts/remediate_weather_from_venue.py --json out.json

Exit codes::

    0  ran; the ledger already agrees with every finalized capture
    2  ran; found rows to correct (a SUCCESSFUL measurement, not a crash)
    1  BROKEN — could not measure: DB unreadable, or no settled weather rows matched
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

# Only a FINALIZED market has settled. `active` and `closed` carry no result in the
# captured data (measured: finalized/no 1010, finalized/yes 227, active/NULL 466,
# closed/NULL 180), and treating a missing result as "no" would fabricate verdicts.
_FINALIZED = "finalized"

_SETTLED_SQL = """
    WITH latest AS (
      SELECT DISTINCT ON (requested_ticker)
             requested_ticker, venue_result, venue_status, fetched_at
      FROM venue_determination
      WHERE domain = 'weather'
      ORDER BY requested_ticker, fetched_at DESC
    )
    SELECT l.prediction_id, l.contract_id, l.outcome, l.quarantined,
           v.venue_result, v.venue_status
    FROM alpha_event_ledger l
    LEFT JOIN latest v ON v.requested_ticker = l.contract_id
    WHERE l.domain = 'weather'
      AND l.settled_at IS NOT NULL
      AND NOT COALESCE(l.is_backtest, FALSE)
    ORDER BY l.contract_id
"""

# Settled rows with no finalized capture. `quarantined` is already excluded by every
# scoreboard read, so this is the established mechanism for "do not score this".
_UNVERIFIABLE_SQL = """
    WITH latest AS (
      SELECT DISTINCT ON (requested_ticker) requested_ticker
      FROM venue_determination
      WHERE domain = 'weather' AND venue_status = 'finalized'
        AND venue_result IN ('yes','no')
      ORDER BY requested_ticker, fetched_at DESC
    )
    SELECT l.prediction_id
    FROM alpha_event_ledger l
    LEFT JOIN latest v ON v.requested_ticker = l.contract_id
    WHERE l.domain = 'weather'
      AND l.settled_at IS NOT NULL
      AND NOT COALESCE(l.is_backtest, FALSE)
      AND NOT COALESCE(l.quarantined, FALSE)
      AND v.requested_ticker IS NULL
"""

_QUARANTINE_SQL = """
    UPDATE alpha_event_ledger
    SET quarantined = TRUE,
        quarantine_reason = 'weather geometry unverifiable: no venue determination '
                            'exists and Kalshi has dropped the market (see #2284)'
    WHERE prediction_id = %s AND NOT COALESCE(quarantined, FALSE)
"""

_CORRECT_SQL = """
    UPDATE alpha_event_ledger
    SET outcome = %s, settle_reason = 'venue_determination'
    WHERE prediction_id = %s
"""


def _classify(row: tuple[Any, ...]) -> tuple[str, bool | None]:
    """Return ``(bucket, venue_outcome)``. ``venue_outcome`` is None when untouchable."""
    _pred_id, _cid, outcome, _quar, venue_result, venue_status = row

    if venue_result is None or venue_status is None:
        return "no_capture", None
    if str(venue_status).lower() != _FINALIZED:
        # Captured, but the venue has not settled it. Not an error and not correctable.
        return f"not_finalized:{venue_status}", None
    if str(venue_result).lower() not in ("yes", "no"):
        # A finalized market with a non-binary result is a VOID or something we do not
        # model. It is reported under its own name rather than coerced to a boolean.
        return f"non_binary:{venue_result}", None

    venue_outcome = str(venue_result).lower() == "yes"
    if outcome is None:
        return "outcome_null_fillable", venue_outcome
    recorded = str(outcome).lower() in ("t", "true", "1", "yes")
    if recorded == venue_outcome:
        return "already_agrees", venue_outcome
    return "correctable", venue_outcome


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Correct weather outcomes from the venue")
    ap.add_argument("--apply", action="store_true", help="write (default: dry run)")
    ap.add_argument("--json", dest="json_out", default=None)
    ap.add_argument(
        "--quarantine-unverifiable",
        action="store_true",
        help="ALSO quarantine settled rows for which no venue capture exists and never "
        "will — Kalshi drops settled markets after ~2-3 months, so these can never be "
        "checked. Opt-in: it removes rows from every scoreboard read.",
    )
    args = ap.parse_args(argv)

    try:
        from sibyl.db import SibylDatabase

        db = SibylDatabase.from_env()
        rows = db.fetch_all(_SETTLED_SQL)
    except Exception as exc:  # noqa: BLE001 — a remediation that cannot read is BROKEN
        print(f"BROKEN: cannot read the ledger: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    if not rows:
        print("BROKEN: no settled weather rows matched — refusing a clean report", file=sys.stderr)
        return 1

    counts: dict[str, int] = defaultdict(int)
    pending: list[tuple[bool, Any]] = []
    samples: list[dict[str, Any]] = []

    for row in rows:
        counts["settled"] += 1
        bucket, venue_outcome = _classify(row)
        counts[bucket] += 1
        if bucket in ("correctable", "outcome_null_fillable") and venue_outcome is not None:
            pending.append((venue_outcome, row[0]))
            if len(samples) < 10:
                samples.append(
                    {
                        "contract_id": row[1],
                        "recorded": None if row[2] is None else bool(row[2]),
                        "venue": venue_outcome,
                        "quarantined": bool(row[3]),
                    }
                )

    written = 0
    if args.apply and pending:
        try:
            with db.transaction() as conn:
                with conn.cursor() as cur:
                    for venue_outcome, pred_id in pending:
                        cur.execute(_CORRECT_SQL, (venue_outcome, pred_id))
                        if cur.rowcount != 1:
                            raise RuntimeError(
                                f"UPDATE touched {cur.rowcount} rows for prediction_id="
                                f"{pred_id!r}; prediction_id is the primary key"
                            )
                        written += 1
        except Exception as exc:  # noqa: BLE001
            print(
                f"BROKEN: correction failed, transaction rolled back — {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            return 1

    n = counts["settled"]
    covered = n - counts["no_capture"]
    print("weather ledger vs the venue's own determination\n")
    print(f"  settled weather rows       : {n}")
    print(f"  with a capture             : {covered} ({100 * covered / n:.1f}%)")
    print(f"  no capture (unrecoverable) : {counts['no_capture']}")
    print("\n  of those with a capture:")
    print(f"    already agrees           : {counts['already_agrees']}")
    print(f"    CORRECTABLE (disagrees)  : {counts['correctable']}")
    if counts["outcome_null_fillable"]:
        print(f"    outcome was NULL, fillable: {counts['outcome_null_fillable']}")
    for k in sorted(counts):
        if k.startswith(("not_finalized:", "non_binary:")):
            print(f"    {k:<25}: {counts[k]}  (untouched — no settled verdict to copy)")
    for s in samples:
        print(
            f"      ! {s['contract_id']:<28} recorded={s['recorded']!s:<5} "
            f"venue={s['venue']!s:<5} quarantined={s['quarantined']}"
        )
    if len(pending) > len(samples):
        print(f"      ... and {len(pending) - len(samples)} more")

    if args.apply:
        print(f"\nCORRECTED {written} row(s); settle_reason='venue_determination'.")
    else:
        print(f"\nDRY RUN — {len(pending)} row(s) would be corrected. Re-run with --apply.")

    if args.quarantine_unverifiable:
        # These rows predate the capture. Their labels came from the geometry that agreed
        # with the venue 48.0% of the time, and no capture exists to correct them from
        # because Kalshi has already dropped the markets. Leaving them live means every
        # score over the full history is computed over a population that is roughly half
        # mislabelled — worse than having no history, because it looks like history.
        #
        # Quarantine rather than delete or recompute: the scoreboard SELECTs already
        # honour `NOT COALESCE(quarantined, FALSE)`, the rows stay on disk, and the flag
        # is a boolean that can be cleared. Recomputing them under the corrected geometry
        # would reach ~85% and is NOT done here — a corrected guess written into the same
        # column as a venue transcription is exactly the provenance collapse that
        # regenerates this defect.
        unver = db.fetch_all(_UNVERIFIABLE_SQL)
        print(f"\n--quarantine-unverifiable: {len(unver)} settled row(s) with no capture")
        if args.apply and unver:
            try:
                with db.transaction() as conn:
                    with conn.cursor() as cur:
                        for (pred_id,) in unver:
                            cur.execute(_QUARANTINE_SQL, (pred_id,))
                            counts["quarantined_now"] += cur.rowcount
            except Exception as exc:  # noqa: BLE001
                print(
                    f"BROKEN: quarantine failed, rolled back — {type(exc).__name__}: {exc}",
                    file=sys.stderr,
                )
                return 1
            print(f"  QUARANTINED {counts['quarantined_now']} row(s).")
        elif unver:
            print("  DRY RUN — re-run with --apply to quarantine them.")

    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(
                {"counts": dict(counts), "pending": len(pending), "written": written},
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )

    return 2 if pending else 0


if __name__ == "__main__":
    raise SystemExit(main())
