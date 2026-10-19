#!/usr/bin/env python3
"""Quarantine the economics KXCPI -T and KXFEDDECISION rows that price a different event.

#2593: the venue settles ``KXCPI-<month>-T{X}`` on the MONTH-over-month CPI change ("increases
by more than X% in <Month> 2026"); every CPI pricing path is YEAR-over-year. #2594 (amended
2026-10-18 to cover H0): ``KXFEDDECISION`` H{N>0} codes are hikes and C{N} are N-bp cuts,
but every H code was priced as a hold, and the hold price is meeting-blind (26OCT-H0 and
26DEC-H25 carry the same probability within the hour). Operator decision (dro, 2026-10-18):
quarantine every KXCPI -T row and EVERY KXFEDDECISION row, H0 included, settled and open.
No field is rewritten; ``--restore`` reverses exactly this script's rows.

Measured read-only on gmk 2026-10-18 21:19:29Z (the committed baseline pin file beside this
script, ``created_at <= 2026-10-18T21:19:29Z``): 164 of 4601 economics non-backtest rows,
in 10 contracts. KXCPI -T 75 (26AUG 73 settled, 26OCT 2 open). KXFEDDECISION 89 (JUL-H0 16,
SEP-H0 24 and SEP-H25 21 settled; OCT-H0 14 and DEC-H25 14 open). None was quarantined, no
backtest row is in scope, and 0 rows were created after the cutoff. Every count and id
digest matched the plan's ``measure_c.sh`` SQL digests.

PINS. A pin file records a CUTOFF, plus each contract's prediction ids, count and sha256 of
the sorted ids. In-scope rows ``created_at <= cutoff`` must be exactly the pinned rows. A
scope row created AFTER the cutoff is reported and REFUSES the run. The producer kept
writing open rows until the fail-closed deploy, so a row written after this baseline is
not one anybody measured. ``created_at`` is the server's ``now()`` (no writer sets it).
Open rows are NOT required to stay open: the forecast sweep settles them while they are
quarantined, and that is not drift.

PROCEDURE (on gmk, after the fail-closed deploy and the close):
  1. dry run with the committed baseline:            (no flags)
  2. if it REFUSES only for rows after the cutoff, re-pin (read-only):
         --measure --cutoff <UTC instant after the deploy, >= 60s ago> --out <file>
     review the "added since the baseline" rows it lists, then dry-run with --pins <file>.
     A re-pin must include every baseline row and must not move the cutoff earlier.
  3. --apply (with the same --pins, if any).
  4. REQUIRED, not optional: rerun --apply (expect "quarantined 0 row(s)"; a refusal here
     means a row landed that the pins do not hold) and run the read-only
     scripts/verify_quarantine_economics_cpi_fed_2593_2594.sh (from the Mac:
     ``ssh gmk bash -s < scripts/verify_quarantine_economics_cpi_fed_2593_2594.sh``).
  Reversal: --restore (dry run), then --restore --apply, then the verify script again.

DRY RUN by default. ``--apply`` refuses (exit 1, nothing written) on any drift. A row
already quarantined with THIS group's reason is skipped (idempotent). A row quarantined for
any other reason is reported and never written. An UNquarantined row that carries a reason
is a half-state this script neither writes nor skips, so it refuses the run. ``--restore``
refuses any row carrying this script's reason that it could not have written (a row
outside economics, a backtest row, or one that is not quarantined). ``--apply`` and
``--restore --apply`` re-plan inside their write transaction, on the rows locked
``FOR UPDATE``, and refuse if that plan differs from the report just printed.

LATE COMMITS. ``created_at`` is ``now()``, the WRITER's transaction start, and no row lock
can see an uncommitted insert. So before its re-plan ``--apply`` takes ``SHARE`` on the
table (it waits out every uncommitted write, up to the lock timeout, and holds new ones
until it commits) and refuses while any other session's transaction began at or before
the cutoff (such a transaction could still insert a row dated before the cutoff). Every
run (dry or --apply) also refuses a pin cutoff less than MIN_CUTOFF_AGE before the
server's ``now()``, the same bound ``--measure`` enforces.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

DOMAIN = "economics"
CPI_PATTERN = r"^KXCPI-[^-]+-T"
FED_PATTERN = r"^KXFEDDECISION-"
REASON_CPI = (
    "economics #2593/#2594: KXCPI -T{X} settles on the MONTH-over-month CPI change "
    "('increases by more than X%'), but every CPI pricing path is YEAR-over-year; a "
    "probability of a different event (2026-10-18, #2593)"
)
REASON_FED = (
    "economics #2593/#2594: KXFEDDECISION H{N>0} are hikes and C{N} are N-bp cuts, but "
    "every H code was priced as a hold and the hold price is meeting-blind (26OCT-H0 == "
    "26DEC-H25 within the hour), H0 included; a probability of a different event "
    "(2026-10-18, #2594)"
)
REASONS = (REASON_CPI, REASON_FED)
BASELINE_PATH = Path(__file__).with_name("quarantine_economics_cpi_fed_2593_2594.baseline.json")
# A row whose INSERT transaction began before the cutoff can commit after it. The age only
# makes a refusal unlikely; --apply's table lock and old-transaction check close the window.
MIN_CUTOFF_AGE = timedelta(seconds=60)

_SCOPE = (
    "domain = %s AND NOT COALESCE(is_backtest, FALSE) AND (contract_id ~ %s OR contract_id ~ %s)"
)
_SCOPE_PARAMS = (DOMAIN, CPI_PATTERN, FED_PATTERN)
_CHECK_SQL = f"""
SELECT prediction_id::text, contract_id, created_at, COALESCE(quarantined, FALSE),
       quarantine_reason, settled_at IS NULL
  FROM alpha_event_ledger
 WHERE {_SCOPE}
"""
_LOCK_SQL = _CHECK_SQL.rstrip() + "\n ORDER BY prediction_id\n   FOR UPDATE\n"
# Every domain: a row outside economics carrying this script's reason is one it could not
# have written, so it must reach plan_restore to be refused. The write keeps domain = %s.
_RESTORE_CHECK_SQL = """
SELECT prediction_id::text, contract_id, COALESCE(quarantined, FALSE), quarantine_reason,
       COALESCE(is_backtest, FALSE), domain
  FROM alpha_event_ledger
 WHERE quarantine_reason = ANY(%s)
"""
_RESTORE_LOCK_SQL = _RESTORE_CHECK_SQL.rstrip() + "\n ORDER BY prediction_id\n   FOR UPDATE\n"
LOCK_TIMEOUT = "5s"
_LOCK_TIMEOUT_SQL = "SELECT set_config('lock_timeout', %s, true)"
_LOCK_FAILURES = frozenset({"55P03", "40P01"})
# --apply only. SHARE conflicts with ROW EXCLUSIVE: it waits for every uncommitted write to
# the table and blocks new ones until this transaction ends.
_TABLE_LOCK_SQL = "LOCK TABLE alpha_event_ledger IN SHARE MODE"
# Any other session whose transaction began at or before the cutoff could still insert a
# row with created_at <= cutoff. A session this role cannot see is not proven idle, so it
# refuses too. To a role without pg_read_all_stats such a session reads backend_type, state
# and xact_start all NULL (datname stays filled), so NULL backend_type is kept, not dropped.
_OLD_XACT_SQL = """
SELECT pid, xact_start, state
  FROM pg_stat_activity
 WHERE pid <> pg_backend_pid()
   AND datname = current_database()
   AND (backend_type = 'client backend' OR backend_type IS NULL)
   AND (xact_start <= %s OR state IS NULL)
 ORDER BY pid
"""

# The scope, the cutoff and an EMPTY quarantine state are re-asserted in the UPDATE itself.
_QUARANTINE_SQL = """
UPDATE alpha_event_ledger
   SET quarantined = TRUE, quarantine_reason = %s
 WHERE prediction_id::text = ANY(%s)
   AND domain = %s AND contract_id = %s AND NOT COALESCE(is_backtest, FALSE)
   AND created_at <= %s
   AND NOT COALESCE(quarantined, FALSE) AND quarantine_reason IS NULL
"""
# Keyed on the ids AND this group's reason, on rows this script could have written (quarantined,
# not backtest). No open-state or pin re-check (the forecast sweep settles quarantined open
# rows), so the reversal stays exact.
_RESTORE_SQL = """
UPDATE alpha_event_ledger
   SET quarantined = FALSE, quarantine_reason = NULL
 WHERE prediction_id::text = ANY(%s)
   AND domain = %s AND contract_id = %s AND quarantine_reason = %s
   AND COALESCE(quarantined, FALSE) AND NOT COALESCE(is_backtest, FALSE)
"""


class PinError(ValueError):
    """A pin file that is not a valid measurement."""


@dataclass(frozen=True)
class Pins:
    cutoff: datetime
    contracts: dict[str, frozenset[str]]

    @property
    def rows(self) -> int:
        return sum(len(v) for v in self.contracts.values())


def reason_for(contract_id: str) -> str | None:
    """This script's reason for a contract, or None when it is out of scope."""
    if re.match(CPI_PATTERN, contract_id):
        return REASON_CPI
    if re.match(FED_PATTERN, contract_id):
        return REASON_FED
    return None


def ids_digest(prediction_ids: Sequence[str]) -> str:
    """sha256 of the sorted prediction ids joined by newlines (the evidence's identity)."""
    return hashlib.sha256("\n".join(sorted(prediction_ids)).encode()).hexdigest()


def parse_instant(text: str) -> datetime:
    ts = datetime.fromisoformat(text)
    if ts.tzinfo is None:
        raise PinError(f"instant {text!r} has no timezone")
    return ts


def load_pins(path: Path) -> Pins:
    """Read and validate a pin file: every count and digest must match its own ids."""
    try:
        doc = json.loads(Path(path).read_text())
        cutoff = parse_instant(str(doc["cutoff"]))
        raw = doc["contracts"]
    except PinError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise PinError(f"{path}: not a pin file: {type(exc).__name__}: {exc}") from exc
    if not isinstance(raw, dict) or not raw:
        raise PinError(f"{path}: no contracts")
    contracts: dict[str, frozenset[str]] = {}
    for cid, entry in raw.items():
        if reason_for(cid) is None:
            raise PinError(f"{path}: {cid} is outside this script's scope")
        ids = [str(i) for i in entry["ids"]]
        if len(set(ids)) != len(ids) or entry["count"] != len(ids):
            raise PinError(f"{path}: {cid} count {entry['count']} != {len(ids)} distinct ids")
        if entry["digest"] != ids_digest(ids):
            raise PinError(f"{path}: {cid} digest does not match its ids")
        contracts[cid] = frozenset(ids)
    return Pins(cutoff=cutoff, contracts=contracts)


def cutoff_too_recent(cutoff: datetime, now: datetime) -> str | None:
    """Why ``cutoff`` is closer than MIN_CUTOFF_AGE to the server's ``now()``, or None."""
    if cutoff > now - MIN_CUTOFF_AGE:
        return (
            f"cutoff {cutoff.isoformat()} is not {MIN_CUTOFF_AGE} before the server's "
            f"now() {now.isoformat()}"
        )
    return None


def baseline_problems(pins: Pins, baseline: Pins) -> list[str]:
    """A re-pin may only ADD rows to the committed baseline, at a cutoff no earlier."""
    problems = []
    if pins.cutoff < baseline.cutoff:
        problems.append(f"cutoff {pins.cutoff.isoformat()} is before the baseline's")
    for cid, ids in baseline.contracts.items():
        missing = ids - pins.contracts.get(cid, frozenset())
        if missing:
            problems.append(f"{cid}: {len(missing)} baseline row(s) not pinned")
    return problems


def plan(rows: Sequence[Sequence[Any]], pins: Pins) -> dict[str, list[Any]]:
    """Classify the in-scope rows against the pins."""
    out: dict[str, list[Any]] = {
        "quarantine": [],
        "already": [],
        "other_reason": [],
        "after_cutoff": [],
        "broken": [],
    }
    by_cid: dict[str, list[Sequence[Any]]] = {}
    for r in sorted(rows, key=lambda r: str(r[0])):
        pid, cid = str(r[0]), str(r[1])
        if reason_for(cid) is None:
            out["broken"].append((cid, f"row {pid} is outside the scope (the query is wrong)"))
        elif r[2] > pins.cutoff:
            out["after_cutoff"].append((pid, cid, r[2].isoformat()))
        else:
            by_cid.setdefault(cid, []).append(r)
    if out["after_cutoff"]:
        out["broken"].append(
            ("*", f"{len(out['after_cutoff'])} scope row(s) created after the cutoff")
        )
    for cid in sorted(set(by_cid) | set(pins.contracts)):
        found = by_cid.get(cid, [])
        pinned = pins.contracts.get(cid, frozenset())
        if len(found) != len(pinned):
            out["broken"].append((cid, f"found {len(found)} rows, pinned {len(pinned)}"))
            continue
        if ids_digest([str(r[0]) for r in found]) != ids_digest(sorted(pinned)):
            out["broken"].append((cid, "the rows are not the pinned rows (id digest moved)"))
            continue
        reason = reason_for(cid)
        todo = [str(r[0]) for r in found if not r[3] and r[4] is None]
        if todo:
            out["quarantine"].append((cid, reason, todo))
        out["already"].extend(str(r[0]) for r in found if r[3] and r[4] == reason)
        out["other_reason"].extend(
            (str(r[0]), f"quarantined={bool(r[3])} reason={r[4]!r}")
            for r in found
            if r[3] and r[4] != reason
        )
        # Not quarantined, yet a reason is set: the UPDATE (which requires a NULL reason)
        # would leave it clean while the run reported APPLIED. Refuse instead.
        out["broken"].extend(
            (cid, f"row {r[0]} is unquarantined but carries a reason: {r[4]!r}")
            for r in found
            if not r[3] and r[4] is not None
        )
    return out


def _locked(cur: Any, sql: str, params: tuple[Any, ...] | None, what: str) -> None:
    try:
        cur.execute(sql, params)
    except Exception as exc:
        code = getattr(exc, "pgcode", None)
        if code not in _LOCK_FAILURES:
            raise
        raise RuntimeError(
            f"refused at write time: could not lock {what} within {LOCK_TIMEOUT} "
            f"(SQLSTATE {code}); nothing written, re-run the dry run"
        ) from exc


def _lock(
    cur: Any, sql: str, params: tuple[Any, ...], *, cutoff: datetime | None = None
) -> list[Any]:
    """Lock and return the rows. With ``cutoff`` (--apply), first wait out and hold off every
    writer, and refuse while a transaction from at or before the cutoff is still open."""
    cur.execute(_LOCK_TIMEOUT_SQL, (LOCK_TIMEOUT,))
    if cutoff is not None:
        _locked(cur, _TABLE_LOCK_SQL, None, "the table")
        cur.execute(_OLD_XACT_SQL, (cutoff,))
        old = list(cur.fetchall())
        if old:
            listed = ", ".join(f"pid {r[0]} (xact_start={r[1]}, state={r[2]})" for r in old)
            raise RuntimeError(
                f"refused at write time: {len(old)} open transaction(s) began at or before "
                f"the cutoff and could still insert a row it covers: {listed}; nothing "
                "written, re-run when they end"
            )
    _locked(cur, sql, params, "the rows")
    return list(cur.fetchall())


def run(db: Any, *, apply: bool, pins: Pins, baseline: Pins) -> int:
    print(
        f"pins: cutoff {pins.cutoff.isoformat()}, {len(pins.contracts)} contracts, {pins.rows} rows"
    )
    problems = baseline_problems(pins, baseline)
    for why in problems:
        print(f"  BROKEN pins: {why}")
    if problems:
        print("REFUSED: the pins drop or predate the committed baseline; nothing written.")
        return 1
    too_recent = cutoff_too_recent(pins.cutoff, db.fetch_one("SELECT now()")[0])
    if too_recent:
        print(f"REFUSED: {too_recent}; nothing written.")
        return 1
    for cid, ids in sorted(pins.contracts.items()):
        added = len(ids - baseline.contracts.get(cid, frozenset()))
        if added:
            print(f"  added since the baseline: {cid} +{added} row(s)")
    rows = db.fetch_all(_CHECK_SQL, _SCOPE_PARAMS)
    p = plan(rows, pins)
    n_open = sum(1 for r in rows if r[5])
    print(
        f"  scope rows in the database: {len(rows)} ({n_open} open, {len(rows) - n_open} settled)"
    )
    for cid, _reason, todo in p["quarantine"]:
        print(f"  to quarantine        : {cid} {len(todo)} row(s)")
    print(f"  already (this reason): {len(p['already'])}")
    print(f"  other quarantine     : {len(p['other_reason'])} (left untouched)")
    for pid, why in p["other_reason"]:
        print(f"    other  {pid} {why}")
    for pid, cid, created in p["after_cutoff"]:
        print(f"    after cutoff  {pid} {cid} created_at={created}")
    for cid, why in p["broken"]:
        print(f"  BROKEN {cid}: {why}")
    if p["broken"]:
        print(
            "REFUSED: the database no longer matches the pins; nothing written. Rows after "
            "the cutoff need an operator re-pin (--measure)."
        )
        return 1
    if not apply:
        print("DRY RUN: nothing written. The operator re-runs with --apply.")
        return 0
    written = 0
    with db.transaction() as conn:
        with conn.cursor() as cur:
            locked = plan(_lock(cur, _LOCK_SQL, _SCOPE_PARAMS, cutoff=pins.cutoff), pins)
            if locked != p:
                raise RuntimeError(
                    "refused at write time: the plan changed since the report; "
                    "nothing written, re-run the dry run"
                )
            for cid, reason, todo in locked["quarantine"]:
                cur.execute(_QUARANTINE_SQL, (reason, todo, DOMAIN, cid, pins.cutoff))
                if cur.rowcount != len(todo):
                    raise RuntimeError(f"{cid}: touched {cur.rowcount} rows, planned {len(todo)}")
                written += cur.rowcount
    print(f"APPLIED: quarantined {written} row(s).")
    return 0


def plan_restore(rows: Sequence[Sequence[Any]]) -> dict[str, list[Any]]:
    """Group the rows carrying this script's reasons. A row this script could not have
    written refuses: a row outside economics, a reason on the wrong series, a backtest row,
    or an unquarantined row."""
    out: dict[str, list[Any]] = {"restore": [], "broken": []}
    by_cid: dict[str, list[str]] = {}
    for r in sorted(rows, key=lambda r: str(r[0])):
        pid, cid = str(r[0]), str(r[1])
        if r[5] != DOMAIN:
            out["broken"].append((cid, f"row {pid} is outside domain {DOMAIN}"))
            continue
        if r[3] != reason_for(cid):
            out["broken"].append((cid, f"row {pid} carries the other group's reason"))
            continue
        if r[4]:
            out["broken"].append((cid, f"row {pid} is a backtest row"))
            continue
        if not r[2]:
            out["broken"].append((cid, f"row {pid} carries the reason unquarantined"))
            continue
        by_cid.setdefault(cid, []).append(pid)
    out["restore"] = [(cid, reason_for(cid), ids) for cid, ids in sorted(by_cid.items())]
    return out


def restore(db: Any, *, apply: bool) -> int:
    params = (list(REASONS),)
    p = plan_restore(db.fetch_all(_RESTORE_CHECK_SQL, params))
    total = sum(len(ids) for _c, _r, ids in p["restore"])
    print(f"restore: {total} row(s) carry this script's reasons")
    for cid, _reason, ids in p["restore"]:
        print(f"  to restore           : {cid} {len(ids)} row(s)")
    for cid, why in p["broken"]:
        print(f"  BROKEN {cid}: {why}")
    if p["broken"]:
        print("REFUSED: nothing written.")
        return 1
    if not apply:
        print("RESTORE DRY RUN: nothing written. The operator re-runs with --restore --apply.")
        return 0
    written = 0
    with db.transaction() as conn:
        with conn.cursor() as cur:
            locked = plan_restore(_lock(cur, _RESTORE_LOCK_SQL, params))
            if locked != p:
                raise RuntimeError(
                    "refused at write time: the plan changed since the report; "
                    "nothing written, re-run the dry run"
                )
            for cid, reason, ids in locked["restore"]:
                cur.execute(_RESTORE_SQL, (ids, DOMAIN, cid, reason))
                if cur.rowcount != len(ids):
                    raise RuntimeError(f"{cid}: touched {cur.rowcount} rows, planned {len(ids)}")
                written += cur.rowcount
    print(f"RESTORED: un-quarantined {written} row(s).")
    return 0


def measure(db: Any, *, cutoff: datetime, out: Path) -> int:
    """READ-ONLY: write a pin file of the in-scope rows created at or before ``cutoff``."""
    now = db.fetch_one("SELECT now()")[0]
    too_recent = cutoff_too_recent(cutoff, now)
    if too_recent:
        print(f"REFUSED: {too_recent}; nothing written.")
        return 1
    if out.exists():
        print(f"REFUSED: {out} exists; nothing written.")
        return 1
    rows = db.fetch_all(_CHECK_SQL, _SCOPE_PARAMS)
    by_cid: dict[str, list[str]] = {}
    for r in rows:
        if reason_for(str(r[1])) is None:
            print(f"REFUSED: row {r[0]} is outside the scope (the query is wrong).")
            return 1
        if r[2] <= cutoff:
            by_cid.setdefault(str(r[1]), []).append(str(r[0]))
    doc = {
        "issue": "#2593/#2594",
        "cutoff": cutoff.isoformat(),
        "measured_at": now.isoformat(),
        "measured_by": "quarantine_economics_cpi_fed_2593_2594.py --measure (read-only)",
        "contracts": {
            cid: {"count": len(ids), "digest": ids_digest(ids), "ids": sorted(ids)}
            for cid, ids in sorted(by_cid.items())
        },
    }
    out.write_text(json.dumps(doc, indent=1) + "\n")
    for cid, entry in doc["contracts"].items():
        print(f"  {cid}|{entry['count']}|{entry['digest']}")
    after = sum(1 for r in rows if r[2] > cutoff)
    print(
        f"MEASURED: {sum(len(v) for v in by_cid.values())} row(s) in {len(by_cid)} contracts "
        f"at or before {cutoff.isoformat()} ({after} after) -> {out}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--restore", action="store_true", help="reverse this script's rows")
    mode.add_argument("--measure", action="store_true", help="read-only: write a pin file")
    ap.add_argument("--apply", action="store_true", help="write (default: dry run)")
    ap.add_argument("--pins", type=Path, default=BASELINE_PATH, help="pin file to apply")
    ap.add_argument("--cutoff", help="--measure: UTC instant, e.g. 2026-10-19T02:00:00Z")
    ap.add_argument("--out", type=Path, help="--measure: the pin file to write")
    args = ap.parse_args(argv)
    if args.measure and (args.apply or not args.cutoff or not args.out):
        ap.error("--measure takes --cutoff and --out, never --apply")
    try:
        pins = baseline = load_pins(BASELINE_PATH)
        if args.pins != BASELINE_PATH:
            pins = load_pins(args.pins)
        cutoff = parse_instant(args.cutoff) if args.measure else None
    except PinError as exc:
        print(f"BROKEN: {exc}", file=sys.stderr)
        return 1
    try:
        from sibyl.db import SibylDatabase

        db = SibylDatabase.from_env()
    except Exception as exc:  # noqa: BLE001
        print(f"BROKEN: cannot open the database: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    try:
        if args.measure:
            assert cutoff is not None
            return measure(db, cutoff=cutoff, out=args.out)
        if args.restore:
            return restore(db, apply=args.apply)
        return run(db, apply=args.apply, pins=pins, baseline=baseline)
    except Exception as exc:  # noqa: BLE001
        print(f"FAILED, rolled back: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
