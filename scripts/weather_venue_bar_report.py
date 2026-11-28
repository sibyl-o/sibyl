#!/usr/bin/env python3
"""Bar v4 (``weather-venue-bar-v4``): a READ-ONLY report against PG. Prints; writes nothing.

Bar v4 is NOT registered and NOT wired: no systemd unit runs this, and the weekly
``sibyl-tournament-round@weather`` run (bar v3) never imports it. It reads, with
``default_transaction_read_only=on``:

- the post-epoch ``weather_baseline`` record-only cohort (``alpha_event_ledger``): each
  event's decision pass (the latest before 10:00 local on the target day), its legs'
  P(YES), bid, ask and ``quote_observed_at``;
- every leg the venue listed for those events, and their first decided ``venue_result``
  (``venue_determination``), as of ``--as-of``.

It scores what every weekly bar-v4 run scores (θ⁰, the v3 family's 12 points RAW, the two
near-copy controls) through ``sibyl.research.weather_venue_bar.score_run`` with the only
fill check that exists, ``RecorderNotBuilt``: every event is ``recorder_unavailable``, so
the look is VOID and no P&L statistic is computed. What it reports is outcome-free: the
population and its exclusions as X of N, the leg funnel, θ⁰'s and the controls'
selections (control 6), and the copy diagnostic's inputs (build item 2).

    PGOPTIONS='-c default_transaction_read_only=on' uv run python \\
        scripts/weather_venue_bar_report.py [--as-of ISO] [--json PATH]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any, Protocol

READ_ONLY_GUC = "-c default_transaction_read_only=on"

_COHORT_SQL = """
    SELECT contract_id, event_ticker, predicted_at, predicted_prob, side,
           quote_bid_cents, quote_ask_cents, quote_observed_at
      FROM alpha_event_ledger
     WHERE domain = 'weather'
       AND strategy = %s
       AND record_only
       AND NOT COALESCE(quarantined, FALSE)
       AND NOT is_backtest
       AND predicted_at >= %s
       AND predicted_at < %s
"""

_LEGS_SQL = """
    SELECT DISTINCT requested_ticker AS ticker
      FROM venue_determination
     WHERE domain = 'weather'
       AND requested_ticker LIKE ANY(%s)
       AND fetched_at <= %s
"""


def _determinations_sql() -> str:
    from sibyl.reality.determination_store import _USABLE_SQL

    return f"""
    SELECT d.requested_ticker AS ticker, d.venue_result, d.venue_status, d.fetched_at
      FROM venue_determination d
     WHERE d.domain = 'weather'
       AND d.requested_ticker = ANY(%s)
       AND d.fetched_at <= %s
       AND {_USABLE_SQL}
"""


class _Db(Protocol):
    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = ...
    ) -> list[dict[str, Any]]: ...


def load(db: _Db, *, start: datetime, end: datetime, as_of: datetime) -> dict[str, Any]:
    """The rows ``build_events`` needs, read-only: the cohort predicted in
    ``[start, end)``, the venue's listed legs and every usable capture of them as of
    ``as_of``."""
    from sibyl.research.weather_fitness import COHORT_STRATEGY, _kalshi_event, _like_prefix

    cohort = db.fetch_all_dicts(_COHORT_SQL, (COHORT_STRATEGY, start, end))
    venue_events = sorted({_kalshi_event(str(r["contract_id"])) for r in cohort})
    legs_by_event: dict[str, set[str]] = {}
    if venue_events:
        rows = db.fetch_all_dicts(_LEGS_SQL, ([_like_prefix(e) for e in venue_events], as_of))
        for r in rows:
            t = str(r.get("ticker") or "")
            if t:
                legs_by_event.setdefault(_kalshi_event(t), set()).add(t)
    tickers = {str(r["contract_id"]) for r in cohort}
    for legs in legs_by_event.values():
        tickers |= legs
    dets = db.fetch_all_dicts(_determinations_sql(), (sorted(tickers), as_of)) if tickers else []
    return {"cohort": cohort, "venue_legs": legs_by_event, "determinations": dets}


def _xn(x: int, n: int) -> str:
    return f"{x} of {n}"


def render(report: Any, *, bar: Any, build_excluded: Mapping[str, int], as_of: datetime) -> str:
    """The report as text."""
    from sibyl.research import weather_venue_bar as vb
    from sibyl.research.weather_venue_bounds import dates_needed, range_term_cents
    from sibyl.research.weather_venue_sim import PLANNING_DESIGN_DELTA_CENTS
    from sibyl.research.weather_venue_spec import VENUE_PNL_GATE_V1 as SPEC

    pop = report.pop
    lines = [
        f"bar {bar.version} digest {bar.digest()} (NOT REGISTERED, NOT IN FORCE)",
        f"spec {report.spec_version} digest {report.spec_digest} registrable={report.registrable}",
        f"as_of {as_of.isoformat()}  look_at {report.look_at}  K_cum {report.k_cum}",
        "registration blockers:",
        *[f"  - {b}" for b in report.blockers],
        "",
        f"candidate events: {pop.n_candidates}"
        + (f"  (rows not formed into events: {dict(build_excluded)})" if build_excluded else ""),
    ]
    for reason in vb.EVENT_EXCLUSION_ORDER:
        if pop.excluded.get(reason):
            lines.append(f"  excluded {reason}: {_xn(pop.excluded[reason], pop.n_candidates)}")
    lines += [
        f"  otherwise-eligible (before the recorder check): "
        f"{_xn(pop.n_otherwise_eligible, pop.n_candidates)}",
        f"  scored: {_xn(len(pop.scored), pop.n_candidates)} on {report.n_dates} target dates; "
        f"per city {dict(sorted(report.city_counts.items()))}",
    ]
    le = report.legs_eligible
    lines += [
        "legs of the otherwise-eligible events:",
        f"  venue legs listed or priced: {le.venue_legs}; recorded at the decision pass: "
        f"{_xn(le.pass_legs, le.venue_legs)}",
        f"  quotable (two-sided, 1 <= bid < ask <= 99): {_xn(le.quotable, le.venue_legs)}; "
        f"dropped (not quotable at the pass): {_xn(le.dropped_venue_legs, le.venue_legs)}",
    ]
    for reason, n in sorted(le.not_quotable.items()):
        lines.append(f"    not quotable {reason}: {_xn(n, le.pass_legs)} pass legs")
    for reason, n in sorted(le.not_tradable.items()):
        lines.append(f"    quotable but not tradable {reason}: {_xn(n, le.quotable)} quotable legs")
    lines.append(
        f"  legs whose later decided fetch disagrees with the first: {le.later_disagreements}"
    )
    rt = range_term_cents(report.n_dates, report.k_cum, SPEC)
    need = dates_needed(PLANNING_DESIGN_DELTA_CENTS, report.k_cum, SPEC)
    lines += [
        "",
        f"LOOK: {report.look_status} {report.look_code}: {report.look_detail}",
        f"  range term at n={report.n_dates} dates, K_cum={report.k_cum}: "
        + ("n/a" if rt is None else f"{rt:.2f}¢")
        + f"; at the PLANNING design Δ {PLANNING_DESIGN_DELTA_CENTS}¢ the look needs {need} dates",
        f"  control 6 (θ⁰ selects nothing, control verdict FAIL): "
        f"{'HOLDS' if vb.theta0_control_holds(report) else 'BROKEN'}; run_void={report.run_void}",
        "",
        "θ (outcome-free selections on the otherwise-eligible events; P&L on scored events)",
        f"  {'name':<34} {'role':<15} {'sel':>9} {'mean|100p-mid|':>14} {'share=nc':>8} "
        f"{'traded':>6} {'status':<12} code",
    ]
    n_elig = pop.n_otherwise_eligible
    for r in report.records:
        dev = "-" if r.mean_abs_dev_cents is None else f"{r.mean_abs_dev_cents:.2f}¢"
        share = "-" if r.share_matching_near_copy is None else f"{r.share_matching_near_copy:.3f}"
        lines.append(
            f"  {r.name:<34} {r.role:<15} {_xn(r.n_selected_eligible, n_elig):>9} {dev:>14} "
            f"{share:>8} {r.n_traded:>6} {r.status:<12} {r.code}"
            + (f" control_verdict={r.control_verdict}" if r.control_verdict else "")
        )
    return "\n".join(lines)


def _jsonable(report: Any) -> dict[str, Any]:
    pop = report.pop
    return {
        "spec_version": report.spec_version,
        "spec_digest": report.spec_digest,
        "registrable": report.registrable,
        "blockers": report.blockers,
        "look": [report.look_status, report.look_code, report.look_detail],
        "run_void": report.run_void,
        "k_cum": report.k_cum,
        "n_candidates": pop.n_candidates,
        "excluded": dict(pop.excluded),
        "n_otherwise_eligible": pop.n_otherwise_eligible,
        "n_scored": len(pop.scored),
        "legs_eligible": asdict(report.legs_eligible),
        "records": [
            {
                k: v
                for k, v in asdict(r).items()
                if k not in ("eb", "clust", "construction")
            }
            | {"construction": asdict(r.construction)}
            for r in report.records
        ],
    }


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Bar v4 read-only report (prints only)")
    ap.add_argument("--as-of", help="UTC ISO instant; default now")
    ap.add_argument("--json", help="also write the report's JSON here")
    args = ap.parse_args(argv)
    opts = os.environ.get("PGOPTIONS", "")
    if READ_ONLY_GUC not in opts:  # APPEND: never trust a preset value to be read-only
        os.environ["PGOPTIONS"] = f"{opts} {READ_ONLY_GUC}".strip()

    from sibyl.db import SibylDatabase
    from sibyl.research import weather_venue_bar as vb
    from sibyl.research.tournament import WEATHER_PROMOTION_BAR_V4
    from sibyl.research.weather_fitness import WEATHER_FITNESS_EPOCH_UTC

    as_of = datetime.fromisoformat(args.as_of) if args.as_of else datetime.now(UTC)
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=UTC)
    db = SibylDatabase.from_env()
    rows = load(db, start=WEATHER_FITNESS_EPOCH_UTC, end=as_of, as_of=as_of)
    events, build_excluded = vb.build_events(
        rows["cohort"],
        venue_legs=rows["venue_legs"],
        determinations=rows["determinations"],
        as_of=as_of,
    )
    report = vb.score_run(
        events,
        vb.weekly_thetas(),
        fill=vb.RecorderNotBuilt(),
        look_at=as_of.isoformat(),
        matrix_tag=f"{WEATHER_PROMOTION_BAR_V4.version}|decision=latest_pass_before_10_local",
        # NOTIONAL: bar v4 is not registered; the fitness epoch stands in.
        registered_at=WEATHER_FITNESS_EPOCH_UTC,
        r2_verdict=None,
    )
    print(f"cohort rows read: {len(rows['cohort'])}; determinations read: {len(rows['determinations'])}")
    print(render(report, bar=WEATHER_PROMOTION_BAR_V4, build_excluded=build_excluded, as_of=as_of))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(_jsonable(report), fh, indent=1, default=str)
    return 0 if vb.theta0_control_holds(report) else 2


if __name__ == "__main__":
    sys.exit(main())
