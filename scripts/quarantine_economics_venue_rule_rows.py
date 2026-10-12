#!/usr/bin/env python3
"""Quarantine the 633 economics ledger rows settled against the venue's rule (2026-10-12).

Before ``domains/economics/venue_terms.py`` the economics settler compared the UNROUNDED
value with ``>=``. The venue settles a ``-T`` strike STRICTLY on the PUBLISHED value
("more than 1.5" on the one-decimal BEA advance estimate). Q2-2026 GDP printed 1.5:
``KXGDP-26JUL30-T1.5`` finalized ``no`` at the venue (expiration_value ``1.5``, read from
``/trade-api/v2/historical/markets/KXGDP-26JUL30-T1.5`` on 2026-10-12), and this repo
settled every row of it, and of the legacy-form ``KXGDP-26Q2-T1.5``, YES from GDPC1's
1.50015. The legacy ticker 404s in the venue's archive, so it has no venue verdict to
relabel to; quarantining both is the uniform, reversible repair. No field is rewritten.

Of 799 settled economics rows carrying a realized value (measured read-only on gmk
2026-10-12 ~03:30Z), these 633 are the only ones whose verdict the venue rule flips: the
other GDP strikes (T1.0 YES; T2.0/T2.5 NO), CPI 26AUG (0.396 publishes 0.4, every strike
YES), the Fed decisions and payrolls 26JUL (-23k, every strike NO) agree.

DRY RUN by default. ``--apply`` is for the OPERATOR, after the settler fix is deployed. It
refuses (exit 1, nothing written) unless every contract still holds EXACTLY its measured
row count and every row still carries the measured verdict and value. A row already
quarantined with THIS reason is skipped (idempotent); any other quarantine state is
reported and never written. ``--apply`` re-plans inside its write transaction on the rows
locked ``FOR UPDATE`` and refuses if that plan differs from the report it just printed.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from typing import Any

DOMAIN = "economics"
REASON = (
    "venue rule: a -T strike settles STRICTLY on the published one-decimal value; "
    "KXGDP-26JUL30-T1.5 finalized no (expiration_value 1.5) but was settled YES from the "
    "unrounded 1.50015 under >= (venue_terms, 2026-10-12)"
)

# (contract_id, measured row count, recorded outcome, recorded realized_value)
EVIDENCE: tuple[tuple[str, int, bool, float], ...] = (
    ("KXGDP-26JUL30-T1.5", 11, True, 1.5001516732581655),
    ("KXGDP-26Q2-T1.5", 622, True, 1.5001516732581655),
)

_CHECK_SQL = """
SELECT prediction_id::text, contract_id, outcome, realized_value,
       COALESCE(quarantined, FALSE), quarantine_reason
  FROM alpha_event_ledger
 WHERE domain = %s AND contract_id = ANY(%s)
"""
_LOCK_SQL = _CHECK_SQL.rstrip() + "\n ORDER BY prediction_id\n   FOR UPDATE\n"
LOCK_TIMEOUT = "5s"
_LOCK_TIMEOUT_SQL = "SELECT set_config('lock_timeout', %s, true)"
_LOCK_FAILURES = frozenset({"55P03", "40P01"})

# The fingerprint and an EMPTY quarantine state are re-asserted in the UPDATE itself.
_QUARANTINE_SQL = """
UPDATE alpha_event_ledger
   SET quarantined = TRUE, quarantine_reason = %s
 WHERE prediction_id::text = ANY(%s)
   AND domain = %s AND contract_id = %s AND outcome = %s AND realized_value = %s
   AND NOT COALESCE(quarantined, FALSE) AND quarantine_reason IS NULL
"""


def plan(
    rows: Sequence[Sequence[Any]],
    evidence: Sequence[tuple[str, int, bool, float]],
    *,
    reason: str,
) -> dict[str, list[Any]]:
    """Classify the database's rows for each evidence contract."""
    by_cid: dict[str, list[Sequence[Any]]] = {}
    for r in rows:
        by_cid.setdefault(str(r[1]), []).append(r)
    out: dict[str, list[Any]] = {"quarantine": [], "already": [], "other_reason": [], "broken": []}
    for cid, count, outcome, value in evidence:
        found = sorted(by_cid.get(cid, []), key=lambda r: str(r[0]))
        if len(found) != count:
            out["broken"].append((cid, f"found {len(found)} rows, measured {count}"))
            continue
        moved = [str(r[0]) for r in found if r[2] is not outcome or r[3] != value]
        if moved:
            out["broken"].append((cid, f"{len(moved)} row(s) moved off the measured verdict/value"))
            continue
        todo = [str(r[0]) for r in found if not r[4] and r[5] is None]
        if todo:
            out["quarantine"].append((cid, outcome, value, todo))
        out["already"].extend(str(r[0]) for r in found if r[4] and r[5] == reason)
        out["other_reason"].extend(
            (str(r[0]), f"quarantined={bool(r[4])} reason={r[5]!r}")
            for r in found
            if not (not r[4] and r[5] is None) and not (r[4] and r[5] == reason)
        )
    return out


def run(
    db: Any,
    *,
    apply: bool,
    evidence: Sequence[tuple[str, int, bool, float]] = EVIDENCE,
    reason: str = REASON,
) -> int:
    cids = [e[0] for e in evidence]
    p = plan(db.fetch_all(_CHECK_SQL, (DOMAIN, cids)), evidence, reason=reason)
    print(f"evidence contracts: {len(evidence)} ({sum(e[1] for e in evidence)} rows measured)")
    for cid, _outcome, _value, todo in p["quarantine"]:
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
            for cid, outcome, value, todo in locked["quarantine"]:
                cur.execute(_QUARANTINE_SQL, (reason, todo, DOMAIN, cid, outcome, value))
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
