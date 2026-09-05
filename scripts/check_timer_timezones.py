#!/usr/bin/env python3
"""Every ``OnCalendar=`` that encodes a wall-clock rule must name its zone.

systemd evaluates a bare ``OnCalendar=`` in the HOST's local zone. gmk is
``America/New_York``, so a unit documented as UTC fires four or five hours from
where its own comment says — and moves by an hour twice a year, in a system
whose settlement and session boundaries are the thing being scheduled around.

Measured 2026-09-05: of 189 units with ``OnCalendar=``, 93 carried no zone
token, and 31 of those stated UTC in their own Description or comments.
``sibyl-paper-futures`` says "09:30 ET ≈ 14:30 UTC (ES regular cash session
open)" and fires 14:30 ET — five hours after the open it exists to hit.

Exactly one unit does it correctly, and it is the template:

    OnCalendar=Tue 09:00 America/Chicago

WHY A CHECK RATHER THAN A ONE-OFF SWEEP
    The comments were already right. Being right in prose is what failed — the
    same thing that made `model.py`'s "identical to training" and
    `sibyl-mtm-settle`'s "21:45 UTC" both false. A fix without a gate is one
    more comment.

EXIT CODES follow `monitoring/exit_contract.py`: 0 clean, 2 findings, 1 broken.
A finding is a DETECTION, not a crash.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

#: A zone is named if the OnCalendar line carries a trailing timezone token
#: (`UTC`, or an IANA name like `America/Chicago`), or the unit sets `Timezone=`.
_ONCALENDAR = re.compile(r"^\s*OnCalendar\s*=\s*(?P<spec>.+?)\s*$", re.MULTILINE)
_HAS_ZONE = re.compile(r"(?:\b(?:UTC|GMT)\b|\b[A-Za-z]+/[A-Za-z_+\-0-9]+\b)\s*$")
_TIMEZONE_DIRECTIVE = re.compile(r"^\s*Timezone\s*=", re.MULTILINE)

#: Text that claims a zone the token does not state. Deliberately narrow: this
#: flags a unit whose PROSE and whose SCHEDULE disagree, which is the failure
#: that shipped, rather than every unit lacking a token.
_CLAIMS_ZONE = re.compile(r"\b(UTC|GMT|E[SD]T|C[SD]T|M[SD]T|P[SD]T|ET|CT|MT|PT)\b")


def scan(root: Path) -> tuple[list[dict], list[dict]]:
    """Return (missing_zone, contradicting) findings over ``root``'s timers."""
    missing: list[dict] = []
    contradicting: list[dict] = []
    for path in sorted(root.rglob("*.timer")):
        try:
            text = path.read_text()
        except OSError:
            continue
        specs = [m.group("spec") for m in _ONCALENDAR.finditer(text)]
        if not specs:
            continue
        if _TIMEZONE_DIRECTIVE.search(text):
            continue
        unzoned = [s for s in specs if not _HAS_ZONE.search(s)]
        if not unzoned:
            continue
        # Only the wall-clock forms are ambiguous. `OnCalendar=daily` and
        # monotonic forms carry no time-of-day rule to misplace.
        unzoned = [s for s in unzoned if re.search(r"\d{1,2}:\d{2}", s)]
        if not unzoned:
            continue
        entry = {"unit": path.name, "path": str(path), "specs": unzoned}
        claim = _CLAIMS_ZONE.search(text)
        if claim:
            entry["claims"] = claim.group(1)
            contradicting.append(entry)
        else:
            missing.append(entry)
    return missing, contradicting


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default="deploy", help="directory to scan")
    ap.add_argument(
        "--strict",
        action="store_true",
        help="also fail on units that merely lack a zone without claiming one",
    )
    args = ap.parse_args(argv)

    root = Path(args.root)
    if not root.is_dir():
        print(f"BROKEN: {root} is not a directory — nothing scanned", file=sys.stderr)
        return 1

    missing, contradicting = scan(root)

    # A unit whose own text names a zone its schedule does not is the shipped
    # defect: two statements about one instant, and the one that executes is the
    # one nobody reads.
    for e in contradicting:
        print(f"CONTRADICTS: {e['unit']} says {e['claims']} but OnCalendar has no zone token")
        for s in e["specs"]:
            print(f"    OnCalendar={s}")
    if args.strict:
        for e in missing:
            print(f"NO ZONE: {e['unit']}")
            for s in e["specs"]:
                print(f"    OnCalendar={s}")

    total = len(contradicting) + (len(missing) if args.strict else 0)
    if total:
        print(
            f"\n{total} unit(s). Add the zone the unit MEANS, e.g.\n"
            "    OnCalendar=Tue 09:00 America/Chicago      (a market boundary)\n"
            "    OnCalendar=*-*-* 06:30:00 UTC             (a genuine UTC instant)\n"
            "A market/session rule takes the IANA zone, never a UTC approximation:\n"
            "'09:30 ET ≈ 14:30 UTC' is true for part of the year only.",
            file=sys.stderr,
        )
        return 2
    print(f"all timers under {root} name their zone")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
