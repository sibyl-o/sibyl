#!/usr/bin/env python3
"""ADR-026 v1.1.1 (weather): the facts behind M1-M4, read-only, as one JSON line.

The scorecard (``scripts/verify_release_criteria.sh --v11``) pipes THIS file, as its
checkout's HEAD blob, into gmk's venv (``git show HEAD:scripts/check_v111_weather.py |
ssh gmk ... python -``), so the classifier that runs is the committed one, never a stale
copy on gmk. It reads, with ``default_transaction_read_only=on``:

- the ``family_run`` rows (``research_verdicts``, stage ``weekly_run``) under the PINNED
  bar-v3 digest, the newest run picked in Python (:func:`pick_run`). The weekly weather
  run archives one per run (ADR-026 M1);
- the registry's weather family: each digest, its status, and K (the family trial
  count, retired rows included);
- for M4, each bar-v3 paired-gate promotion (the ``auto_promote`` PASS rows the
  tournament writes), its trial frozen at the flip (``promotion_trial_registry``), and
  its FIRST archived look-1 record (the canary writes it once per trial). For a look-1
  PASS it recomputes look-1 from the ledger with S2′'s stateless
  ``weather_live_comparison`` and compares the window and the event set: a mismatch is
  DRIFT, never a re-decision.

It prints ``{"m1": {...}, "m2": {...}, "m3": {...}, "m4": {...}, "facts": {...}}``. Each criterion
carries a status (PASS / FAIL / SKIP) and a detail. A read that fails is SKIP, never
FAIL: a probe that could not complete has found nothing (#2378). The pure
:func:`classify` is what the tests drive.
"""

from __future__ import annotations

import json
import os
import re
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
#: The newest record must be the newest weekly run's (tau's ruling F2): no older than the
#: newest weekly baseline round, AND, always (round 3), no older than the clock minus a
#: week plus a day's slack, since a stalled timer leaves an old weekly round readable.
WEEKLY_RUN_FALLBACK = timedelta(days=8)
#: A record dated more than this ahead of the probe's clock is corrupt (tau, round 3).
FUTURE_SLACK = timedelta(hours=1)
READ_ONLY_GUC = "-c default_transaction_read_only=on"
#: The writer's refusal tombstone carries this reason_code prefix (tau, round 4): any
#: code under it, e.g. ``refused:no_baseline_round``, reads as a refused run.
REFUSED_PREFIX = "refused:"
#: judged.coverage is ``[n_digests, k]`` (weather_paired_gate._round_record). n_digests is
#: None when the round had no family matrix (methods "none" and "bonferroni"); k is None
#: only when K was unreadable (method "none"). "maxstat" always has both. Per method,
#: which element may be None; a None anywhere else is not the writer's record.
_COVERAGE_NONE_OK = {"none": (True, True), "bonferroni": (True, False)}

#: M4 (ADR-026 Amendment 2026-09-26): S2′'s look-1 metric and the only look-1 verdict
#: that confirms (weather_live_gate.WEATHER_LIVE_METRIC_KIND; live_confirmation.
#: PASS_SUPERIORITY). Pinned as literals and compared with the modules by a test.
M4_METRIC = "weather_event_brier_look1"
LOOK1_PASS = "pass_superiority"
#: The paired gate's stable code on a bar-v3 promotion. The ``reason_code`` column holds
#: the gate's display text; the code is in ``reason_detail.paired_gate.code``.
PAIRED_GATE_PASS = "paired_gate_pass"

#: Every WHERE-matched row, with NO cast (tau, round 4). The order and each row's validity
#: are decided in Python (:func:`pick_run`): a cast in SQL either aborts the read on a bad
#: value or, guarded, sorts the bad row away behind an older valid one. The row carries
#: the DATABASE's JSON type of reason_detail (tau, round 6): the driver has already decoded
#: jsonb, so a jsonb string whose text is an object must never be decoded a second time.
_ROWS_SQL = """
SELECT verdict_id, reason_code, jsonb_typeof(reason_detail), reason_detail, bar, decided_at,
       idempotency_key
FROM research_verdicts
WHERE domain = 'weather' AND subject_kind = 'family_run' AND stage = 'weekly_run'
  AND written_by = 'auto:tournament'
  AND bar->>'bar_digest' = %s
ORDER BY verdict_id DESC
"""


#: Each gate promotion with the registry version its flip read (``model_version``) and the
#: id of the live trial frozen AT the flip (``trial_id``, stamped only when the flip froze
#: one: PR-B round 3). The chain promotion -> trial -> look-1 is bound to THAT trial, never
#: to the model or its version alone: a trial registered later, even at the same version,
#: has no promotion naming it.
_PROMOTIONS_SQL = f"""
SELECT subject_id, reason_detail->>'model_id', reason_detail->>'model_version',
       reason_detail->>'trial_id', decided_at
FROM research_verdicts
WHERE domain = 'weather' AND stage = 'auto_promote' AND outcome = 'PASS'
  AND written_by = 'auto:tournament'
  AND reason_detail->'paired_gate'->>'code' = '{PAIRED_GATE_PASS}'
  AND bar->>'bar_digest' = %s
ORDER BY decided_at, verdict_id
"""

#: THIS promotion's trial: the id its flip stamped, confirmed to be this model at this
#: version on S2′'s metric (``trial_id`` is the primary key, so at most one row).
_TRIAL_SQL = f"""
SELECT model_version, registered_at, min_n, incumbent_id, incumbent_version
FROM promotion_trial_registry
WHERE trial_id = %s AND model_id = %s AND model_version = %s AND domain = 'weather'
  AND metric_kind = '{M4_METRIC}'
"""

#: The canary's writer label and stage on the look-1 record: the archive copy RSI S3a-1's
#: store writes (``look1_decisions.record_first``), which is the LIVE writer since RSI
#: S3a-2a (the single-look canary's record; S2''s ``retrain_loop._archive_look1`` was
#: retired with its block). Pinned against the probe by a test.
LOOK1_WRITER = "auto:canary"
LOOK1_STAGE = "live_look1"

#: The FIRST archived look-1 of a trial, carrying the database's JSON type of its
#: reason_detail: a jsonb string holding a record's text is a string, never a record.
_LOOK1_SQL = f"""
SELECT outcome, reason_code, jsonb_typeof(reason_detail), reason_detail, decided_at
FROM research_verdicts
WHERE idempotency_key = %s AND written_by = '{LOOK1_WRITER}' AND stage = '{LOOK1_STAGE}'
  AND domain = 'weather'
ORDER BY decided_at, verdict_id
LIMIT 1
"""


def look1_key(model_id: str, version: int) -> str:
    """The canary's per-trial key for the first look-1 record
    (``look1_decisions.decision_key``, the store's and its archive copy's). It names a trial by
    (model_id, version) alone: safe because a trial's natural key (model_id, model_version,
    domain, metric_kind) is UNIQUE (migration 044), and the metric is S2′'s, so one key is
    one trial."""
    return f"live_look1:{M4_METRIC}:{model_id}:v{int(version)}"


def _r(status: str, detail: str) -> dict[str, str]:
    return {"status": status, "detail": detail}


def _instant(v: Any) -> datetime | None:
    """An aware UTC instant from a driver's datetime or its text, else None. A naive
    datetime is read as UTC (the database hands timestamptz back aware; a naive one is a
    cast's or a test's). Never raises: a datetime at the calendar's edge whose offset
    carries it past year 1 or 9999 in UTC (``0001-01-01T00:00:00+01:00``) is None, as
    :func:`_utc` makes the same text None (tau, round 6: it crashed the WHOLE
    classification, a genuine PASS beside it included)."""
    if isinstance(v, datetime):
        try:
            return v.astimezone(UTC) if v.tzinfo else v.replace(tzinfo=UTC)
        except (OverflowError, ValueError):
            return None
    return _utc(v)


def _utc(v: Any) -> datetime | None:
    """The one timestamp parser: an aware UTC instant, or None for anything that is not
    one. Never raises: a date past the calendar's edge after its offset ("9999-12-31T23:59:59
    -05:00") overflows, and that is None too (tau, round 4)."""
    if not isinstance(v, str):
        return None
    try:
        ts = datetime.fromisoformat(v)
        return ts.astimezone(UTC) if ts.tzinfo else ts.replace(tzinfo=UTC)
    except (ValueError, OverflowError):
        return None


def _canonical_utc(v: Any) -> datetime | None:
    """A record's as_of as the WRITER writes it, or None (tau, round 5). The round script
    stamps a run with ``datetime.now(UTC).isoformat()`` or ``_as_of_utc`` (both a UTC
    instant's isoformat), so a valid as_of is a str whose UTC isoformat() is itself. Every
    other form is malformed, however it parses: an offset ``+00:60`` that fromisoformat
    normalises, "Z", a naive or space-separated stamp, ``.000000``, a JSON number."""
    ts = _utc(v)
    return ts if ts is not None and ts.isoformat() == v else None


def _is_int(v: Any) -> TypeGuard[int]:
    return isinstance(v, int) and not isinstance(v, bool)


def _shape_problem(detail: Any) -> str | None:
    """Why a family_run record's reason_detail is not the writer's shape, or None."""
    if not isinstance(detail, dict):
        return "reason_detail is not an object"
    if _canonical_utc(detail.get("as_of")) is None:
        return (
            f"as_of {detail.get('as_of')!r} is not an ISO timestamp in the writer's canonical "
            "UTC form"
        )
    if not _is_int(detail.get("k")) or detail["k"] < 0:
        return f"k {detail.get('k')!r} is not a non-negative integer"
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
        if not isinstance(m.get("status"), str):
            return f"family[{i}] ({m['name']}) status {m.get('status')!r} is not a string"
        if m.get("deactivated_at") is not None and not isinstance(m.get("deactivated_at"), str):
            return (
                f"family[{i}] ({m['name']}) deactivated_at {m.get('deactivated_at')!r} is "
                "neither null nor a string"
            )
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
        n_events = j.get("n_events")
        if not _is_int(n_events) or n_events < 0 or not isinstance(cov, list) or len(cov) != 2:
            return f"family[{i}] ({m.get('name')}) judged n_events/coverage malformed"
        none_ok = _COVERAGE_NONE_OK.get(j["method"], (False, False))
        pairs = zip(cov, none_ok, strict=True)
        if not all((c is None and ok) or (_is_int(c) and c >= 0) for c, ok in pairs):
            return (
                f"family[{i}] ({m.get('name')}) judged coverage {cov!r} is not the writer's "
                f"for method {j['method']!r}"
            )
    return None


def _stale(as_of: datetime, newest_weekly: Any, current: datetime) -> str | None:
    """Why the record is not the newest weekly run's, or None when it is. Two limits (tau,
    rounds 2-3): ALWAYS no older than the clock minus WEEKLY_RUN_FALLBACK, since a stalled
    timer leaves an old weekly round readable; and no older than the newest weekly
    baseline round, when that can be read. Differences, never ``current - FALLBACK``: a
    clock at year 1 would overflow (tau, round 5)."""
    if current - as_of > WEEKLY_RUN_FALLBACK:
        return f"weekly runs stopped (newest record {as_of.isoformat()})"
    weekly = _utc(newest_weekly)
    if weekly is not None and as_of < weekly:
        return (
            f"record missing for the newest weekly run: the newest record is "
            f"{as_of.isoformat()}, and the newest weekly round is {weekly.isoformat()}"
        )
    return None


def _refusal(row: dict[str, Any], detail: Any) -> str | None:
    """Why the row is the writer's refusal tombstone, or None when it is a run's record.

    A ``refused:`` reason_code, or a ``refused`` key of ANY value, is a tombstone (tau,
    round 4): an empty or null ``refused`` beside a PASS-shaped family must never read as
    a run. Every code under the prefix flows through with no probe change."""
    code = row.get("reason_code")
    by_code = (
        code[len(REFUSED_PREFIX) :]
        if isinstance(code, str) and code.startswith(REFUSED_PREFIX)
        else None
    )
    by_key = isinstance(detail, dict) and "refused" in detail
    if by_code is None and not by_key:
        return None
    d = detail if isinstance(detail, dict) else {}
    reason = by_code or d.get("refused")
    return (
        f"run {d.get('as_of')} refused: "
        f"{str(reason or 'no reason recorded').replace('_', ' ')} ({d.get('detail')})"
    )


def classify(facts: dict[str, Any]) -> dict[str, dict[str, str]]:
    """M1-M4 from the probe's facts. Pure: no I/O. M4 is attached HERE, once, so no
    M1-M3 branch can drop it: the scorecard keeps only a probe line carrying all four,
    and two PR-B restacks each brought in early returns without it."""
    if facts.get("error"):
        why = f"the v1.1.1 weather probe could not read: {facts['error']}"
        return {m: _r("SKIP", why) for m in ("m1", "m2", "m3", "m4")}
    return {**_classify_m123(facts), "m4": classify_m4(facts.get("m4"))}


def _classify_m123(facts: dict[str, Any]) -> dict[str, dict[str, str]]:
    """M1, M2 and M3 from the probe's facts, past the read error. Pure: no I/O."""
    corrupt = facts.get("corrupt_row")
    if corrupt:
        newer = corrupt.get("newer_than")
        what = corrupt.get("why") or f"has as_of {corrupt.get('as_of')!r}, which is not a timestamp"
        why = f"corrupt family_run record: verdict {corrupt.get('verdict_id')} {what}" + (
            ""
            if newer is None
            else f"; it was written after the newest readable record (verdict {newer}), "
            "which cannot stand in for it"
        )
        return {m: _r("FAIL", why) for m in ("m1", "m2", "m3")}
    row = facts.get("row")
    registry = facts.get("registry") or {}
    if row is None:
        why = (
            "no family_run record under bar-v3 yet (the first weekly run that can judge is "
            "the 2nd scored round, Mon 2026-10-12)"
        )
        return {m: _r("FAIL", why) for m in ("m1", "m2", "m3")}
    detail = row.get("reason_detail")
    refused = _refusal(row, detail)
    if refused is not None:
        return {m: _r("FAIL", refused) for m in ("m1", "m2", "m3")}
    problem = _shape_problem(detail)
    if problem is not None:
        why = f"corrupt family_run record: {problem}"
        return {m: _r("FAIL", why) for m in ("m1", "m2", "m3")}
    as_of = detail["as_of"]
    run_at = _utc(as_of)
    assert run_at is not None  # _shape_problem checked it
    clock = _utc(facts.get("now"))
    if clock is None:
        # gather() always supplies one; without it both age guards would be skipped, so
        # the classifier refuses (tau, round 4).
        why = (
            f"no readable clock (now={facts.get('now')!r}): the record's age cannot be "
            f"checked, so run {as_of} is not judged"
        )
        return {m: _r("FAIL", why) for m in ("m1", "m2", "m3")}
    # A difference, never ``clock + FUTURE_SLACK``: a clock at 9999-12-31 would overflow.
    if run_at - clock > FUTURE_SLACK:
        why = (
            f"corrupt family_run record: as_of {as_of} is in the future (clock {clock.isoformat()})"
        )
        return {m: _r("FAIL", why) for m in ("m1", "m2", "m3")}
    # With no readable weekly round only the 8-day clock check decided freshness; M1 says
    # so (tau, round 5), not only facts.newest_weekly_run = null.
    clock_only = (
        ""
        if _utc(facts.get("newest_weekly_run")) is not None
        else "; weekly reference unreadable; clock-only 8-day check"
    )
    stale = _stale(run_at, facts.get("newest_weekly_run"), clock)
    if stale is not None:
        out = {m: _r("FAIL", stale) for m in ("m1", "m2", "m3")}
        out["m1"] = _r("FAIL", stale + clock_only)
        return out
    members = detail["family"]
    k_row = detail["k"]
    by_method = [m for m in members if (m.get("judged") or {}).get("method") in JUDGED_METHODS]
    # N1: a judgement counts only if it is of THIS run's round.
    judged = [m for m in by_method if _utc(m["judged"]["round_at"]) == run_at]
    earlier = [m for m in by_method if m not in judged]
    m1 = _m1(as_of, members, judged, registry, earlier)
    return {
        "m1": _r(m1["status"], m1["detail"] + clock_only),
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


def _as_object(detail_type: Any, value: Any) -> tuple[dict[str, Any] | None, str]:
    """reason_detail as the object the DATABASE typed it, or None and why not (tau, round 6).

    ``detail_type`` is ``jsonb_typeof(reason_detail)``. Anything but ``object`` is malformed,
    whatever the value decodes to: psycopg2 has already decoded the jsonb, so a jsonb STRING
    holding object text reaches here as a str, and decoding it again would forge a record.
    A str is decoded only when the database says ``object``: a driver that returns jsonb as
    text."""
    if detail_type != "object":
        kind = "missing (SQL NULL)" if detail_type is None else f"a JSON {detail_type}"
        return None, f"has a reason_detail that is {kind}, not a JSON object"
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = None
    if isinstance(value, dict):
        return value, ""
    return (
        None,
        "has a reason_detail the database types as an object, but not a JSON object as read",
    )


def pick_run(rows: list[Any]) -> dict[str, Any]:
    """The record M1-M3 read, from every WHERE-matched row (tau, rounds 4-6). Pure.

    Each row is judged ON ITS OWN. A row is valid when the database types its
    reason_detail as a JSON object (:func:`_as_object`) and its as_of is the writer's
    canonical UTC stamp (:func:`_canonical_utc`); valid rows are ordered by that instant,
    then by verdict_id (a later write of the same run). A malformed row written AFTER the
    chosen row (a larger verdict_id), or with no valid row at all, is returned as
    ``corrupt_row``: the newest write is unreadable, and an older record must not stand in
    for it. A malformed row written before the chosen one is history, and is ignored; it
    never fails the whole read."""
    valid: list[tuple[datetime, Any, dict[str, Any]]] = []
    bad: list[tuple[Any, Any, str]] = []
    for verdict_id, reason_code, detail_type, raw_detail, bar, decided_at, key in rows:
        detail, why = _as_object(detail_type, raw_detail)
        if detail is None:
            bad.append((verdict_id, None, why))
            continue
        as_of = detail.get("as_of")
        ts = _canonical_utc(as_of)
        if ts is None:
            why = (
                f"has as_of {as_of!r}, which is not a timestamp in the writer's canonical UTC form"
            )
            bad.append((verdict_id, as_of, why))
            continue
        row = {
            "verdict_id": verdict_id,
            "reason_code": reason_code,
            "reason_detail": detail,
            "bar": bar,  # never read by the classifier; kept as the driver returned it
            "decided_at": str(decided_at),
            "key": key,
        }
        valid.append((ts, verdict_id, row))
    chosen = max(valid, key=lambda v: (v[0], v[1])) if valid else None
    newer = [b for b in bad if chosen is None or b[0] > chosen[1]]
    corrupt = None
    if newer:
        verdict_id, as_of, why = max(newer, key=lambda b: b[0])
        corrupt = {
            "verdict_id": verdict_id,
            "as_of": as_of,
            "why": why,
            "newer_than": None if chosen is None else chosen[1],
        }
    return {"row": None if chosen is None else chosen[2], "corrupt_row": corrupt}


def read_run(db: Any, digest: str = PINNED_BAR_DIGEST) -> dict[str, Any]:
    """Read every family_run row under ``digest`` and pick the run (:func:`pick_run`).
    The digest is a parameter only so the real-Postgres test can read rows it inserted
    under its own digest, isolated from any real record."""
    return pick_run(list(db.fetch_all(_ROWS_SQL, (digest,))))


NO_TRIAL_AT_FLIP = "promoted, but no trial frozen at the flip"

#: ``weather_paired_gate.event_set_sha256``: a sha256 hexdigest, lowercase.
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


def _is_sha256(v: Any) -> bool:
    return isinstance(v, str) and _SHA256_HEX.fullmatch(v) is not None


def _one_m4(p: dict[str, Any]) -> tuple[str, str]:
    """One promotion's M4 status and detail."""
    name = p.get("model_id")
    if p.get("problem"):
        return "FAIL", f"{name}: {p['problem']}"
    trial = p.get("trial")
    if not trial:
        return "FAIL", (
            f"{name}: {NO_TRIAL_AT_FLIP} (v{p.get('model_version')}, trial {p.get('trial_id')}: "
            "no such trial of this model and version on S2′'s metric)"
        )
    # Causality. Both instants are the database's own now() (the trial's registered_at
    # DEFAULT, the verdict's decided_at DEFAULT; no writer supplies either), so a trial
    # frozen AT the flip was registered no later than the promotion was decided.
    registered, promoted = _instant(trial.get("registered_at")), _instant(p.get("promoted_at"))
    if registered is None or promoted is None or registered > promoted:
        return "FAIL", (
            f"{name}: {NO_TRIAL_AT_FLIP} (trial {p.get('trial_id')} registered "
            f"{trial.get('registered_at')}, after the promotion decided {p.get('promoted_at')})"
        )
    look1 = p.get("look1")
    if not look1:
        return "FAIL", f"{name}: look-1 not archived yet (pending, not met)"
    decided = _instant(look1.get("decided_at"))
    if decided is None or decided < registered:
        return "FAIL", (
            f"{name}: corrupt look-1 record (decided {look1.get('decided_at')}, before its "
            f"trial was registered {trial.get('registered_at')})"
        )
    archived = look1.get("reason_detail")
    if not isinstance(archived, dict) or not isinstance(archived.get("window"), list):
        why = look1.get("malformed") or "reason_detail/window not the canary's shape"
        return "FAIL", f"{name}: corrupt look-1 record ({why})"
    if not _is_sha256(archived.get("event_set_sha256")):
        # Whatever wrote the archive (a copy that dropped the stored hash, a detail that
        # never had one): with no hash there is nothing to reproduce, so never a PASS.
        return "FAIL", (
            f"{name}: corrupt look-1 record (event_set_sha256 "
            f"{archived.get('event_set_sha256')!r} is not a sha256)"
        )
    code = look1.get("reason_code")
    if look1.get("outcome") != "PASS" or code != LOOK1_PASS:
        return "FAIL", (
            f"{name}: the first look-1 record reads {code} ({look1.get('outcome')}); the θ "
            "is revoked, and M4 waits for the next promotion"
        )
    redo = p.get("recompute")
    if not isinstance(redo, dict) or redo.get("error") or "event_set_sha256" not in redo:
        why = redo.get("error") if isinstance(redo, dict) else None
        return "SKIP", f"{name}: look-1 PASS, but the recompute could not run: {why}"
    a_sha, b_sha = archived.get("event_set_sha256"), redo.get("event_set_sha256")
    if redo.get("look1_reached") is True and not _is_sha256(b_sha):
        # It reached look-1 but names no event set: it cannot confirm (a recompute that no
        # longer reaches look-1 is DRIFT below, whatever its hash).
        return "SKIP", (
            f"{name}: look-1 PASS, but the recompute returned no event_set_sha256 ({b_sha!r})"
        )
    a_win, b_win = list(archived["window"]), list(redo.get("window") or [])
    # The windows are instants: a DB session in another time zone prints another
    # offset for the same frozen registration, so strings never decide DRIFT.
    same_window = len(a_win) == len(b_win) == 2 and all(
        _utc(a) is not None and _utc(a) == _utc(b) for a, b in zip(a_win, b_win, strict=True)
    )
    if redo.get("look1_reached") is not True or a_sha != b_sha or not same_window:
        return "FAIL", (
            f"{name}: DRIFT — the ledger no longer reproduces the archived look-1 "
            f"(sha {str(a_sha)[:16]}→{str(b_sha)[:16]}, window {a_win}→{b_win}, "
            f"look-1 reached {redo.get('look1_reached')}); not met, never a re-decision"
        )
    return "PASS", (
        f"{name}: look-1 {LOOK1_PASS} (first record), reproduced from the ledger "
        f"(window {a_win}, sha {str(a_sha)[:16]})"
    )


def classify_m4(facts: dict[str, Any] | None) -> dict[str, str]:
    """M4 from the promotion facts. ONE confirmed promotion meets it. Pure: no I/O."""
    if not facts:
        return _r("SKIP", "the M4 facts were not read")
    if facts.get("error"):
        return _r("SKIP", f"the M4 reads failed: {facts['error']}")
    promotions = facts.get("promotions") or []
    if not promotions:
        return _r(
            "FAIL",
            "no bar-v3 paired-gate promotion yet (pending; earliest ~2026-11-02: three passing "
            "rounds, then 60 post-flip events on ≥7 target dates)",
        )
    # A promotion archived more than once (a re-run) is one promotion: one per BOUND chain
    # (model_id, version, trial_id). A promotion that is not bound (no trial read for its
    # stamp) or has any other problem is never merged with another: each FAILs by name.
    seen: dict[Any, dict[str, Any]] = {}
    for p in promotions:
        bound = bool(p.get("trial")) and not p.get("problem")
        key = (p.get("model_id"), p.get("model_version"), p.get("trial_id"))
        seen.setdefault(key if bound else id(p), p)
    results = [_one_m4(p) for p in seen.values()]
    for status in ("PASS", "SKIP"):
        hits = [d for s, d in results if s == status]
        if hits:
            return _r(status, "; ".join(hits))
    return _r("FAIL", "; ".join(d for _, d in results))


#: The columns' ranges: model_version is INTEGER, trial_id BIGSERIAL (migration 044).
_INT4_MAX = 2**31 - 1
_INT8_MAX = 2**63 - 1


def _as_bounded_int(v: Any, lower: int, upper: int) -> int | None:
    """An integer in ``[lower, upper]``, as stamped: an int, or its ASCII decimal text
    (``->>`` returns text). Anything else is None, never a raise: ``"²".isdigit()`` is True
    but ``int("²")`` raises, which would have failed the whole M4 read."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        n = v
    elif isinstance(v, str) and v.isascii() and v.isdigit() and len(v) <= len(str(upper)):
        n = int(v)  # bounded first: int("9" * 5000) raises (the str-digits limit)
    else:
        return None
    return n if lower <= n <= upper else None


def _as_version(v: Any) -> int | None:
    """A registry version as the flip stamped it, or None. Version 0 is a real version
    (the weather flip binds any integer >= 0; crypto_v16b is v0)."""
    return _as_bounded_int(v, 0, _INT4_MAX)


def _as_trial_id(v: Any) -> int | None:
    """A frozen trial's id as the flip stamped it, or None (a BIGSERIAL starts at 1)."""
    return _as_bounded_int(v, 1, _INT8_MAX)


def _trial_of(rows: list[Any]) -> tuple[dict[str, Any] | None, str | None]:
    """This promotion's trial from its row, decoded ON ITS OWN: a malformed row fails
    this promotion, never the whole M4 read."""
    for row in rows:
        try:
            version, registered_at, min_n, inc_id, inc_version = row
            trial = {"model_version": int(version), "registered_at": registered_at,
                     "min_n": int(min_n), "incumbent_id": inc_id,
                     "incumbent_version": int(inc_version)}  # fmt: skip
        except (TypeError, ValueError) as exc:
            return None, f"the trial row is malformed ({type(exc).__name__}: {exc})"
        if not isinstance(registered_at, datetime) or not isinstance(inc_id, str):
            return None, f"the trial row is malformed (registered_at {registered_at!r})"
        return trial, None
    return None, None


def _look1_of(rows: list[Any]) -> dict[str, Any] | None:
    """The FIRST look-1 row (the SQL orders oldest first). Its reason_detail is read as
    the object the DATABASE typed it: a str is decoded only when the database says
    ``object`` (a driver that returns jsonb as text), never a second time."""
    if not rows:
        return None
    outcome, code, detail_type, detail, decided_at = rows[0]
    look1: dict[str, Any] = {"outcome": outcome, "reason_code": code, "reason_detail": None,
                             "decided_at": str(decided_at)}  # fmt: skip
    if detail_type != "object":
        look1["malformed"] = f"reason_detail is a JSON {detail_type}, not an object"
        return look1
    if isinstance(detail, str):
        try:
            detail = json.loads(detail)
        except ValueError:
            detail = None
    if isinstance(detail, dict):
        look1["reason_detail"] = detail
    else:
        look1["malformed"] = "reason_detail typed object by the database, but not one as read"
    return look1


def gather_m4(db: Any, *, registry: Any = None) -> dict[str, Any]:
    """The M4 facts, read-only, or ``{"error": ...}``.

    Each promotion is read as ONE chain bound to the trial its flip froze: the trial id
    the flip stamped (confirmed to be this model at this version), and that trial's first
    look-1. A promotion that records no version or no trial id (the flip froze none), a
    stamped id that is not such a trial, or a malformed trial row fails by itself
    (``problem``): it never borrows another trial, not even one registered later at the
    same version, and never fails the whole read. The recompute runs only for a look-1
    PASS (anything else decides M4 by itself), and its refusal or fault is that
    promotion's ``{"error": ...}``, never a raise.

    The writer-trust boundary: the binding is only as good as the stamp. A LATER
    promotion row written as ``auto:tournament`` with the gate's code and the pinned bar,
    naming an OLDER trial of the same model and version, binds to it and can pass. The
    reader cannot prove which flip created a trial beyond what the writer stamped; the
    writer stamps only the id its own INSERT returned (PR-B rounds 4-5)."""
    try:
        promotions = []
        seen: set[tuple[str, int, int]] = set()
        for subject, model_id, version_text, trial_text, promoted_at in db.fetch_all(
            _PROMOTIONS_SQL, (PINNED_BAR_DIGEST,)
        ):
            name = model_id or subject
            version, trial_id = _as_version(version_text), _as_trial_id(trial_text)
            p: dict[str, Any] = {"model_id": name, "model_version": version,
                                 "trial_id": trial_id, "promoted_at": str(promoted_at),
                                 "trial": None, "look1": None, "recompute": None,
                                 "problem": None}  # fmt: skip
            if version is None or trial_id is None:
                missing = (
                    f"no model_version: {version_text!r}"
                    if version is None
                    else f"no frozen trial id: {trial_text!r}"
                )
                p["problem"] = f"{NO_TRIAL_AT_FLIP} (the promotion records {missing})"
                promotions.append(p)
                continue
            # The binding is validated BEFORE any dedupe: a stamp that is not this model's
            # trial at this version fails by itself, never swallowed as a re-run of the
            # chain it names (and never swallowing a valid chain archived after it).
            trial, problem = _trial_of(db.fetch_all(_TRIAL_SQL, (trial_id, name, version)))
            p["trial"], p["problem"] = trial, problem
            if trial is None:
                promotions.append(p)
                continue
            if (name, version, trial_id) in seen:
                continue  # the same BOUND promotion archived again (a re-run)
            seen.add((name, version, trial_id))
            p["look1"] = _look1_of(db.fetch_all(_LOOK1_SQL, (look1_key(name, version),)))
            look1 = p["look1"]
            if look1 and look1["outcome"] == "PASS" and isinstance(look1["reason_detail"], dict):
                p["recompute"] = _recompute(db, name, trial, registry, datetime.now(UTC))
            promotions.append(p)
        return {"promotions": promotions}
    except Exception as exc:  # noqa: BLE001 — a probe that cannot read is SKIP, never FAIL
        return {"error": f"{type(exc).__name__}: {exc}"}


def _recompute(db: Any, name: str, trial: Any, registry: Any, now: Any) -> Any:
    """Look-1 reproduced from the ledger by S2′'s own function, READ-ONLY and whatever the
    θ's status is now (``for_reproduction``): only look-1 counts, so a θ retired after a
    look-1 PASS is still confirmed when the ledger reproduces its window."""
    try:
        from sibyl.research import weather_live_gate as wlg

        out = wlg.weather_live_comparison(
            db,
            challenger_id=name,
            challenger_version=trial["model_version"],
            incumbent_id=trial["incumbent_id"],
            incumbent_version=trial["incumbent_version"],
            registered_at=trial["registered_at"],
            as_of=now,
            min_n=trial["min_n"],
            registry=registry,
            for_reproduction=True,
        )
        if isinstance(out, str):
            return {"error": out}
        inputs = out.verdict_inputs or {}
        return {k: inputs.get(k) for k in ("window", "event_set_sha256", "look1_reached")}
    except Exception as exc:  # noqa: BLE001 — cannot confirm is SKIP, never FAIL
        return {"error": f"{type(exc).__name__}: {exc}"}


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
        run = read_run(db)
        registry = ModelRegistry()
        family = wp._family_rows(registry)
        return {
            "m4": gather_m4(db),
            **run,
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
