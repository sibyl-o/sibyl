#!/usr/bin/env python3
"""Quarantine the 26 weather_v2 ledger rows the weather-ensemble book borrowed (#2357).

Before #2357's identity-scope fix, a settle whose signal registry had no entry recovered
its identity from "the newest OPEN alpha_event_ledger row of ANY model". The
weather-ensemble book mints no identity, so 26 of its position settles took paper-weather's
open ``weather_v2`` rows and wrote the ENSEMBLE's P&L onto them (net 744,489 cents; each
row's ``gross_pnl_cents`` equals the ensemble's own logged settle P&L).

Their OUTCOMES are clean: 0 of the 21 p_yes rows disagree with the venue today (#2357). Their
P&L, cost and settled_at are another book's. This script quarantines them, which is
reversible and non-destructive: no field is rewritten. ``quarantined`` rows are excluded by
every consumer that honours the flag, including ``measurement_health``'s cost cohort. The
cost is that the rows' valid outcomes leave scoring too (21 p_yes rows).

DRY RUN by default: it reads, verifies and reports, and writes nothing. ``--apply`` is for
the OPERATOR, after #2357's fix is deployed so no new borrow can appear.

It refuses (exit 1, nothing written) unless every row in ``EVIDENCE`` still matches its
measured fingerprint: the same contract, domain ``weather``, model ``weather_v2``, and the
borrowed gross. A row that moved since the measurement is not this script's to touch. A
row already quarantined with THIS reason is skipped (the script is idempotent). A row that
carries ANY other quarantine state (another reason, flagged or not; a flag without a reason)
is reported and never written.

``--apply`` prints the same report first, then re-plans INSIDE its write transaction, on the
rows locked ``FOR UPDATE`` (in the text order of prediction_id, waiting at most
``LOCK_TIMEOUT`` for EACH row's lock), and refuses before the first UPDATE if that plan
differs in ANY way from the report the SAME run just printed: a row moved, gained or lost a
quarantine state, or the set to write changed. Both reads belong to one ``--apply``
invocation; the dry run an operator reviewed earlier is not an input, so a change between
that dry run and ``--apply`` shows up in the apply's own report, not as a refusal. A lock it
cannot take in time (another writer holds a row: SQLSTATE 55P03) or a deadlock (40P01)
refuses the same way. Each UPDATE also re-asserts the fingerprint and an empty quarantine
state, and must touch exactly one row.

Evidence: measured read-only on gmk 2026-09-26 10:30:25Z. Source:
``.claude/handoff/2026-09-26/identity-miss-2357/`` (``borrowed_vs_venue.out``,
``settles.out``).
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from typing import Any

DOMAIN = "weather"
MODEL_ID = "weather_v2"
REASON = (
    "#2357: P&L borrowed from sibyl-paper-weather-ensemble "
    "(identity recovery took another book's open row)"
)

# (prediction_id, contract_id, borrowed gross_pnl_cents)
EVIDENCE: tuple[tuple[str, str, int], ...] = (
    ("782fd6cf-cff4-4583-9e3c-e23782e76586", "KXHIGHNY-26SEP20-T71", 247956),
    ("14e2f771-8f2e-4724-ab95-1134140a7e13", "KXHIGHNY-26SEP20-B71.5", 114602),
    ("5fbf0944-448d-465f-96b4-6c6720203042", "KXHIGHNY-26SEP20-B73.5", 8190),
    ("293812aa-4720-4e56-a8dc-35ec189b7abe", "KXHIGHMIA-26SEP20-B90.5", -20216),
    ("ad53ce63-f3a9-48af-be8e-cf4f928a5735", "KXHIGHMIA-26SEP20-B86.5", -19088),
    ("fb60b94f-3a91-477b-a039-fcc249b27c46", "KXHIGHMIA-26SEP20-B88.5", 18665),
    ("74a1f609-e2e5-4fb4-8bd6-95dd1fd35dbe", "KXHIGHCHI-26SEP20-B73.5", 644),
    ("6395c4c1-529e-4f79-8e85-39e8976e6e10", "KXHIGHCHI-26SEP20-B71.5", 102633),
    ("0adabe29-5868-4374-842e-fcda37513756", "KXHIGHCHI-26SEP20-B69.5", 113384),
    ("5de98d5c-e6cc-465f-afcc-99dea120834c", "KXHIGHDEN-26SEP20-B73.5", -32005),
    ("22caa294-9a88-4bb9-83a0-d665313bc6ec", "KXHIGHDEN-26SEP20-T74", -11161),
    ("ff7ea6e6-4af5-4843-be0c-fe98a15a8c8b", "KXHIGHDEN-26SEP20-B71.5", 16177),
    ("1f874556-d15a-4f6d-9c8d-d718b5bf43d3", "KXHIGHLAX-26SEP20-T76", 35475),
    ("d163669b-aea4-442d-91cf-c0b50c3b2ba3", "KXHIGHLAX-26SEP20-B80.5", 276),
    ("b6490696-f836-4211-be83-265d887427f0", "KXHIGHLAX-26SEP20-B76.5", 1774),
    ("108a7f5c-8afa-468b-80f6-b3b23b630729", "KXHIGHNY-26SEP21-B66.5", -2334),
    ("ba79291d-23d8-499e-a6ee-066cf4b41a26", "KXHIGHNY-26SEP21-B70.5", 65287),
    ("b3b95f2b-c70e-4dbc-b54f-6ff418907da1", "KXHIGHMIA-26SEP22-B89.5", 9772),
    ("f624c30c-1b06-4427-bae4-9166a4e19392", "KXHIGHMIA-26SEP22-B87.5", 30093),
    ("e69c3fd0-66aa-432c-bf91-fc24e01abe14", "KXHIGHMIA-26SEP22-B85.5", 4728),
    ("b94aba18-699a-475b-ae0e-7deecf27dfe2", "KXHIGHNY-26SEP22-T63", -11417),
    ("4d6f1f49-f9d7-4726-b7c4-69bf546563f4", "KXHIGHNY-26SEP22-B65.5", 26635),
    ("6324fa3c-7438-4a25-b581-9ba846490f14", "KXHIGHNY-26SEP22-B67.5", -608),
    ("79557e38-c94a-4ae4-bcff-faeedaf8146e", "KXHIGHCHI-26SEP22-T62", 97495),
    ("2e3d3589-fd37-46f5-8410-13380051e851", "KXHIGHDEN-26SEP22-B83.5", -8960),
    ("eda52137-dab7-4a59-a232-1e385348f2a2", "KXHIGHLAX-26SEP22-B77.5", -43508),
)

_CHECK_SQL = """
SELECT prediction_id::text, contract_id, domain, model_id, gross_pnl_cents,
       COALESCE(quarantined, FALSE), quarantine_reason
  FROM alpha_event_ledger
 WHERE prediction_id::text = ANY(%s)
"""

# The same read, taken INSIDE the write transaction with the rows locked, so the plan the
# writes follow is the state they are written over. The rows are locked in ONE fixed order,
# so two concurrent runs take their locks in the same sequence. That order is the TEXT order
# of prediction_id: ORDER BY binds to the output column `prediction_id::text`, not the uuid.
_LOCK_SQL = _CHECK_SQL.rstrip() + "\n ORDER BY prediction_id\n   FOR UPDATE\n"

#: How long the write transaction waits for an evidence row's lock before it refuses. A
#: concurrent holder makes the apply fail fast and roll back instead of hanging the operator.
#: Postgres applies it to EACH lock acquisition, not to the whole read.
LOCK_TIMEOUT = "5s"

# `set_config(..., true)` is SET LOCAL: the bound applies to this transaction only.
_LOCK_TIMEOUT_SQL = "SELECT set_config('lock_timeout', %s, true)"

# SQLSTATEs of a lock the write transaction could not take: lock_not_available (the timeout)
# and deadlock_detected.
_LOCK_FAILURES = frozenset({"55P03", "40P01"})

# Every fingerprint and an EMPTY quarantine state are re-asserted IN the UPDATE, so a row that
# moved, or gained any quarantine state, is not touched (rowcount 0 → the whole transaction
# rolls back).
_QUARANTINE_SQL = """
UPDATE alpha_event_ledger
   SET quarantined = TRUE, quarantine_reason = %s
 WHERE prediction_id::text = %s
   AND contract_id = %s AND domain = %s AND model_id = %s AND gross_pnl_cents = %s
   AND NOT COALESCE(quarantined, FALSE) AND quarantine_reason IS NULL
"""


def plan(
    rows: Sequence[Sequence[Any]],
    evidence: Sequence[tuple[str, str, int]],
    *,
    domain: str,
    model_id: str,
    reason: str,
) -> dict[str, list[Any]]:
    """Classify each evidence row against what the database holds now."""
    by_pid: dict[str, list[Sequence[Any]]] = {}
    for r in rows:
        by_pid.setdefault(str(r[0]), []).append(r)
    out: dict[str, list[Any]] = {"quarantine": [], "already": [], "other_reason": [], "broken": []}
    for pid, cid, gross in evidence:
        found = by_pid.get(pid, [])
        if len(found) != 1:
            out["broken"].append((pid, f"found {len(found)} rows"))
            continue
        _pid, r_cid, r_domain, r_model, r_gross, r_quar, r_reason = found[0]
        moved = [
            f"{name} {got!r} != {want!r}"
            for name, got, want in (
                ("contract", r_cid, cid),
                ("domain", r_domain, domain),
                ("model", r_model, model_id),
                ("gross", r_gross, gross),
            )
            if got != want
        ]
        if moved:
            out["broken"].append((pid, "; ".join(moved)))
        elif not r_quar and r_reason is None:
            out["quarantine"].append((pid, cid, gross))
        elif r_quar and r_reason == reason:
            out["already"].append(pid)
        else:
            # Any other state is not ours to decide: another reason (flagged or not), a flag
            # without a reason, or our reason on an unflagged (released) row.
            out["other_reason"].append((pid, f"quarantined={bool(r_quar)} reason={r_reason!r}"))
    return out


def run(
    db: Any,
    *,
    apply: bool,
    evidence: Sequence[tuple[str, str, int]] = EVIDENCE,
    domain: str = DOMAIN,
    model_id: str = MODEL_ID,
    reason: str = REASON,
) -> int:
    pids = [pid for pid, _c, _g in evidence]
    rows = db.fetch_all(_CHECK_SQL, (pids,))
    p = plan(rows, evidence, domain=domain, model_id=model_id, reason=reason)
    state = {str(r[0]): (bool(r[5]), r[6]) for r in rows}
    net = sum(g for _p, _c, g in evidence)
    print(f"evidence rows: {len(evidence)} (net borrowed gross {net} cents)")
    print(f"  to quarantine        : {len(p['quarantine'])}")
    print(f"  already (this reason): {len(p['already'])}")
    print(f"  other quarantine     : {len(p['other_reason'])} (left untouched)")
    print(f"  BROKEN               : {len(p['broken'])}")
    for pid, cid, gross in p["quarantine"]:
        quar, why = state[pid]
        print(f"    quarantine {pid} {cid} gross={gross} (quarantined={quar}, reason={why!r})")
    for pid, why in p["other_reason"]:
        print(f"    other      {pid} {why}")
    for pid, why in p["broken"]:
        print(f"    BROKEN     {pid}: {why}")
    if p["broken"]:
        print("REFUSED: a row no longer matches its measured fingerprint; nothing written.")
        return 1
    if not apply:
        print("DRY RUN: nothing written. The operator re-runs with --apply.")
        return 0
    written = 0
    with db.transaction() as conn:
        with conn.cursor() as cur:
            # Re-plan on the rows as locked by THIS transaction: "any BROKEN row refuses the
            # whole run" must hold at write time, not only at check time.
            cur.execute(_LOCK_TIMEOUT_SQL, (LOCK_TIMEOUT,))
            try:
                cur.execute(_LOCK_SQL, (pids,))
            except Exception as exc:
                code = getattr(exc, "pgcode", None)
                if code not in _LOCK_FAILURES:
                    raise
                raise RuntimeError(
                    f"refused at write time: could not lock the evidence rows within "
                    f"{LOCK_TIMEOUT} (SQLSTATE {code}); nothing written, re-run the dry run"
                ) from exc
            locked = plan(cur.fetchall(), evidence, domain=domain, model_id=model_id, reason=reason)
            # The WHOLE plan, not only the set to write: this run printed its report above,
            # before the transaction, so any row whose state differs now (moved, or gained or
            # lost a quarantine state) makes that report false. The operator's earlier dry run
            # is a different run and not an input here.
            if locked != p:
                now = {k: locked[k] for k in p if locked[k] != p[k]}
                raise RuntimeError(
                    f"refused at write time: the plan changed since the report: now {now}; "
                    "nothing written, re-run the dry run"
                )
            for pid, cid, gross in locked["quarantine"]:
                cur.execute(_QUARANTINE_SQL, (reason, pid, cid, domain, model_id, gross))
                if cur.rowcount != 1:
                    raise RuntimeError(f"quarantine touched {cur.rowcount} rows for {pid!r}")
                written += 1
    print(f"APPLIED: quarantined {written} row(s).")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--apply", action="store_true", help="write (default: dry run)")
    args = ap.parse_args(argv)
    try:
        from sibyl.db import SibylDatabase

        db = SibylDatabase.from_env()
    except Exception as exc:  # noqa: BLE001
        print(f"BROKEN: cannot open the database: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    try:
        return run(db, apply=args.apply)
    except Exception as exc:  # noqa: BLE001
        print(f"FAILED, rolled back: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
