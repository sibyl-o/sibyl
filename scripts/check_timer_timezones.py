#!/usr/bin/env python3
"""Every ``OnCalendar=`` that encodes a wall-clock rule must name its zone, and
must name the SAME one its own prose does.

systemd evaluates a bare ``OnCalendar=`` in the HOST's local zone. gmk is
``America/New_York``, so a unit documented as UTC fires four or five hours from
where its own comment says — and moves by an hour twice a year, in a system
whose settlement and session boundaries are the thing being scheduled around.

Measured 2026-09-05: of 189 units with ``OnCalendar=``, 93 carried no zone
token, and 31 of those stated UTC in their own Description or comments.
``sibyl-paper-futures`` says "09:30 ET ≈ 14:30 UTC (ES regular cash session
open)" and fires 14:30 ET — five hours after the open it exists to hit.

WHY A CHECK RATHER THAN A ONE-OFF SWEEP
    The comments were already right. Being right in prose is what failed — the
    same thing that made `model.py`'s "identical to training" and
    `sibyl-mtm-settle`'s "21:45 UTC" both false. A fix without a gate is one
    more comment.

WHAT COUNTS AS A CONTRADICTION
    A comment names a zone for two different reasons, and only one of them is a
    claim about the schedule:

        # 09:30 ET — NYSE cash open              <- claims THIS fires at 09:30 ET
        # after CME pit close (16:00 CT)         <- states a fact about the world

    Flagging the second produces noise that gets the gate bypassed. So a prose
    zone contradicts only when it names the SAME CLOCK TIME as the schedule with
    a DIFFERENT zone: `OnCalendar=02:00 America/New_York` against "02:00 UTC" is
    two statements about one instant, while "16:00 CT" next to an 18:00 schedule
    is describing something else entirely.

    This also closes the hole panel review found on 2026-09-05: the first version
    returned early once a schedule carried ANY zone token, so it could see a bare
    schedule contradicting its prose but not a zoned one. That is precisely the
    state this branch created in 18 units — pinned host-local while their
    comments still documented UTC — and the gate went green over its own change.

KNOWN LIMITATION: A QUOTED ANTI-EXAMPLE READS AS A CLAIM
    A comment that spells out a WRONG spec in order to warn against it —
    "re-zoning this to `Mon 22:00 America/New_York` would invert the
    ordering" — is indistinguishable from a comment asserting that spec,
    because both are a time stamped with a zone. This fired on
    sibyl-festina-v7-bootstrap the first time such a warning was written.
    Separating them would mean parsing intent out of prose, so the
    convention is to describe the wrong configuration rather than spell it:
    "re-zoning while keeping the same wall-clock digits". Cheaper than a
    heuristic that would eventually mis-classify a real contradiction.

DEFERRALS ARE MECHANISM, NOT PROSE
    A contradiction that is acknowledged but not yet resolvable takes

        # TZ-DEFERRED(2026-10-15): upstream feed timing unmeasured

    which suppresses the finding UNTIL that date and then stops. A comment
    saying "open question" is the prose-instead-of-mechanism failure this script
    exists to catch; a waiver that expires cannot be forgotten.

EXIT CODES follow `monitoring/exit_contract.py`: 0 clean, 2 findings, 1 broken.
A finding is a DETECTION, not a crash.
"""

from __future__ import annotations

import argparse
import re
import sys
from datetime import date
from pathlib import Path

_ONCALENDAR = re.compile(r"^\s*OnCalendar\s*=\s*(?P<spec>.+?)\s*$", re.MULTILINE)
_TIMEZONE_DIRECTIVE = re.compile(r"^\s*Timezone\s*=\s*(?P<tz>\S+)", re.MULTILINE)

#: An IANA zone is `Area/City` with a REAL tz-database area. Accepting any
#: slash-separated pair made "STOP/GO", "NaN/anomaly", "I/O" and
#: "ingest/training" read as timezones, which false-flagged six units on the
#: first run of this rule. A lint that fires on prose punctuation gets bypassed.
_IANA_AREA = (
    r"(?:Africa|America|Antarctica|Arctic|Asia|Atlantic|Australia|Brazil"
    r"|Canada|Chile|Etc|Europe|Indian|Mexico|Pacific|US)"
)
_IANA = _IANA_AREA + r"/[A-Za-z_+\-0-9]+"

#: Abbreviations a comment uses for a zone.
_ABBREV = r"UTC|GMT|E[SD]T|C[SD]T|M[SD]T|P[SD]T|ET|CT|MT|PT"

#: A trailing zone token on the calendar line: `UTC`, or an IANA `Area/City`.
_ZONE_TOKEN = re.compile(r"(?:\b(?P<utc>UTC|GMT)\b|\b(?P<iana>" + _IANA + r"))\s*$")

#: A time-of-day in a spec, e.g. `09:30:00` or `9:30`.
_SPEC_TIME = re.compile(r"\b(?P<h>\d{1,2}):(?P<m>\d{2})(?::\d{2})?\b")

#: A time-of-day STAMPED WITH a zone, in prose: "14:30 UTC", "09:30 ET",
#: "16:45 America/Chicago", "02:00Z". That pairing is the signature of an author
#: CONVERTING between zones — which is where the arithmetic went wrong — and it
#: is why "02:00 local" is correctly ignored: it names no zone to disagree with.
_PROSE_TIME_ZONE = re.compile(
    r"\b(?P<h>\d{1,2}):(?P<m>\d{2})(?::\d{2})?\s*"
    r"(?P<zone>" + _ABBREV + r"|Z|" + _IANA + r")\b"
)

_TZ_DEFERRED = re.compile(r"TZ-DEFERRED\(\s*(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2})\s*\)")

#: Zone name -> comparison family. Two names in one family agree; a name in no
#: family is compared literally. `America/Phoenix` is Mountain-by-clock only in
#: summer, so it is its OWN family — an over-eager equivalence there would
#: silently bless the one US zone that ignores DST.
_FAMILY: dict[str, str] = {
    "UTC": "UTC",
    "GMT": "UTC",
    "Z": "UTC",
    "ET": "EASTERN",
    "EST": "EASTERN",
    "EDT": "EASTERN",
    "AMERICA/NEW_YORK": "EASTERN",
    "AMERICA/DETROIT": "EASTERN",
    "CT": "CENTRAL",
    "CST": "CENTRAL",
    "CDT": "CENTRAL",
    "AMERICA/CHICAGO": "CENTRAL",
    "MT": "MOUNTAIN",
    "MST": "MOUNTAIN",
    "MDT": "MOUNTAIN",
    "AMERICA/DENVER": "MOUNTAIN",
    "PT": "PACIFIC",
    "PST": "PACIFIC",
    "PDT": "PACIFIC",
    "AMERICA/LOS_ANGELES": "PACIFIC",
}


def _family(zone: str) -> str:
    """Map a zone name to its comparison family (or itself, upper-cased)."""
    return _FAMILY.get(zone.upper(), zone.upper())


def _schedule_zone(spec: str) -> str | None:
    """The zone a spec names, or ``None`` when it inherits the host's."""
    m = _ZONE_TOKEN.search(spec)
    if not m:
        return None
    return m.group("utc") or m.group("iana")


def scan(root: Path, *, today: date | None = None) -> tuple[list[dict], list[dict]]:
    """Return ``(missing_zone, contradicting)`` findings over ``root``'s timers.

    ``missing`` = a wall-clock schedule with no zone token and no prose claim to
    check it against. ``contradicting`` = prose and schedule that name the same
    clock time in different zones, which is two statements about one instant.
    """
    today = today or date.today()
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

        # Only wall-clock forms are ambiguous. `OnCalendar=daily` and monotonic
        # forms carry no time-of-day rule to misplace.
        specs = [s for s in specs if _SPEC_TIME.search(s)]
        if not specs:
            continue

        # A unit-level `Timezone=` applies to every spec in the file.
        directive = _TIMEZONE_DIRECTIVE.search(text)
        unit_tz = directive.group("tz") if directive else None

        deferral = _TZ_DEFERRED.search(text)
        deferred_until: date | None = None
        if deferral:
            try:
                deferred_until = date.fromisoformat(deferral.group("date"))
            except ValueError:
                deferred_until = None  # fail-closed: unparseable is not a licence

        # Every (time, zone) pair the PROSE asserts. Comments and Description
        # only — never the OnCalendar lines themselves, which would compare each
        # spec against itself and always agree.
        prose = "\n".join(
            ln for ln in text.splitlines() if not ln.lstrip().startswith("OnCalendar")
        )
        claims = {
            (int(m.group("h")), int(m.group("m"))): m.group("zone")
            for m in _PROSE_TIME_ZONE.finditer(prose)
        }

        # Any zone-STAMPED time in the prose, for the unzoned case below.
        any_claim = next(iter(claims.items()), None)

        conflicts: list[str] = []
        unzoned: list[str] = []
        claimed_zone: str | None = None
        for spec in specs:
            zone = _schedule_zone(spec) or unit_tz
            tm = _SPEC_TIME.search(spec)
            assert tm is not None  # filtered above
            key = (int(tm.group("h")), int(tm.group("m")))
            claimed = claims.get(key)

            if zone is None:
                # A bare schedule inherits whatever the host happens to be set
                # to, so it cannot be honouring ANY zone the file names except by
                # luck. The same-instant rule below is too narrow here: the
                # shipped defect wrote "09:30 ET ≈ 14:30 UTC" above a bare
                # `14:30`, where the prose time and the spec time deliberately
                # DIFFER — that is the author converting, and getting it wrong.
                if any_claim is not None:
                    claimed_zone = claimed or any_claim[1]
                    conflicts.append(f"{spec}   (prose says {claimed_zone})")
                else:
                    unzoned.append(spec)
                continue

            # A zoned schedule is only wrong where it disagrees about ONE
            # instant. Comparing every zone the prose mentions would flag
            # "after CME pit close (16:00 CT)" next to an 18:00 America/New_York
            # schedule, which is a fact about the world, not a claim about when
            # this fires — and that noise is how a gate gets bypassed.
            if claimed is not None and _family(zone) != _family(claimed):
                claimed_zone = claimed
                conflicts.append(f"{spec}   (prose says {claimed})")

        if conflicts and deferred_until and deferred_until > today:
            continue  # an unexpired, machine-readable hold

        if conflicts:
            entry = {
                "unit": path.name,
                "path": str(path),
                "specs": conflicts,
                "claims": claimed_zone,
            }
            if deferred_until is not None:
                entry["expired_deferral"] = deferral.group("date")  # type: ignore[union-attr]
            contradicting.append(entry)
        elif unzoned:
            missing.append({"unit": path.name, "path": str(path), "specs": unzoned})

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
        if "expired_deferral" in e:
            print(f"EXPIRED DEFERRAL: {e['unit']} (TZ-DEFERRED {e['expired_deferral']} has passed)")
        else:
            print(f"CONTRADICTS: {e['unit']}")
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
            "'09:30 ET ≈ 14:30 UTC' is true for part of the year only.\n"
            "Cannot resolve one yet? Hold it with an EXPIRING waiver, not a comment:\n"
            "    # TZ-DEFERRED(2026-10-15): upstream feed timing unmeasured",
            file=sys.stderr,
        )
        return 2
    print(f"all timers under {root} agree with their own documentation")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
