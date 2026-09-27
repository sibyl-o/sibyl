#!/usr/bin/env python3
"""ADR-026 v1.1.1 (weather): the facts behind M1, M2 and M3, read-only, as one JSON line.

The scorecard (``scripts/verify_release_criteria.sh --v11``) pipes THIS file, as its
checkout's HEAD blob, into gmk's venv (``git show HEAD:scripts/check_v111_weather.py |
ssh gmk ... python -``), so the classifier that runs is the committed one, never a stale
copy on gmk. It reads, with ``default_transaction_read_only=on``:

- the newest ``family_run`` row (``research_verdicts``, stage ``weekly_run``) under the
  PINNED bar-v3 digest. The weekly weather run archives one per run (ADR-026 M1);
- the registry's weather family: each digest, its status, and K (the family trial
  count, retired rows included).

It prints ``{"m1": {...}, "m2": {...}, "m3": {...}, "facts": {...}}``. Each criterion
carries a status (PASS / FAIL / SKIP) and a detail. A read that fails is SKIP, never
FAIL: a probe that could not complete has found nothing (#2378). The pure
:func:`classify` is what the tests drive.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from typing import Any, TypeGuard

#: The bar every M1-M3 row must carry: WEATHER_PROMOTION_BAR_V3's digest, pinned as a
#: literal so a bar change fails a test (tests/unit/scripts/test_check_v111_weather.py)
#: instead of silently re-pinning. A v2 row never counts.
PINNED_BAR_VERSION = "weather-venue-bar-v3"
PINNED_BAR_DIGEST = "046a5e7c3cbda2db"

#: M2's floor: paired events in the judged round. tau's revised ruling (2026-09-27):
#: 10, G2's own pre-registered per-round floor. It IS a relaxation of the old ~30 rows
#: (ADR-026 relaxation (e)): G2's unit is the event, and an event's 5-6 cells are a
#: partition, not independent observations.
M2_MIN_EVENTS = 10
#: The pre-registered family budget.
MIN_K = 12
#: tau's rule (2026-09-26, worded 2026-09-27): no family θ that has been registered and
#: active for 2 or more completed eligible runs has zero scored rounds; one active for
#: fewer is "not yet judged". An eligible run is a baseline round after the θ's
#: registration, the current run included (the record is written after it). The round
#: script registers the family AFTER stamping the run's as_of, so the registering run is
#: never eligible and the first eligible run is the next week's, which scores.
NEVER_SCORED_FAIL_AT_RUNS = 2
#: The registry status a retired family θ carries. Family rows are registered
#: ``experimental`` and retired ``deprecated`` (WeatherTournament.deactivate_challenger);
#: no family row is ever ``active``, so "live" means "not retired".
#: The defect LATCHES (tau, 2026-09-27): a θ that completed 2 or more eligible runs with
#: zero scored rounds FAILs even if it was later retired. The writer stops a retired θ's
#: clock at its ``deactivated_at``; a retired row without one (retired straight in the
#: registry) counts to the run's as_of, the strict direction, and is named.
RETIRED_STATUS = "deprecated"
#: (ii) is PRESENT tense (tau, 2026-09-27, ruling F4): "No family θ that … has zero scored
#: rounds". A non-retired θ that scores later clears it; the latch is about RETIREMENT,
#: since a retired θ can never score again. Making it permanent would change the accepted
#: text and FAIL M1 forever after two thin weeks.
JUDGED_METHODS = ("maxstat", "bonferroni")
#: The newest record must be the newest weekly run's (tau's ruling F2). With no readable
#: weekly round, a record older than a week plus a day's slack is missing.
WEEKLY_RUN_FALLBACK = timedelta(days=8)
#: A record dated more than this ahead of the probe's clock is corrupt (tau, round 3).
FUTURE_SLACK = timedelta(hours=1)
READ_ONLY_GUC = "-c default_transaction_read_only=on"

#: A strict ISO-8601 shape: a row whose as_of fails it sorts LAST instead of aborting the
#: read on a failed cast (tau, round 3). Residual: a shape-valid impossible date (Feb 30)
#: still fails the cast, and the read errors: SKIP, never PASS.
_AS_OF_SHAPE = (
    "^[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])"
    "T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]([.][0-9]+)?(Z|[+-][0-9]{2}:[0-9]{2})?$"
)

_ROW_SQL = f"""
SELECT reason_detail, bar, decided_at, idempotency_key
FROM research_verdicts
WHERE domain = 'weather' AND subject_kind = 'family_run' AND stage = 'weekly_run'
  AND written_by = 'auto:tournament'
  AND bar->>'bar_digest' = %s
ORDER BY CASE
    WHEN reason_detail->>'as_of' ~ '{_AS_OF_SHAPE}'
    THEN (reason_detail->>'as_of')::timestamptz
    ELSE '-infinity'::timestamptz
  END DESC, verdict_id DESC
LIMIT 1
"""


def _r(status: str, detail: str) -> dict[str, str]:
    return {"status": status, "detail": detail}


def _utc(v: Any) -> datetime | None:
    if not isinstance(v, str):
        return None
    try:
        ts = datetime.fromisoformat(v)
    except ValueError:
        return None
    return ts.astimezone(UTC) if ts.tzinfo else ts.replace(tzinfo=UTC)


def _is_int(v: Any) -> TypeGuard[int]:
    return isinstance(v, int) and not isinstance(v, bool)


def _shape_problem(detail: Any) -> str | None:
    """Why a family_run record's reason_detail is not the writer's shape, or None."""
    if not isinstance(detail, dict):
        return "reason_detail is not an object"
    if _utc(detail.get("as_of")) is None:
        return f"as_of {detail.get('as_of')!r} is not an ISO timestamp"
    if not _is_int(detail.get("k")):
        return f"k {detail.get('k')!r} is not an integer"
    family = detail.get("family")
    if not isinstance(family, list):
        return "family is not a list"
    for i, m in enumerate(family):
        if not isinstance(m, dict):
            return f"family[{i}] is not an object"
        if not isinstance(m.get("name"), str):
            return f"family[{i}] name {m.get('name')!r} is not a string"
        if m.get("digest") is not None and not isinstance(m.get("digest"), str):
            return f"family[{i}] ({m['name']}) digest {m.get('digest')!r} is not a string"
        for field in ("n_scored_rounds", "eligible_runs"):
            v = m.get(field)
            if not _is_int(v) or v < 0:
                return f"family[{i}] ({m['name']}) {field} {v!r} is not a non-negative integer"
        j = m.get("judged")
        if j is None:
            continue
        if not isinstance(j, dict):
            return f"family[{i}] ({m.get('name')}) judged is not an object"
        if not isinstance(j.get("method"), str) or _utc(j.get("round_at")) is None:
            return f"family[{i}] ({m.get('name')}) judged has no method or round_at"
        cov = j.get("coverage")
        if not _is_int(j.get("n_events")) or not isinstance(cov, list) or len(cov) != 2:
            return f"family[{i}] ({m.get('name')}) judged n_events/coverage malformed"
        if not all(c is None or (_is_int(c) and c >= 0) for c in cov):
            return f"family[{i}] ({m.get('name')}) judged coverage {cov!r} is not two counts"
    return None


def _stale(as_of: datetime, newest_weekly: Any, now: Any) -> str | None | bool:
    """Why the record is not the newest weekly run's; None when it is; False when there
    is no reference to tell. Two limits (tau, rounds 2-3): the record must not be older
    than the newest weekly baseline round, AND, always, not older than the clock minus
    WEEKLY_RUN_FALLBACK, since a stalled timer leaves an old weekly round readable."""
    weekly = _utc(newest_weekly)
    current = _utc(now)
    if weekly is None and current is None:
        return False
    if current is not None and as_of < current - WEEKLY_RUN_FALLBACK:
        return f"weekly runs stopped (newest record {as_of.isoformat()})"
    if weekly is not None and as_of < weekly:
        return f"the newest weekly round is {weekly.isoformat()}"
    return None


def classify(facts: dict[str, Any]) -> dict[str, dict[str, str]]:
    """M1, M2 and M3 from the probe's facts. Pure: no I/O."""
    if facts.get("error"):
        why = f"the v1.1.1 weather probe could not read: {facts['error']}"
        return {m: _r("SKIP", why) for m in ("m1", "m2", "m3")}
    row = facts.get("row")
    registry = facts.get("registry") or {}
    if row is None:
        why = (
            "no family_run record under bar-v3 yet (the first weekly run that can judge is "
            "the 2nd scored round, Mon 2026-10-12)"
        )
        return {m: _r("FAIL", why) for m in ("m1", "m2", "m3")}
    detail = row.get("reason_detail")
    if isinstance(detail, dict) and detail.get("refused"):
        why = (
            f"run {detail.get('as_of')} refused: {str(detail.get('refused')).replace('_', ' ')} "
            f"({detail.get('detail')})"
        )
        return {m: _r("FAIL", why) for m in ("m1", "m2", "m3")}
    problem = _shape_problem(detail)
    if problem is not None:
        why = f"corrupt family_run record: {problem}"
        return {m: _r("FAIL", why) for m in ("m1", "m2", "m3")}
    as_of = detail["as_of"]
    run_at = _utc(as_of)
    assert run_at is not None  # _shape_problem checked it
    clock = _utc(facts.get("now"))
    if clock is not None and run_at > clock + FUTURE_SLACK:
        why = (
            f"corrupt family_run record: as_of {as_of} is in the future (clock {clock.isoformat()})"
        )
        return {m: _r("FAIL", why) for m in ("m1", "m2", "m3")}
    stale = _stale(run_at, facts.get("newest_weekly_run"), facts.get("now"))
    if stale is False:
        why = (
            "cannot tell whether the record is the newest weekly run's: no weekly round "
            "and no clock"
        )
        return {m: _r("SKIP", why) for m in ("m1", "m2", "m3")}
    if stale:
        why = f"record missing for the newest weekly run: the newest record is {as_of}, and {stale}"
        return {m: _r("FAIL", why) for m in ("m1", "m2", "m3")}
    members = detail["family"]
    k_row = detail["k"]
    by_method = [m for m in members if (m.get("judged") or {}).get("method") in JUDGED_METHODS]
    # N1: a judgement counts only if it is of THIS run's round.
    judged = [m for m in by_method if _utc(m["judged"]["round_at"]) == run_at]
    earlier = [m for m in by_method if m not in judged]
    return {
        "m1": _m1(as_of, members, judged, registry, earlier),
        "m2": _m2(as_of, judged, k_row),
        "m3": _m3(as_of, k_row, facts.get("k_registry")),
    }


def _names(ms: list[dict[str, Any]]) -> str:
    return ", ".join(sorted(str(m.get("name")) for m in ms))


def _m1(
    as_of: Any,
    members: list[dict[str, Any]],
    judged: list[dict[str, Any]],
    registry: dict[str, str],
    earlier: list[dict[str, Any]] | None = None,
) -> dict[str, str]:
    if not registry:
        return _r(
            "FAIL", f"run {as_of}: no registered family θ (the registry's weather family is empty)"
        )
    missing = sorted(set(registry) - {m.get("digest") for m in members})
    never = [m for m in members if m.get("n_scored_rounds") == 0]
    late = [m for m in never if (m.get("eligible_runs") or 0) >= NEVER_SCORED_FAIL_AT_RUNS]
    pending = [m for m in never if m not in late]
    unknown = [
        m for m in never if m.get("status") == RETIRED_STATUS and not m.get("deactivated_at")
    ]
    note = ""
    if pending:
        note = (
            f"; not yet judged (never scored, <{NEVER_SCORED_FAIL_AT_RUNS} eligible runs): "
            f"{_names(pending)}"
        )
    if unknown:
        note += f"; retirement time unknown (clock run to as_of): {_names(unknown)}"
    if earlier:
        note += f"; judged in an earlier run: {_names(earlier)}"
    if missing:
        return _r(
            "FAIL",
            f"run {as_of}: {len(missing)} registry family digest(s) missing from the run "
            f"record: {', '.join(missing)}",
        )
    if late:
        return _r(
            "FAIL",
            f"run {as_of}: family θ never scored in ≥{NEVER_SCORED_FAIL_AT_RUNS} eligible "
            f"runs (a pipeline defect; it latches, retired or not): {_names(late)}{note}",
        )
    if not judged:
        methods = "/".join(JUDGED_METHODS)
        return _r(
            "FAIL",
            f"run {as_of}: no θ judged (method {methods}) among {len(members)} members{note}",
        )
    return _r(
        "PASS",
        f"run {as_of}: {len(judged)} of {len(members)} family θ judged ({_names(judged)}){note}",
    )


def _m2(as_of: Any, judged: list[dict[str, Any]], k: Any) -> dict[str, str]:
    if not judged:
        return _r("FAIL", f"run {as_of}: no judged θ to read inputs from")
    good = [
        m
        for m in judged
        if m["judged"].get("coverage") == [k, k]
        and m["judged"].get("method") == "maxstat"
        and (m["judged"].get("n_events") or 0) >= M2_MIN_EVENTS
    ]
    if good:
        return _r(
            "PASS",
            f"run {as_of}: {_names(good)} judged by max-stat on K/K = {k}/{k} coverage and "
            f"≥{M2_MIN_EVENTS} events",
        )
    why = "; ".join(
        f"{m.get('name')}: coverage {m['judged'].get('coverage')}, method "
        f"{m['judged'].get('method')}, n_events {m['judged'].get('n_events')}"
        for m in judged
    )
    return _r(
        "FAIL",
        f"run {as_of}: no judged θ with coverage [K,K]={k}, max-stat and ≥{M2_MIN_EVENTS} "
        f"events ({why})",
    )


def _m3(as_of: Any, k_row: Any, k_registry: Any) -> dict[str, str]:
    if not isinstance(k_registry, int):
        return _r("SKIP", "the registry's family trial count could not be read")
    if k_row != k_registry or k_registry < MIN_K:
        return _r(
            "FAIL",
            f"run {as_of}: the verdict's K={k_row}, the registry's K={k_registry} (need "
            f"equal and ≥{MIN_K})",
        )
    return _r(
        "PASS",
        f"run {as_of}: K={k_row} equals the registry's family trial count (retired "
        f"included); bar {PINNED_BAR_VERSION}, max-stat bootstrap-t",
    )


def _now() -> datetime:
    """The probe's clock (one seam, so a test can pin it)."""
    return datetime.now(UTC)


def _newest_weekly_run() -> str | None:
    """The newest weekly baseline round instant in the weather tournament's state, or
    None when it cannot be read (the classifier then falls back to the clock)."""
    try:
        from sibyl.research.tournament import _parse_utc
        from sibyl.research.tournament_registry import get_tournament_or_none

        t = get_tournament_or_none("weather")
        if t is None:
            return None
        instants = [
            ts
            for name, spec in t.state.challengers.items()
            if t._is_baseline(name, spec)
            for r in t.rounds_for(name)
            if (ts := _parse_utc(r.round_at)) is not None
        ]
        return max(instants).isoformat() if instants else None
    except Exception:  # noqa: BLE001 — unreadable is None; the clock fallback applies
        return None


def gather() -> dict[str, Any]:
    """The facts, read-only. Any failure is ``{"error": ...}``, never a raise."""
    try:
        opts = os.environ.get("PGOPTIONS", "")
        if READ_ONLY_GUC not in opts:  # APPEND: never trust a preset value to be read-only
            os.environ["PGOPTIONS"] = f"{opts} {READ_ONLY_GUC}".strip()
        from sibyl.db import SibylDatabase
        from sibyl.models.registry import ModelRegistry
        from sibyl.research import weather_predictor as wp

        db = SibylDatabase.from_env()
        rows = db.fetch_all(_ROW_SQL, (PINNED_BAR_DIGEST,))
        row = None
        if rows:
            reason_detail, bar, decided_at, key = rows[0]  # the SELECT's column order
            row = {
                "reason_detail": reason_detail,
                "bar": bar,
                "decided_at": str(decided_at),
                "key": key,
            }
            for k in ("reason_detail", "bar"):
                if isinstance(row[k], str):  # a driver that returns jsonb as text
                    row[k] = json.loads(row[k])
        registry = ModelRegistry()
        family = wp._family_rows(registry)
        return {
            "row": row,
            "registry": {
                (e.metrics or {}).get("config_hash") or f"row:{mid}": e.status
                for mid, e in family.items()
            },  # fmt: skip
            "k_registry": wp.family_trial_count(registry),
            "newest_weekly_run": _newest_weekly_run(),
            "now": _now().isoformat(),
        }
    except Exception as exc:  # noqa: BLE001 — a probe that cannot read is SKIP, never FAIL
        return {"error": f"{type(exc).__name__}: {exc}"}


def main() -> int:
    facts = gather()
    out = {**classify(facts), "facts": facts}
    print(json.dumps(out, default=str, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
