#!/usr/bin/env python3
"""ADR-026 v1.1.1 (weather): the facts behind M1, M2 and M3, read-only, as one JSON line.

The scorecard (``scripts/verify_release_criteria.sh --v11``) pipes THIS file, from its
own checkout, into gmk's venv (``python - < scripts/check_v111_weather.py``), so the
classifier that runs is the scorecard's, never a stale copy on gmk. It reads, with
``default_transaction_read_only=on``:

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
from typing import Any

#: The bar every M1-M3 row must carry: WEATHER_PROMOTION_BAR_V3's digest, pinned as a
#: literal so a bar change fails a test (tests/unit/scripts/test_check_v111_weather.py)
#: instead of silently re-pinning. A v2 row never counts.
PINNED_BAR_VERSION = "weather-venue-bar-v3"
PINNED_BAR_DIGEST = "046a5e7c3cbda2db"

#: G2's per-round floor and the pre-registered family budget.
MIN_EVENTS = 10
MIN_K = 12
#: A never-scored active θ is "not yet judged" through its 2nd eligible run, and a
#: named M1 FAIL after it (tau's ruling, 2026-09-26).
NEVER_SCORED_GRACE_RUNS = 2
JUDGED_METHODS = ("maxstat", "bonferroni")

_ROW_SQL = """
SELECT reason_detail, bar, decided_at, idempotency_key
FROM research_verdicts
WHERE domain = 'weather' AND subject_kind = 'family_run' AND stage = 'weekly_run'
  AND bar->>'bar_digest' = %s
ORDER BY decided_at DESC, verdict_id DESC
LIMIT 1
"""


def _r(status: str, detail: str) -> dict[str, str]:
    return {"status": status, "detail": detail}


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
    detail = row.get("reason_detail") or {}
    members = detail.get("family") or []
    as_of = detail.get("as_of")
    k_row = detail.get("k")
    judged = [m for m in members if (m.get("judged") or {}).get("method") in JUDGED_METHODS]
    return {
        "m1": _m1(as_of, members, judged, registry),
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
) -> dict[str, str]:
    missing = sorted(set(registry) - {m.get("digest") for m in members})
    never = [m for m in members if m.get("status") == "active" and m.get("n_scored_rounds") == 0]
    late = [m for m in never if (m.get("eligible_runs") or 0) > NEVER_SCORED_GRACE_RUNS]
    pending = [m for m in never if m not in late]
    note = ""
    if pending:
        note = (
            f"; not yet judged (never scored, ≤{NEVER_SCORED_GRACE_RUNS} eligible runs): "
            f"{_names(pending)}"
        )
    if missing:
        return _r(
            "FAIL",
            f"run {as_of}: {len(missing)} registry family digest(s) missing from the run "
            f"record: {', '.join(missing)}",
        )
    if late:
        return _r(
            "FAIL",
            f"run {as_of}: family θ never scored after {NEVER_SCORED_GRACE_RUNS} eligible "
            f"runs (a pipeline defect): {_names(late)}{note}",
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
        and (m["judged"].get("n_events") or 0) >= MIN_EVENTS
    ]
    if good:
        return _r(
            "PASS",
            f"run {as_of}: {_names(good)} judged by max-stat on K/K = {k}/{k} coverage and "
            f"≥{MIN_EVENTS} events",
        )
    why = "; ".join(
        f"{m.get('name')}: coverage {m['judged'].get('coverage')}, method "
        f"{m['judged'].get('method')}, n_events {m['judged'].get('n_events')}"
        for m in judged
    )
    return _r(
        "FAIL",
        f"run {as_of}: no judged θ with coverage [K,K]={k}, max-stat and ≥{MIN_EVENTS} "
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


def gather() -> dict[str, Any]:
    """The facts, read-only. Any failure is ``{"error": ...}``, never a raise."""
    try:
        os.environ.setdefault("PGOPTIONS", "-c default_transaction_read_only=on")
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
