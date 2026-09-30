#!/usr/bin/env python3
# scripts/quarantine_weather_post_cutoff_quotes.py
"""Flag the weather cohort legs whose QUOTE was observed after the forecast cutoff.

WHY
---
The weather tournament scores a θ on the latest pass recorded BEFORE the event's forecast
cutoff (10:00 station-local on the target date, ``weather_fitness.FORECAST_CUTOFF_LOCAL``).
The recording writer stamps a pass's ``predicted_at`` once, then GAP-FILLS legs it had not
recorded yet, carrying each gap-filled leg's quote (``quote_bid_cents`` /
``quote_ask_cents``, observed at ``quote_observed_at``). So a pass predicted before the
cutoff can carry a leg whose market quote was observed AFTER it. The market had by then
seen part of the day's temperature: a look-ahead. θ blends the model with that mid, so
the leak favours θ.

The scorer's own cutoff check reads ``predicted_at`` only, so it cannot see this. The
fix for NEW rows is in the writer. This script corrects the rows already written, with
the house mechanism: migration 052's ``quarantined`` flag. The flag excludes a row from
the scorer's cohort (``weather_fitness._COHORT_SQL``: ``AND NOT COALESCE(quarantined,
FALSE)``) WITHOUT deleting it. The scorer then treats the leg as unpriced: its
probability goes to the rest of the ladder, and the event is still scored.

It is a DATA correction, not a change to the pre-registered rule. The v3 bar has scored no
round yet (the first is Mon 2026-10-05), so excluding these rows beforehand changes no
decision already made.

THE ORACLE IS THE SCORER'S OWN
------------------------------
- The event's target date and city come from ``weather_fitness._parse_event_key``.
- The cutoff instant comes from ``weather_fitness.forecast_cutoff_utc`` (10:00 in the
  station's own time zone).
- The cohort's strategy and epoch are ``COHORT_STRATEGY`` and ``WEATHER_FITNESS_EPOCH_UTC``.

Those are imported, never retyped. The scan's WHERE is written out, and a test pins it
clause by clause against ``weather_fitness._COHORT_SQL``: it is the scorer's cohort (the
weather domain, the strategy, record-only, not backtest, not quarantined, predicted at or
after the epoch), LESS the settlement window (unsettled rows will be scored once they
settle), PLUS a quote time. So this script and the scorer cannot disagree about the
cutoff, or about which rows are scored, without a test going red.

A row is flagged iff ``predicted_at < cutoff <= quote_observed_at``: a pre-cutoff pass
carrying a quote observed at or after the cutoff. Rows are left alone when:
- they were predicted at or after the cutoff (the scorer already excludes them,
  ``after_forecast_cutoff``);
- they have no quote time;
- their event cannot be placed on a station's calendar (reported, for manual review).

WHAT IT TOUCHES
---------------
``quarantined`` and ``quarantine_reason`` on the selected rows, by primary key, and
nothing else: no other column, no other table, no series purge. Idempotent: an
already-quarantined row is neither selected nor written, so a second ``--apply`` flags 0
rows. A row already quarantined under ANOTHER reason is never overwritten; the look-ahead
ones among them are reported by reason.

``--restore --apply`` un-flags exactly the rows carrying :data:`REASON`.

PERSISTENCE. ``SibylDatabase.execute`` commits per call (``src/sibyl/db.py:379-391``:
a fresh connection, ``cur.execute``, then ``conn.commit()`` at :389). After the write,
the result is re-read on a SEPARATE database handle (``main`` opens a second one). The
write landed only if every selected row now reads ``quarantined IS TRUE`` with
:data:`REASON`; otherwise the exit code is 1. The restore re-reads too, and reports what
it actually un-flagged.

WHOLE PASSES. The scorer still scores an event whose pass keeps some clean legs: the
quarantined legs go to the rest-of-ladder cell. If EVERY scanned leg of a pass is
flagged, the pass is gone: the scorer drops the event, or scores an older pass. Each such
pass is reported as WHOLE-PASS (report only).

RUNBOOK (the operator; order matters)
-------------------------------------
Run ``--apply`` only AFTER the writer fix (#2437) is deployed and the paper-weather
daemons are restarted. Before that, a leg leaked after the scan escapes it.

1. On gmk's own clean checkout of the MERGED commit: assert that ``git rev-parse HEAD``
   contains the writer fix, and that the paper-weather units started after it
   (``systemctl --user show -p ExecMainStartTimestamp``). The script prints the commit
   it runs from as ``code:``.
2. ``set -a; . /etc/sibyl/env; set +a``
3. ``.venv/bin/python scripts/quarantine_weather_post_cutoff_quotes.py`` (dry-run)
4. ``.venv/bin/python scripts/quarantine_weather_post_cutoff_quotes.py --apply``
5. The dry-run again: expect ``LOOK-AHEAD, to quarantine: 0``.

Undo: ``--restore --apply``.

Exit code: 0; 1 when a write did not land (``--apply`` or ``--restore --apply``).
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from sibyl.research.weather_fitness import (  # noqa: E402
    COHORT_STRATEGY,
    WEATHER_FITNESS_EPOCH_UTC,
    _parse_event_key,
    forecast_cutoff_utc,
)

#: Stamped into ``quarantine_reason`` on every row this script flags, and the ONLY key
#: ``--restore`` matches on. A PERMANENT on-disk key: never edit it after a flag run.
REASON = "weather: quote observed after the forecast cutoff (look-ahead)"

DOMAIN = "weather"

#: The scorer's cohort (``weather_fitness._COHORT_SQL``'s filters, less its settlement
#: window), restricted to rows that carry a quote time. Unsettled rows are included:
#: they will be scored once they settle.
_COLUMNS = "prediction_id, contract_id, event_ticker, predicted_at, quote_observed_at"
_COHORT = (
    "WHERE domain = %(domain)s AND strategy = %(strategy)s AND record_only AND NOT is_backtest "
)
_WITH_QUOTE_TIME = "AND predicted_at >= %(epoch)s AND quote_observed_at IS NOT NULL "
_ORDER = "ORDER BY event_ticker, contract_id, predicted_at, prediction_id"
_SCAN = (
    f"SELECT {_COLUMNS} FROM alpha_event_ledger {_COHORT}"
    f"AND NOT COALESCE(quarantined, FALSE) {_WITH_QUOTE_TIME}{_ORDER}"
)

#: The same cohort, but rows ALREADY quarantined under another reason: report only.
#: Their look-ahead ones are counted by reason, and never written.
_SCAN_FOREIGN = (
    f"SELECT {_COLUMNS}, quarantine_reason FROM alpha_event_ledger {_COHORT}"
    f"AND COALESCE(quarantined, FALSE) AND quarantine_reason IS DISTINCT FROM %(reason)s "
    f"{_WITH_QUOTE_TIME}{_ORDER}"
)

#: Flag by primary key. ``NOT COALESCE(quarantined, FALSE)`` is repeated: the scan and the
#: write are separate statements, and a row another pass flagged in between keeps its
#: own reason.
_FLAG = (
    "UPDATE alpha_event_ledger "
    "SET quarantined = TRUE, quarantine_reason = %(reason)s "
    "WHERE prediction_id = ANY(%(ids)s::uuid[]) "
    "AND NOT COALESCE(quarantined, FALSE)"
)

_COUNT_FLAGGED = (
    "SELECT count(*) AS n FROM alpha_event_ledger "
    "WHERE prediction_id = ANY(%(ids)s::uuid[]) "
    "AND quarantined IS TRUE AND quarantine_reason = %(reason)s"
)

_RESTORE = (
    "UPDATE alpha_event_ledger "
    "SET quarantined = FALSE, quarantine_reason = NULL "
    "WHERE quarantine_reason = %(reason)s"
)

_COUNT_RESTORABLE = (
    "SELECT count(*) AS n FROM alpha_event_ledger WHERE quarantine_reason = %(reason)s"
)


def _aware(ts: Any) -> datetime | None:
    """A TIMESTAMPTZ arrives aware; a naive value is read as UTC, so a comparison never
    raises mid-scan."""
    if not isinstance(ts, datetime):
        return None
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)


@dataclass
class Scan:
    """One scan's split of the scanned rows."""

    to_flag: list[dict[str, Any]] = field(default_factory=list)
    quote_before_cutoff: int = 0
    predicted_after_cutoff: int = 0
    unplaceable: list[dict[str, Any]] = field(default_factory=list)
    #: (event, predicted_at) -> scanned pre-cutoff legs of that pass.
    pass_legs: Counter[tuple[str, datetime]] = field(default_factory=Counter)

    def by_city_date(self) -> Counter[tuple[str, str]]:
        return Counter((r["city"], r["target"]) for r in self.to_flag)

    def passes(self) -> list[tuple[str, datetime, int, int]]:
        """Each pass holding a flagged leg: (event, predicted_at, flagged, scanned legs)."""
        flagged = Counter((r["event_ticker"], r["predicted"]) for r in self.to_flag)
        return [(e, at, n, self.pass_legs[(e, at)]) for (e, at), n in sorted(flagged.items())]


def classify(rows: list[dict[str, Any]]) -> Scan:
    """Split scanned rows. A row is look-ahead iff its event places on a station's
    calendar and ``predicted_at < cutoff <= quote_observed_at``. Pure: no database."""
    scan = Scan()
    for r in rows:
        parsed = _parse_event_key(str(r.get("event_ticker") or ""))
        cutoff = forecast_cutoff_utc(*parsed) if parsed is not None else None
        predicted, quoted = _aware(r.get("predicted_at")), _aware(r.get("quote_observed_at"))
        if parsed is None or cutoff is None or predicted is None or quoted is None:
            scan.unplaceable.append(r)
            continue
        if predicted >= cutoff:
            scan.predicted_after_cutoff += 1
            continue
        scan.pass_legs[(str(r.get("event_ticker")), predicted)] += 1
        if quoted >= cutoff:
            target, city = parsed
            scan.to_flag.append(
                {**r, "cutoff": cutoff, "city": city, "target": str(target),
                 "predicted": predicted, "quoted": quoted}
            )  # fmt: skip
        else:
            scan.quote_before_cutoff += 1
    return scan


def _count(db: Any, sql: str, params: dict[str, Any]) -> int:
    (row,) = db.fetch_all_dicts(sql, params)
    return int(row["n"])


def _restore(db: Any, verify: Any, *, apply: bool) -> int:
    n = _count(db, _COUNT_RESTORABLE, {"reason": REASON})
    print(f"restore: {n} row(s) carry quarantine_reason={REASON!r}")
    if not apply:
        print("restore: DRY-RUN (pass --apply to un-flag them)")
        return 0
    if n:
        db.execute(_RESTORE, {"reason": REASON})
    left = _count(verify, _COUNT_RESTORABLE, {"reason": REASON})
    print(f"restore: un-flagged {n - left} row(s); {left} still carry the reason")
    return 0 if left == 0 else 1


def _checkout_head() -> str:
    """The commit this script runs from, for the runbook's record (best effort)."""
    here = Path(__file__).resolve().parent
    for cwd in (here, Path.cwd()):
        try:
            out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=cwd, capture_output=True,
                                 text=True, timeout=10, check=True)  # fmt: skip
            return out.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            continue
    return "unknown"


def _report_foreign(db: Any) -> None:
    rows = db.fetch_all_dicts(
        _SCAN_FOREIGN,
        {"domain": DOMAIN, "strategy": COHORT_STRATEGY, "epoch": WEATHER_FITNESS_EPOCH_UTC,
         "reason": REASON},
    )  # fmt: skip
    by_reason = Counter(str(r.get("quarantine_reason")) for r in classify(rows).to_flag)
    total = sum(by_reason.values())
    print(
        f"  look-ahead rows already quarantined under ANOTHER reason (report only, never "
        f"overwritten): {total}"
    )
    for reason, n in sorted(by_reason.items()):
        print(f"    {reason!r}: {n}")


def run(db: Any, *, apply: bool = False, restore: bool = False, verify_db: Any = None) -> int:
    """The whole pass on ``db`` (``fetch_all_dicts`` and ``execute``). A write is
    re-read on ``verify_db`` (``main`` passes a second handle; default ``db``)."""
    verify = verify_db if verify_db is not None else db
    print(f"code: {_checkout_head()}")
    if restore:
        return _restore(db, verify, apply=apply)
    rows = db.fetch_all_dicts(
        _SCAN, {"domain": DOMAIN, "strategy": COHORT_STRATEGY, "epoch": WEATHER_FITNESS_EPOCH_UTC}
    )
    scan = classify(rows)
    print(
        f"quarantine scan: {DOMAIN} cohort {COHORT_STRATEGY!r}, predicted since "
        f"{WEATHER_FITNESS_EPOCH_UTC.isoformat()}, un-quarantined, with a quote time"
    )
    print(f"  scanned rows: {len(rows)}")
    print(f"  quote observed before the cutoff (kept): {scan.quote_before_cutoff}")
    print(
        "  predicted at or after the cutoff (kept; the scorer already excludes them): "
        f"{scan.predicted_after_cutoff}"
    )
    print(f"  unplaceable event (kept; review manually): {len(scan.unplaceable)}")
    for r in scan.unplaceable:
        print(f"    {r.get('prediction_id')} {r.get('contract_id')} {r.get('event_ticker')!r}")
    print(f"  LOOK-AHEAD, to quarantine: {len(scan.to_flag)}")
    for (city, target), n in sorted(scan.by_city_date().items()):
        print(f"    {city} {target}: {n}")
    for r in scan.to_flag:
        print(
            f"    {r['prediction_id']} {r['contract_id']} "
            f"predicted_at={r['predicted'].isoformat()} "
            f"quote_observed_at={r['quoted'].isoformat()} cutoff={r['cutoff'].isoformat()}"
        )
    print("  passes holding a flagged leg (flagged of scanned pre-cutoff legs):")
    for event, at, n, legs in scan.passes():
        whole = (
            "  WHOLE-PASS: the scorer drops this event, or scores an older pass"
            if n == legs
            else ""
        )
        print(f"    {event} @ {at.isoformat()}: {n} of {legs}{whole}")
    _report_foreign(db)
    if not apply:
        print("  DRY-RUN: pass --apply to flag them")
        return 0
    if not scan.to_flag:
        print("  nothing new to flag")
        return 0
    ids = [str(r["prediction_id"]) for r in scan.to_flag]
    db.execute(_FLAG, {"reason": REASON, "ids": ids})
    flagged = _count(verify, _COUNT_FLAGGED, {"reason": REASON, "ids": ids})
    print(f"  flagged {flagged} of {len(ids)} row(s) quarantined, reason={REASON!r}")
    return 0 if flagged == len(ids) else 1


def _open_db() -> Any:
    """``SibylDatabase.from_env()``: the bare constructor defaults to an empty password."""
    from sibyl.db import SibylDatabase

    return SibylDatabase.from_env()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--apply", action="store_true", help="write (default: dry-run)")
    ap.add_argument("--restore", action="store_true", help="UN-FLAG the rows this script flagged")
    args = ap.parse_args(argv)
    # The write is verified on a SECOND handle (its own pool, so its own connection).
    return run(_open_db(), apply=args.apply, restore=args.restore, verify_db=_open_db())


if __name__ == "__main__":
    raise SystemExit(main())
