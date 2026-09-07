#!/usr/bin/env python3
"""Replay the temporal tri-state over the ledger's history and count disagreements.

Ground truth is `alpha_event_ledger` activity per (domain, civil day):
``COPY (SELECT domain, predicted_at::date, count(*) …) TO STDOUT WITH CSV`` —
pass it as ``--activity``. For every calendar day in each domain's span
(INCLUDING zero-row days, which are the interesting ones) the verdict is
computed with the REAL providers against the REAL Postgres schedule tables, so
this runs where the DB is (gmk), not on a laptop.

Two disagreement classes, and they are not symmetric:

    FALSE_QUIET  verdict QUIET  but rows > 0   — the layer would have HIDDEN
                 real activity. This is the dangerous direction and the STOP
                 condition: it must be zero.
    FALSE_DEAD   verdict ACTIVE but rows == 0  — the layer would have flagged a
                 live book as dead. Noisy, not dangerous; reported, not gating.

WHAT THIS CANNOT PROVE, said plainly in the output. The ledger window
(2026-06-29 →) is entirely NHL off-season, so a provider that always says
QUIET scores perfectly for NHL here. Panel review's null test. The ACTIVE
branch is proven by `tests/unit/temporal/test_synthetic_fixtures.py`, not by
this replay; NHL prints UNFALSIFIABLE when no ACTIVE verdict exists in window.

PROCESS FACTS THE LAYER DOES NOT MODEL. `sibyl-paper-crypto` was retired
(unit disabled) on 2026-08-29 — task #17. Its zero-row days after that are a
process fact, not a temporal question, and are excluded with a note rather
than counted as FALSE_DEAD. There is no enabled-history table to derive this
from, so it is the one hardcoded date here, cited.

Exit codes follow `monitoring/exit_contract.py`: 0 clean, 2 FALSE_QUIET
detected, 1 broken (could not load or run).
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

#: Unit disabled 2026-08-29 (task #17). Days after this are not a temporal question.
_RETIRED: dict[str, date] = {"crypto": date(2026, 8, 29)}

#: FALSE_QUIET days that are UNDERSTOOD and accepted, each with its reason.
#:
#: The STOP condition stays strict: a FALSE_QUIET not listed here is a NEW
#: finding and exits 2. Listing one requires naming why the layer cannot see
#: that activity, so the next person to add an entry has to justify it, and a
#: regression cannot hide inside "we knew about that". Replay 2 (2026-09-07)
#: left exactly these two, predicted before the replay ran.
KNOWN_RESIDUALS: dict[tuple[str, date], str] = {
    ("nfl", date(2026, 7, 7)): (
        "sibyl-paper-nfl's first-ever rows: season-futures pricing in July, two months "
        "before any scheduled game. No game schedule gates futures activity; a "
        "listed-contracts source (phase 2) would."
    ),
    ("nfl", date(2026, 7, 8)): "same as 2026-07-07",
}


def _load_activity(path: Path) -> dict[str, dict[date, int]]:
    rows: dict[str, dict[date, int]] = defaultdict(dict)
    with path.open() as fh:
        for r in csv.DictReader(fh):
            rows[r["domain"]][date.fromisoformat(r["d"])] = int(r["count"])
    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--activity", required=True, type=Path, help="CSV: domain,d,count")
    ap.add_argument("--json-out", type=Path, default=None, help="write the full per-day table")
    args = ap.parse_args(argv)

    if not args.activity.is_file():
        print(f"BROKEN: {args.activity} not found", file=sys.stderr)
        return 1
    try:
        from sibyl.temporal import Expectation
        from sibyl.temporal.registry import DOMAIN_CLOCKS, expectation
        from sibyl.temporal.wiring import default_providers

        providers = default_providers()
    except Exception as exc:  # noqa: BLE001 — a harness that cannot build its instrument is BROKEN
        print(f"BROKEN: could not build providers: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if not any(p.clock == "event_coverage" for p in providers):
        print(
            "BROKEN: no event_coverage provider — is DB_* set? This must run where Postgres is.",
            file=sys.stderr,
        )
        return 1

    activity = _load_activity(args.activity)
    summary, table, new_false_quiet = replay(
        activity,
        providers=providers,
        expectation_fn=expectation,
        domain_clocks=DOMAIN_CLOCKS,
        expectation_enum=Expectation,
    )

    for domain, s in summary.items():
        print(f"\n{domain}")
        for k, v in s.items():
            print(f"  {k:18s} {v}")

    if args.json_out:
        args.json_out.write_text(
            json.dumps({"summary": summary, "days": table}, indent=2, default=str)
        )
        print(f"\nwrote {args.json_out}")

    if new_false_quiet:
        print(
            "\nDETECTED: NEW FALSE_QUIET — the layer would have hidden real activity "
            "on a day not in KNOWN_RESIDUALS",
            file=sys.stderr,
        )
        return 2
    known = sum(s.get("KNOWN_RESIDUAL", 0) for s in summary.values() if "days" in s)
    print(f"\nclean: no NEW FALSE_QUIET on any mapped domain ({known} known residual(s), listed)")
    return 0


def replay(
    activity: dict[str, dict[date, int]],
    *,
    providers: list,
    expectation_fn,
    domain_clocks: dict,
    expectation_enum,
) -> tuple[dict[str, dict], list[dict], bool]:
    """Walk every day of every domain's span. Pure given its inputs.

    Returns ``(summary, per_day_table, new_false_quiet_found)``. Only a
    FALSE_QUIET that is NOT in ``KNOWN_RESIDUALS`` sets the flag — the gate is
    strict for anything new and honest about what it already knows.
    """
    E = expectation_enum
    table: list[dict] = []
    summary: dict[str, dict] = {}
    new_false_quiet = False

    for domain in sorted(activity):
        if domain not in domain_clocks:
            summary[domain] = {"note": "not mapped in DOMAIN_CLOCKS — skipped"}
            continue
        days = activity[domain]
        lo, hi = min(days), max(days)
        counts = {s.value: 0 for s in E}
        false_quiet: list[str] = []
        known_residual: list[str] = []
        false_dead: list[str] = []
        excluded = 0
        d = lo
        while d <= hi:
            retired = _RETIRED.get(domain)
            if retired is not None and d > retired:
                excluded += 1
                d += timedelta(days=1)
                continue
            n = days.get(d, 0)
            v = expectation_fn(domain, d, providers=providers)
            counts[v.state.value] += 1
            table.append(
                {
                    "domain": domain,
                    "day": d.isoformat(),
                    "rows": n,
                    "verdict": v.state.value,
                    "reason": v.reason,
                }
            )
            if v.state is E.QUIET and n > 0:
                if (domain, d) in KNOWN_RESIDUALS:
                    known_residual.append(d.isoformat())
                else:
                    false_quiet.append(d.isoformat())
            elif v.state is E.ACTIVE and n == 0:
                false_dead.append(d.isoformat())
            d += timedelta(days=1)

        unfalsifiable = counts["active"] == 0
        active_branch = (
            "UNFALSIFIABLE in this window (no ACTIVE day) — see test_synthetic_fixtures.py"
            if unfalsifiable
            else "exercised"
        )
        summary[domain] = {
            "span": f"{lo} .. {hi}",
            "days": sum(counts.values()),
            **counts,
            "FALSE_QUIET": len(false_quiet),
            "KNOWN_RESIDUAL": len(known_residual),
            "FALSE_DEAD": len(false_dead),
            "excluded_retired": excluded,
            "active_branch": active_branch,
            "false_quiet_days": false_quiet[:10],
            "known_residual_days": known_residual[:10],
            "false_dead_days": false_dead[:10],
        }
        new_false_quiet |= bool(false_quiet)

    return summary, table, new_false_quiet


if __name__ == "__main__":
    raise SystemExit(main())
