#!/usr/bin/env python
"""Report edge-vs-market on the quoted grid — the ADR-027 mandate number.

Read-only. Scores each crypto model against the MARKET (not against another model)
over the brackets the market actually quoted, using raw cumulative RPS with no
renormalization on either side. See ``sibyl.monitoring.scoreboard_market``.

    uv run python scripts/report_market_edge.py --since-days 30
    uv run python scripts/report_market_edge.py --json

READING THE OUTPUT. ``mean_delta`` is (market RPS − model RPS): POSITIVE means the
model beat the market. The denominator that matters is ``n_events``, NOT
``n_ladders`` — snapshots of one event share its outcome, so the CI clusters on the
event and the verdict gates on distinct events.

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
        )
        for i, ((mid, mver), lads) in enumerate(sorted(by_model.items()))
    ]

    if args.json:
        print(json.dumps([r.to_dict() for r in results], indent=2, default=str))
        return 0

    print(f"rows read: {len(rows)}   ladders built: {len(ladders)}")
    print(f"drops: {dict(drops) or 'none'}")
    print()
    for r in results:
        verdict = "SUFFICIENT" if r.sufficient else f"LOW SAMPLE (<{r.min_events} events)"
        print(f"── {r.model_id} v{r.model_version} — {verdict}")
        print(f"   ladders={r.n_ladders}  events={r.n_events}  window={r.mean_window_size:.1f}")
        if r.mean_delta is not None:
            ci = (
                f"[{r.delta_ci_low:+.4f}, {r.delta_ci_high:+.4f}]"
                if r.delta_ci_low is not None and r.delta_ci_high is not None
                else "(no CI — too few clusters)"
            )
            print(f"   model RPS  {r.mean_model_rps:.4f}   market RPS {r.mean_market_rps:.4f}")
            print(f"   mean delta {r.mean_delta:+.4f}  95% CI {ci}   (+ = model beat market)")
            print(f"   mass: model {r.mean_model_mass:.3f}  market {r.mean_market_mass:.3f}")
        else:
            print("   no scoreable ladders")
        print()

    if all(not r.sufficient for r in results):
        print("NO VERDICT — cohort is still accruing. Pre-registered read: 2026-08-19.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
