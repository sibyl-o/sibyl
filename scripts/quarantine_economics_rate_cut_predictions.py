#!/usr/bin/env python3
"""Quarantine the 365 OPEN rate-cut predictions that price a different event (2026-10-12).

The venue lists every ``KXRATECUTCOUNT-26DEC31-T{N}`` as "Exactly N cuts" (strike_type
``between``, floor_strike = cap_strike = N; read from Kalshi's public ``trade-api/v2`` on
2026-10-12). ``EconomicsPredictionModel._predict_rate_cuts`` prices N-or-more, a tail. The
series left the curated list in #2533, and the settler now scores exactly-N, so every open
prediction would settle after 2026-12-31 as a P(N-or-more) scored against an exactly-N
verdict: a correct label on a probability of another event. Quarantining them now is the
reversible repair; no field is rewritten.

Measured read-only on gmk 2026-10-12 ~21:00Z (row counts and an id digest per contract,
pinned in EVIDENCE): T2 26, T3 135, T4 204 rows, every one with
``settled_at``, ``outcome`` and ``realized_value`` NULL, no quarantine state, no backtest
row; the newest was predicted 2026-10-11 19:40Z (the series stopped with #2533's deploy).
The strike-less ``KXRATECUTCOUNT-26DEC31`` rows (573) are already quarantined and are not
this script's.

DRY RUN by default. ``--apply`` refuses (exit 1, nothing written) unless every contract
still holds EXACTLY its measured rows (count and id digest) and every row is still open
(no settle, no outcome, no realized value). A row already quarantined with THIS reason is skipped
(idempotent); any other quarantine state is reported and never written. ``--apply``
re-plans inside its write transaction on the rows locked ``FOR UPDATE`` and refuses if
that plan differs from the report it just printed.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from collections.abc import Sequence
from typing import Any

DOMAIN = "economics"
REASON = (
    "venue terms: KXRATECUTCOUNT -T{N} is 'Exactly N cuts' (strike_type between, floor = cap "
    "= N), but the prediction priced N-or-more (_predict_rate_cuts); a probability of a "
    "different event (2026-10-12, #2533)"
)

# (contract_id, measured row count, sha256 of the sorted prediction ids joined by "\n"):
# every row open. The digest pins WHICH rows were measured, so an equal-count swap (a row
# gone, another added) refuses instead of quarantining a row nobody measured.
EVIDENCE: tuple[tuple[str, int, str], ...] = (
    (
        "KXRATECUTCOUNT-26DEC31-T2",
        26,
        "c4aa84f04595eb9335b92295e37387f4cf5afcbc3d9b5fbd99821d5cf8dd5cc1",
    ),
    (
        "KXRATECUTCOUNT-26DEC31-T3",
        135,
        "51f8320539ade6afa7682be9d0d17a37621bef325dad4b854593b9cbb8427969",
    ),
    (
        "KXRATECUTCOUNT-26DEC31-T4",
        204,
        "9dc37054a5814d4d123be4b167cafbb6089730b706947ccd84861cecf6d29922",
    ),
)

_CHECK_SQL = """
SELECT prediction_id::text, contract_id, settled_at IS NULL, outcome IS NULL,
       realized_value IS NULL, COALESCE(quarantined, FALSE), quarantine_reason
  FROM alpha_event_ledger
 WHERE domain = %s AND contract_id = ANY(%s)
"""
_LOCK_SQL = _CHECK_SQL.rstrip() + "\n ORDER BY prediction_id\n   FOR UPDATE\n"
LOCK_TIMEOUT = "5s"
_LOCK_TIMEOUT_SQL = "SELECT set_config('lock_timeout', %s, true)"
_LOCK_FAILURES = frozenset({"55P03", "40P01"})

# The open state and an EMPTY quarantine state are re-asserted in the UPDATE itself.
_QUARANTINE_SQL = """
UPDATE alpha_event_ledger
   SET quarantined = TRUE, quarantine_reason = %s
 WHERE prediction_id::text = ANY(%s)
   AND domain = %s AND contract_id = %s
   AND settled_at IS NULL AND outcome IS NULL AND realized_value IS NULL
   AND NOT COALESCE(quarantined, FALSE) AND quarantine_reason IS NULL
"""


def ids_digest(prediction_ids: Sequence[str]) -> str:
    """sha256 of the sorted prediction ids joined by newlines (the evidence's identity)."""
    return hashlib.sha256("\n".join(sorted(prediction_ids)).encode()).hexdigest()


def plan(
    rows: Sequence[Sequence[Any]],
    evidence: Sequence[tuple[str, int, str]],
    *,
    reason: str,
) -> dict[str, list[Any]]:
    """Classify the database's rows for each evidence contract."""
    by_cid: dict[str, list[Sequence[Any]]] = {}
    for r in rows:
        by_cid.setdefault(str(r[1]), []).append(r)
    out: dict[str, list[Any]] = {"quarantine": [], "already": [], "other_reason": [], "broken": []}
    for cid, count, digest in evidence:
        found = sorted(by_cid.get(cid, []), key=lambda r: str(r[0]))
        if len(found) != count:
            out["broken"].append((cid, f"found {len(found)} rows, measured {count}"))
            continue
        if ids_digest([str(r[0]) for r in found]) != digest:
            out["broken"].append((cid, "the rows are not the measured rows (id digest moved)"))
            continue
        settled = [str(r[0]) for r in found if not (r[2] and r[3] and r[4])]
        if settled:
            out["broken"].append((cid, f"{len(settled)} row(s) no longer open"))
            continue
        todo = [str(r[0]) for r in found if not r[5] and r[6] is None]
        if todo:
            out["quarantine"].append((cid, todo))
        out["already"].extend(str(r[0]) for r in found if r[5] and r[6] == reason)
        out["other_reason"].extend(
            (str(r[0]), f"quarantined={bool(r[5])} reason={r[6]!r}")
            for r in found
            if not (not r[5] and r[6] is None) and not (r[5] and r[6] == reason)
        )
    return out


def run(
    db: Any,
    *,
    apply: bool,
    evidence: Sequence[tuple[str, int, str]] = EVIDENCE,
    reason: str = REASON,
) -> int:
    cids = [e[0] for e in evidence]
    p = plan(db.fetch_all(_CHECK_SQL, (DOMAIN, cids)), evidence, reason=reason)
    print(f"evidence contracts: {len(evidence)} ({sum(e[1] for e in evidence)} rows measured)")
    for cid, todo in p["quarantine"]:
        print(f"  to quarantine        : {cid} {len(todo)} row(s)")
    print(f"  already (this reason): {len(p['already'])}")
    print(f"  other quarantine     : {len(p['other_reason'])} (left untouched)")
    for pid, why in p["other_reason"]:
        print(f"    other  {pid} {why}")
    for cid, why in p["broken"]:
        print(f"  BROKEN {cid}: {why}")
    if p["broken"]:
        print("REFUSED: a contract no longer matches its measurement; nothing written.")
        return 1
    if not apply:
        print("DRY RUN: nothing written. The operator re-runs with --apply.")
        return 0
    written = 0
    with db.transaction() as conn:
        with conn.cursor() as cur:
            cur.execute(_LOCK_TIMEOUT_SQL, (LOCK_TIMEOUT,))
            try:
                cur.execute(_LOCK_SQL, (DOMAIN, cids))
            except Exception as exc:
                code = getattr(exc, "pgcode", None)
                if code not in _LOCK_FAILURES:
                    raise
                raise RuntimeError(
                    f"refused at write time: could not lock the rows within {LOCK_TIMEOUT} "
                    f"(SQLSTATE {code}); nothing written, re-run the dry run"
                ) from exc
            locked = plan(cur.fetchall(), evidence, reason=reason)
            if locked != p:
                raise RuntimeError(
                    "refused at write time: the plan changed since the report; "
                    "nothing written, re-run the dry run"
                )
            for cid, todo in locked["quarantine"]:
                cur.execute(_QUARANTINE_SQL, (reason, todo, DOMAIN, cid))
                if cur.rowcount != len(todo):
                    raise RuntimeError(f"{cid}: touched {cur.rowcount} rows, planned {len(todo)}")
                written += cur.rowcount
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
