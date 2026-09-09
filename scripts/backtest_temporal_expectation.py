#!/usr/bin/env python3
"""Replay the temporal tri-state over the ledger's history and count disagreements.

Ground truth is `alpha_event_ledger` activity per (domain, civil day), passed
as ``--activity``. THE BASIS OF THAT CSV IS NOT DETECTABLE FROM THE CSV, so the
query that produces it lives here (``--print-truth-sql``) and nowhere else:

    SELECT domain, (predicted_at AT TIME ZONE 'America/New_York')::date AS d, count(*)
    FROM alpha_event_ledger WHERE COALESCE(is_backtest,false)=false GROUP BY 1,2 ORDER BY 1,2

The verdicts are computed for the ET civil day, so the truth must be grouped
on the ET civil day. The first two replays used ``predicted_at::date`` — UTC
on gmk's docker Postgres — and 17 (domain, day) cells flipped between zero
and non-zero when regrouped: every Festina row is written by the Monday 23:00
ET bootstrap, which is TUESDAY in UTC, so replay 2 judged every equities run
against the wrong day. Basis, not precision. For every calendar day in each domain's span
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

WHAT A CLEAN EXIT DOES NOT SAY. A domain whose every replayed day is UNKNOWN
(economics, equities, futures are declared NO_SOURCE_YET) can produce neither
FALSE_QUIET nor FALSE_DEAD, so "0 disagreements" there was a tautology fixed
before any data was read (panel round 1: OpenAI, Kimi). Such a domain is
reported UNVALIDATED on its own line, every run, non-gating: exit 0 means
"the validated domains disagreed with the ledger nowhere", not "these
domains work".

Exit codes: 0 clean, 2 DETECTED (a new FALSE_QUIET, a stale residual, a
broken instrument), 1 BROKEN (could not load or run). This is the legacy
0/1/2 shape, NOT `monitoring/exit_contract.py`'s 0/1/42 — nothing launches
this from a unit yet; adopt 42 when something does.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

#: The ONLY query that may produce ``--activity``. Grouped on the ET civil day,
#: because that is the day the verdicts are computed for. ``predicted_at::date``
#: (UTC on gmk's docker Postgres) is NOT the same thing: Festina's rows are
#: written Monday 23:00 ET, which is Tuesday UTC, and 17 (domain, day) cells
#: flipped between zero and non-zero when the first replays' truth was regrouped.
TRUTH_SQL = (
    "SELECT domain, (predicted_at AT TIME ZONE 'America/New_York')::date AS d, count(*) "
    "FROM alpha_event_ledger WHERE COALESCE(is_backtest,false)=false "
    "GROUP BY 1,2 ORDER BY 1,2"
)

#: Unit disabled 2026-08-29 (task #17). Days after this are not a temporal question.
_RETIRED: dict[str, date] = {"crypto": date(2026, 8, 29)}

#: FALSE_QUIET days that are UNDERSTOOD and accepted, each with its reason.
#:
#: The STOP condition stays strict: a FALSE_QUIET not listed here is a NEW
#: finding and exits 2. Listing one requires naming why the layer cannot see
#: that activity, so the next person to add an entry has to justify it, and a
#: regression cannot hide inside "we knew about that".
#:
#: KEYS ARE ET CIVIL DAYS — the basis of TRUTH_SQL. Replay 2 (UTC-basis truth)
#: left 07-07 and 07-08; replay 4 (ET-basis truth) found 07-06 as a NEW
#: FALSE_QUIET and the gate refused — correctly, because these entries were on
#: the wrong basis. The book's first rows were written 20:00-23:00 ET on Monday
#: 07-06 (07-07 in UTC), series KXNFL — season futures. Same phenomenon, three
#: ET days, corrected here rather than appended to.
#:
#: AN ENTRY IS A PREDICATE, NOT A STRING (panel review, PR #2145, 6 of 6 legs).
#: A reason string is documentation; it cannot fail. So every entry is
#: RE-VALIDATED on every replay: the day must be reached, must still have rows,
#: and current code must still say QUIET. If any of that stops being true —
#: a backfill removed the rows, a fetcher fix changed the verdict — the entry is
#: STALE and the gate exits 2 until someone re-investigates or removes it. A
#: contributor who blesses a real defect with a plausible string therefore
#: only greens the gate while the defect reproduces exactly; the moment the
#: rows or the verdict move, it fires. Each entry also EXPIRES: these three
#: exist only until the phase-2 listings source replaces schedule inference,
#: and `until` makes that a date the gate enforces, not a hope.
#:
#: `until` IS INCLUSIVE: the entry is valid through `until` itself and STALE
#: from the day after (`run_day > until`). The run day is the UTC civil date —
#: named, not the host's local clock — which is up to 5 h AHEAD of the ET day
#: the keys are on, so an entry can expire early, never late: the error
#: direction is the gate firing, the STOP direction. (`sibyl.civil` is not on
#: this branch; when it is, name the basis through it.)
#:
#: A residual whose DOMAIN is absent from the replay — no rows in `--activity`
#: at all, or a domain the registry does not map — is STALE, not skipped: a
#: backfill that removed a domain's rows must not carry its waivers forward
#: unexamined (panel round 1, five legs; the first draft's test locked the
#: skip in).
KNOWN_RESIDUALS: dict[tuple[str, date], tuple[str, date]] = {
    ("nfl", date(2026, 7, 6)): (
        "sibyl-paper-nfl's first-ever rows (ET civil day; 07-07 in UTC): 895 KXNFL "
        "season-futures rows written 20:00-23:00 ET, two months before any scheduled "
        "game. No game schedule gates futures activity; a listed-contracts source "
        "(phase 2) would.",
        date(2026, 12, 31),
    ),
    ("nfl", date(2026, 7, 7)): (
        "same phenomenon as 2026-07-06 (ET civil day): 3,450 KXNFL rows",
        date(2026, 12, 31),
    ),
    ("nfl", date(2026, 7, 8)): (
        "same phenomenon as 2026-07-06 (ET civil day): 1,920 KXNFL rows",
        date(2026, 12, 31),
    ),
}

#: INSTRUMENT FAILURE is `Verdict.broken`, a flag every provider's exception
#: path sets (`sibyl.temporal` rule 3) — never a substring of the reason. The
#: first draft matched `("provider raised ", " unavailable: ")` against prose,
#: and `venue_session.py`'s `"NYSE calendar raised …"` matched neither, so a
#: dead NYSE calendar exited 0 (panel round 1, six legs). Panel review before
#: that (DeepSeek): a provider that dies mid-span turns every later day
#: UNKNOWN and a FALSE_QUIET-only gate exits 0 — the layer validated nothing
#: for that tail and the gate was green. Both are the same hole; the flag
#: closes it structurally.
_UNVALIDATED = "UNVALIDATED: every replayed day was UNKNOWN — this replay tested nothing here"
_UNFALSIFIABLE = "UNFALSIFIABLE in this window (no ACTIVE day) — see test_synthetic_fixtures.py"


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
    ap.add_argument("--activity", type=Path, help="CSV: domain,d,count (see --print-truth-sql)")
    ap.add_argument("--json-out", type=Path, default=None, help="write the full per-day table")
    ap.add_argument(
        "--print-truth-sql",
        action="store_true",
        help="print the ONLY query that may produce --activity (ET civil-day basis), then exit",
    )
    args = ap.parse_args(argv)

    if args.print_truth_sql:
        print(TRUTH_SQL)
        return 0
    if args.activity is None:
        print(
            "BROKEN: --activity is required (generate it with --print-truth-sql)", file=sys.stderr
        )
        return 1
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
    summary, table, gate_fired = replay(
        activity,
        providers=providers,
        expectation_fn=expectation,
        domain_clocks=DOMAIN_CLOCKS,
        expectation_enum=Expectation,
    )

    for domain, s in summary.items():
        print(f"\n{domain}")
        for k, v in s.items():
            print(f"  {k:22s} {v}")

    if args.json_out:
        args.json_out.write_text(
            json.dumps({"summary": summary, "days": table}, indent=2, default=str)
        )
        print(f"\nwrote {args.json_out}")

    mapped = [s for s in summary.values() if "days" in s]
    # Never silent, never gating: a domain this replay could not test is named
    # on every run, so exit 0 cannot be read as "these domains work".
    unvalidated = sorted(d for d, s in summary.items() if "days" in s and not s["validated"])
    if unvalidated:
        print(
            f"\nUNVALIDATED: {', '.join(unvalidated)} — every replayed day UNKNOWN; "
            "no FALSE_QUIET or FALSE_DEAD is possible there and this exit status says "
            "nothing about those domains",
            file=sys.stderr,
        )
    if gate_fired:
        fq = sum(s["FALSE_QUIET"] for s in mapped)
        st = sum(s["STALE_RESIDUAL"] for s in mapped)
        inf = sum(s["INSTRUMENT_FAILURE"] for s in mapped)
        print(
            f"\nDETECTED: new FALSE_QUIET={fq} (would hide activity)  "
            f"stale residual={st} (allowlist entry no longer reproduces, expired, or its "
            f"domain was absent)  "
            f"instrument failure={inf} (a provider broke; those days validated nothing)",
            file=sys.stderr,
        )
        return 2
    known = sum(s["KNOWN_RESIDUAL"] for s in mapped)
    n_validated = len(mapped) - len(unvalidated)
    print(
        f"\nclean: no new FALSE_QUIET, no stale residual, no instrument failure across "
        f"{n_validated} validated domain(s) ({known} known residual(s) reproduced and listed; "
        f"{len(unvalidated)} domain(s) UNVALIDATED, listed above)"
    )
    return 0


def replay(
    activity: dict[str, dict[date, int]],
    *,
    providers: list,
    expectation_fn,
    domain_clocks: dict,
    expectation_enum,
    today: date | None = None,
) -> tuple[dict[str, dict], list[dict], bool]:
    """Walk every day of every domain's span. Pure given its inputs.

    Returns ``(summary, per_day_table, gate_fired)``. The gate fires on any of:

    * a NEW FALSE_QUIET — QUIET on a day with rows, not in ``KNOWN_RESIDUALS``;
    * a STALE residual — a ``KNOWN_RESIDUALS`` entry that was not observed
      exactly as (QUIET, rows > 0) this run, is past its ``until`` (inclusive:
      valid through ``until``, stale the day after), or whose domain this
      replay never reached at all. An allowlist entry is a predicate; if it
      stops reproducing, or cannot be checked, it must be re-investigated, not
      inherited;
    * an INSTRUMENT FAILURE — a verdict flagged ``broken`` (a provider raised,
      was missing, or answered for the wrong clock). A dead provider must not
      turn a domain's tail UNKNOWN and leave the gate green.

    FALSE_DEAD and declared UNKNOWNs are reported, never gate. A domain whose
    every replayed day is UNKNOWN is marked UNVALIDATED (``validated: False``)
    — reported, never gating, never silent.
    """
    E = expectation_enum
    # The UTC civil date, named. Not `date.today()` (the host's zone, unnamed
    # — gmk is ET, a laptop may not be) and not `sibyl.civil` (not on this
    # branch). UTC runs up to 5 h ahead of the ET day the residual keys are
    # on, so an `until` can only expire EARLY — toward the gate firing.
    run_day = today or datetime.now(UTC).date()
    table: list[dict] = []
    summary: dict[str, dict] = {}
    gate_fired = False
    judged: set[str] = set()

    for domain in sorted(activity):
        if domain not in domain_clocks:
            summary[domain] = {"note": "not mapped in DOMAIN_CLOCKS — skipped"}
            continue
        judged.add(domain)
        days = activity[domain]
        lo, hi = min(days), max(days)
        counts = {s.value: 0 for s in E}
        false_quiet: list[str] = []
        observed_residual: set[date] = set()
        false_dead: list[str] = []
        instrument_failure: list[str] = []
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
                    observed_residual.add(d)
                else:
                    false_quiet.append(d.isoformat())
            elif v.state is E.ACTIVE and n == 0:
                false_dead.append(d.isoformat())
            elif v.state is E.UNKNOWN and v.broken:
                instrument_failure.append(d.isoformat())
            d += timedelta(days=1)

        # Re-validate every residual declared for this domain against what this
        # run actually observed. Not observed as (QUIET, rows>0), or expired ->
        # STALE. A predicate that no longer holds is a finding, not a pass.
        stale: list[str] = []
        for (dom, rd), (_reason, until) in KNOWN_RESIDUALS.items():
            if dom != domain:
                continue
            reasons: list[str] = []
            if run_day > until:
                reasons.append(f"expired {until.isoformat()}")
            if rd not in observed_residual:
                reasons.append("not reproduced: rows gone or verdict changed")
            if reasons:
                stale.append(f"{rd.isoformat()} ({'; '.join(reasons)})")

        n_days = sum(counts.values())
        all_unknown = n_days == 0 or counts["unknown"] == n_days
        if all_unknown:
            active_branch = _UNVALIDATED
        elif counts["active"] == 0:
            active_branch = _UNFALSIFIABLE
        else:
            active_branch = "exercised"
        summary[domain] = {
            "span": f"{lo} .. {hi}",
            "days": n_days,
            **counts,
            "FALSE_QUIET": len(false_quiet),
            "KNOWN_RESIDUAL": len(observed_residual),
            "STALE_RESIDUAL": len(stale),
            "INSTRUMENT_FAILURE": len(instrument_failure),
            "FALSE_DEAD": len(false_dead),
            "excluded_retired": excluded,
            "validated": not all_unknown,
            "active_branch": active_branch,
            "false_quiet_days": false_quiet[:10],
            "known_residual_days": sorted(x.isoformat() for x in observed_residual)[:10],
            "stale_residuals": stale[:10],
            "instrument_failure_days": instrument_failure[:10],
            "false_dead_days": false_dead[:10],
        }
        gate_fired |= bool(false_quiet) or bool(stale) or bool(instrument_failure)

    # A residual for a domain this run never judged — absent from --activity,
    # or unmapped — is STALE. The waiver cannot be re-validated, and a waiver
    # that cannot be checked must not green the gate (five legs, round 1).
    absent: dict[str, list[str]] = defaultdict(list)
    for (dom, rd), (_reason, until) in KNOWN_RESIDUALS.items():
        if dom in judged:
            continue
        why = "domain absent from the replay: cannot re-validate"
        if run_day > until:
            why = f"expired {until.isoformat()}; {why}"
        absent[dom].append(f"{rd.isoformat()} ({why})")
    for dom, entries in sorted(absent.items()):
        note = (
            "not mapped in DOMAIN_CLOCKS" if dom in activity else "absent from --activity"
        ) + " — its residuals could not be re-validated"
        summary[dom] = {
            "days": 0,
            **{s.value: 0 for s in E},
            "FALSE_QUIET": 0,
            "KNOWN_RESIDUAL": 0,
            "STALE_RESIDUAL": len(entries),
            "INSTRUMENT_FAILURE": 0,
            "FALSE_DEAD": 0,
            "excluded_retired": 0,
            "validated": False,
            "active_branch": f"ABSENT ({note})",
            "note": note,
            "stale_residuals": sorted(entries)[:10],
        }
        gate_fired = True

    return summary, table, gate_fired


if __name__ == "__main__":
    raise SystemExit(main())
