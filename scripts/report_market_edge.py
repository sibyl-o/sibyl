#!/usr/bin/env python
"""Report edge-vs-market on the quoted grid — the ADR-027 mandate number.

Read-only. Scores each crypto model against the MARKET (not against another model)
over the brackets the market actually quoted. See ``sibyl.monitoring.scoreboard_market``.

    uv run python scripts/report_market_edge.py --since-days 30
    uv run python scripts/report_market_edge.py --json

READING THE OUTPUT. Two deltas, both (market − model), so POSITIVE = model better:

  COVERAGE — Brier on "did the outcome land in the quoted window", over EVERY ladder
  including the ones whose outcome fell outside. This is the unbiased half; it is
  where a market that failed to quote the winning region is charged for it.

  SHAPE — normalized RPS, over in-window ladders only. Scale-free by construction, so
  it judges the distribution's shape and leaves total mass to the coverage term.

The raw un-decomposed delta is printed as a labelled DIAGNOSTIC. It is an improper
score for this evaluation (see the module docstring) and is not the headline.

The denominator that matters is ``n_events``, NOT ``n_ladders`` — snapshots of one
event share its outcome, so both CIs cluster on the event. Sufficiency is CONJUNCTIVE:
enough distinct events AND enough distinct days, because 100 events inside one
four-day regime is not 100 temporally diverse events.

A ``low_sample`` result is NOT a verdict. Quote capture began 2026-08-02 and the
cohort accrues ~20-30 distinct events/day; the pre-registered read is 2026-08-19.
Printing a number before then is a progress check, not a decision.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta

from sibyl.db import get_db
from sibyl.monitoring.scoreboard_market import (
    MIN_DAYS_FOR_VERDICT,
    MIN_EVENTS_FOR_VERDICT,
    MIN_MARKET_MASS,
    MIN_QUOTED_BRACKETS,
    build_quoted_ladders,
    compare_to_market,
    load_quoted_rows,
)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--since-days", type=int, default=30)
    ap.add_argument("--min-quoted", type=int, default=MIN_QUOTED_BRACKETS)
    ap.add_argument("--min-market-mass", type=float, default=MIN_MARKET_MASS)
    ap.add_argument("--min-events", type=int, default=MIN_EVENTS_FOR_VERDICT)
    ap.add_argument("--min-days", type=int, default=MIN_DAYS_FOR_VERDICT)
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args(argv)

    since = datetime.now(UTC) - timedelta(days=args.since_days)
    db = get_db()
    rows = load_quoted_rows(db, since=since, min_quoted=args.min_quoted)

    ladders, drops = build_quoted_ladders(
        rows, min_quoted=args.min_quoted, min_market_mass=args.min_market_mass
    )

    by_model: dict[tuple[str, int], list] = {}
    for lad in ladders:
        by_model.setdefault((lad.model_id, lad.model_version), []).append(lad)

    results = [
        compare_to_market(
            lads,
            # Drop counts are ladder-level and not attributable to one model, so they
            # are reported once on the first result rather than duplicated per model
            # (which would read as N times as many rejections as actually occurred).
            drops if i == 0 else Counter(),
            model_id=mid,
            model_version=mver,
            min_events=args.min_events,
            min_days=args.min_days,
        )
        for i, ((mid, mver), lads) in enumerate(sorted(by_model.items()))
    ]

    if args.json:
        print(json.dumps([r.to_dict() for r in results], indent=2, default=str))
        return 0

    print(f"rows read: {len(rows)}   ladders built: {len(ladders)}")
    print(f"drops: {dict(drops) or 'none'}")
    print()

    def _ci(lo: float | None, hi: float | None) -> str:
        return f"[{lo:+.4f}, {hi:+.4f}]" if lo is not None and hi is not None else "(no CI)"

    for r in results:
        verdict = (
            "SUFFICIENT"
            if r.sufficient
            else f"LOW SAMPLE (need >={r.min_events} events AND >={r.min_days} days)"
        )
        print(f"── {r.model_id} v{r.model_version} — {verdict}")
        print(
            f"   ladders={r.n_ladders}  events={r.n_events}  days={r.n_days}  "
            f"window={r.mean_window_size:.1f}"
        )
        if r.coverage_delta is None:
            print("   no scoreable ladders\n")
            continue

        # COVERAGE — all ladders, including outcome-outside-window. Unbiased half.
        print(
            f"   COVERAGE (all {r.n_ladders} ladders; outcome-in-window rate "
            f"{r.observed_in_window_rate:.3f})"
        )
        print(
            f"     model Brier {r.mean_model_coverage_brier:.4f}   "
            f"market Brier {r.mean_market_coverage_brier:.4f}"
        )
        print(
            f"     delta {r.coverage_delta:+.4f}  95% CI "
            f"{_ci(r.coverage_ci_low, r.coverage_ci_high)}   (+ = model better)"
        )
        # SHAPE — in-window only, normalized, scale-free.
        print(f"   SHAPE (conditional on in-window; {r.n_in_window} ladders)")
        if r.shape_delta is not None:
            print(
                f"     model RPS   {r.mean_model_shape_rps:.4f}   "
                f"market RPS   {r.mean_market_shape_rps:.4f}"
            )
            print(
                f"     delta {r.shape_delta:+.4f}  95% CI "
                f"{_ci(r.shape_ci_low, r.shape_ci_high)}   (+ = model better)"
            )
        else:
            print("     no in-window ladders")
        print(f"   mass: model {r.mean_model_mass:.3f}  market {r.mean_market_mass:.3f}")
        print(f"   [diagnostic, improper] raw delta {r.diagnostic_raw_delta:+.4f}")
        print()

    if all(not r.sufficient for r in results):
        print("NO VERDICT — cohort is still accruing. Pre-registered read: 2026-08-19.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
