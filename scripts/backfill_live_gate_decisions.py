#!/usr/bin/env python3
"""Backfill ``live_gate_decisions`` (migration 072) from S2's archived look-1 rows.

RSI S3a (design v3.2.1 §2). From S2' (#2379) until S3a, the canary wrote each look-1
decision only to ``research_verdicts`` (``stage = 'live_look1'``). S3a's actuator reads
``live_gate_decisions``. This copies every archived look-1 row into the store,
``ON CONFLICT DO NOTHING`` (the first record wins), so no first decision is lost across
the cutover.

FENCED: it REFUSES unless ``sibyl-autopilot-canary.service`` is LOADED and ``inactive`` (F9:
stopping the timer does not stop an in-flight oneshot; a unit that does not exist is not
"inactive"). The operator stops the timer, waits for
the service to be inactive, runs this, then restarts the timer. Where ``systemctl`` cannot
answer (not on gmk), it refuses: the fence fails closed.

What it copies, per archived row:
- ``decided_at``, never ``now()``;
- the window, from ``evidence_start`` / ``evidence_end``;
- ``event_set_sha256``, from ``reason_detail``;
- the outcome and reason_code;
- the model id and version, from ``subject_id`` / ``subject_version``;
- ``metric_kind``, parsed from ``idempotency_key`` (063 has no metric_kind column);
- ``detail`` = ``reason_detail``, plus ``bar`` and ``n_observations``, as the canary writes it.

``written_by = 'backfill:072'``. A row whose key does not parse, or whose outcome is not a
look-1 outcome, is REFUSED and listed, never guessed. The archive rows are only read.

ALL OR NOTHING: every row is planned first, and if ANY is refused, NOTHING is written (a
partial store is worse than none for a fenced one-shot cutover). The refused rows are
listed, and the dry run shows them too.

DRY-RUN BY DEFAULT. Pass ``--apply`` to write.

Exit codes:
- 0: every archived look-1 row is copied (or, in a dry run, would be);
- 1: at least one row was REFUSED, so NOTHING was written, even with ``--apply``. The
  refused rows are listed; resolve each, then re-run;
- 2: the fence refused, and nothing was touched.

Usage::

    uv run python scripts/backfill_live_gate_decisions.py            # dry run
    uv run python scripts/backfill_live_gate_decisions.py --apply
"""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
from typing import Any

logger = logging.getLogger("backfill_live_gate_decisions")

CANARY_SERVICE = "sibyl-autopilot-canary.service"
BACKFILL_WRITER = "backfill:072"
LOOK1_OUTCOMES = frozenset({"PASS", "FAIL", "INSUFFICIENT"})

_SELECT_ARCHIVE = """
    SELECT idempotency_key, subject_id, subject_version, domain, outcome, reason_code,
           reason_detail, bar, evidence_start, evidence_end, n_observations, decided_at
    FROM research_verdicts
    WHERE stage = 'live_look1'
    ORDER BY decided_at, verdict_id
"""

_INSERT_STORE = """
    INSERT INTO live_gate_decisions (
        decision_key, domain, model_id, model_version, metric_kind, outcome, reason_code,
        event_set_sha256, window_start, window_end, detail, decided_at, written_by
    )
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (decision_key) DO NOTHING
"""


def canary_service_state(run: Any = subprocess.run) -> str:
    """``"inactive"`` ONLY when the SYSTEM-scope canary unit exists and is inactive: its
    ``LoadState`` is ``loaded`` AND ``systemctl is-active`` prints ``inactive`` with exit
    code 3. Anything else comes back as a named reason, and the fence refuses it.

    ``is-active`` alone is not enough: for a unit that does not exist it ALSO prints
    ``inactive`` (exit code 4), which would open the fence on a typo or a renamed unit. The
    live canary is the system-scope unit (its timer is enabled there; gmk's user-scope
    copy is disabled, read-only 2026-09-30T03:29Z)."""
    try:
        load = run(
            ["systemctl", "show", "-p", "LoadState", "--value", CANARY_SERVICE],
            capture_output=True, text=True, timeout=15, check=False,
        )  # fmt: skip
        active = run(
            ["systemctl", "is-active", CANARY_SERVICE],
            capture_output=True, text=True, timeout=15, check=False,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError) as exc:
        return f"unknown: {type(exc).__name__}: {exc}"
    load_state = (load.stdout or "").strip()
    if load.returncode != 0 or load_state != "loaded":
        return f"not loaded: LoadState={load_state or '?'} (rc={load.returncode})"
    state = (active.stdout or "").strip()
    if state == "inactive" and active.returncode == 3:
        return "inactive"
    return f"{state or 'unknown'} (is-active rc={active.returncode})"


def _as_dict(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, str):
        return dict(json.loads(value))
    return dict(value)


def plan(rows: list[dict[str, Any]]) -> tuple[list[tuple[Any, ...]], list[dict[str, Any]]]:
    """``(inserts, refused)``: the store rows to write, in archive order, and the archive
    rows that cannot be mapped, each with its reason."""
    from sibyl.autopilot.look1_decisions import Look1Record, parse_decision_key

    inserts: list[tuple[Any, ...]] = []
    refused: list[dict[str, Any]] = []
    for row in rows:
        key = row.get("idempotency_key")
        try:
            metric_kind, model_id, version = parse_decision_key(key)
        except ValueError as exc:
            refused.append({"key": key, "why": str(exc)})
            continue
        if row.get("outcome") not in LOOK1_OUTCOMES:
            refused.append(
                {"key": key, "why": f"outcome {row.get('outcome')!r} is not a look-1 outcome"}
            )
            continue
        if model_id != row.get("subject_id") or version != int(row.get("subject_version") or -1):
            refused.append({"key": key, "why": "the key disagrees with subject_id/subject_version"})
            continue
        detail = _as_dict(row.get("reason_detail"))
        if row.get("bar") is not None:
            detail["bar"] = _as_dict(row.get("bar"))
        if row.get("n_observations") is not None:
            detail["n_observations"] = int(row["n_observations"])
        try:  # the store's own rules: one event set and one window per decision
            Look1Record(
                domain=row["domain"], model_id=model_id, model_version=version,
                metric_kind=metric_kind, outcome=row["outcome"],
                reason_code=row["reason_code"],
                event_set_sha256=detail.get("event_set_sha256"),
                window_start=row.get("evidence_start"), window_end=row.get("evidence_end"),
                detail=detail,
            )  # fmt: skip
        except ValueError as exc:
            refused.append({"key": key, "why": str(exc)})
            continue
        inserts.append(
            (
                key,
                row["domain"],
                model_id,
                version,
                metric_kind,
                row["outcome"],
                row["reason_code"],
                detail.get("event_set_sha256"),
                row.get("evidence_start"),
                row.get("evidence_end"),
                json.dumps(detail, default=str, allow_nan=False),
                row["decided_at"],
                BACKFILL_WRITER,
            )
        )
    return inserts, refused


def backfill(db: Any, *, apply: bool, state: str) -> dict[str, Any]:
    """Read the archive, plan, and (with ``apply``) write in ONE transaction. Refuses,
    touching nothing, unless the canary service is inactive."""
    if state != "inactive":
        return {"refused": f"{CANARY_SERVICE} is {state!r}, not 'inactive': stop its timer, "
                           "wait for the service to finish, and re-run"}  # fmt: skip
    rows = db.fetch_all_dicts(_SELECT_ARCHIVE)
    inserts, refused = plan(list(rows or []))
    result: dict[str, Any] = {
        "apply": apply,
        "archived_look1_rows": len(rows or []),
        "to_copy": [p[0] for p in inserts],
        "refused_rows": refused,
    }
    if refused:  # all or nothing: one refused row means nothing is written
        result["written_or_already_present"] = 0
        return result
    if apply and inserts:
        with db.transaction() as conn:
            with conn.cursor() as cur:
                for params in inserts:
                    cur.execute(_INSERT_STORE, params)
        result["written_or_already_present"] = len(inserts)
    return result


def main(argv: list[str] | None = None, *, _db: Any = None, _state: str | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="actually write (default: dry run)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    state = _state if _state is not None else canary_service_state()
    db = _db
    if db is None and state == "inactive":
        from sibyl.db import get_db

        db = get_db()
    result = backfill(db, apply=args.apply, state=state)
    print(json.dumps(result, indent=2, default=str))
    if "refused" in result:
        return 2
    if not args.apply:
        print(
            f"\nDRY RUN: {len(result['to_copy'])} row(s) would be copied, "
            f"{len(result['refused_rows'])} refused. Re-run with --apply.",
            file=sys.stderr,
        )
    if result["refused_rows"]:
        print(
            f"\n{len(result['refused_rows'])} archived look-1 row(s) REFUSED (listed above), "
            "so NOTHING was written: resolve each, then re-run.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
