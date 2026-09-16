#!/usr/bin/env python3
"""Every ``OnCalendar=`` names a zone that exists, and names the SAME one its
own prose does.

The first clause is UNCONDITIONAL — there is no wall-clock/cadence distinction,
because the distinction is what 17 of the 42 units hid behind.

systemd evaluates a bare ``OnCalendar=`` in the HOST's local zone. gmk is
``America/New_York``, so a unit documented as UTC fires four or five hours from
where its own comment says — and moves by an hour twice a year, in a system
whose settlement and session boundaries are the thing being scheduled around.

Measured 2026-09-05: of 189 units with ``OnCalendar=``, 93 carried no zone
token, and 31 of those stated UTC in their own Description or comments.
``sibyl-paper-futures`` says "09:30 ET ≈ 14:30 UTC (ES regular cash session
open)" and fires 14:30 ET — five hours after the open it exists to hit.

Re-measured 2026-09-16 (#2117): **42** of 189 still carried no zone token — and
the same 42 carried none at the moment #2129 merged, whose commit message read
"every timer now names its zone — 189 of 189". It was never a regression; those
42 were simply never covered, and this gate stayed green over them for ten days
because the missing-zone finding sat behind ``--strict`` and nothing in
``just pre-push`` or CI passed it. Presence is now checked BY DEFAULT.

WHY A CHECK RATHER THAN A ONE-OFF SWEEP
    The comments were already right. Being right in prose is what failed — the
    same thing that made `model.py`'s "identical to training" and
    `sibyl-mtm-settle`'s "21:45 UTC" both false. A fix without a gate is one
    more comment.

WHY PRESENCE IS NOT SHAPE-FILTERED
    The 2026-09-05 version only treated a spec as ambiguous when a
    ``\\d{1,2}:\\d{2}`` fell out of it, reasoning that a cadence has no
    time-of-day to misplace. That let ``OnCalendar=daily`` through — which is
    ``*-*-* 00:00:00``, a civil-day boundary and the most basis-sensitive spec
    in the fleet — along with ``hourly`` and the whole ``*:0/N`` family.
    Seventeen of the 42 were invisible for exactly that reason. The rule is now
    unconditional: EVERY ``OnCalendar=`` names a zone. A rule with no shape
    exception is also a rule no future author has to adjudicate.

    A cadence still takes ``UTC``, and not as a formality. Measured on gmk with
    ``systemd-analyze calendar`` across 2026-11-01: a host-local ``*:0/1`` jumps
    05:59 UTC → 07:00 UTC at fall-back, skipping the repeated local hour — sixty
    real minutes in which the kill-switch monitor does not run. The ``UTC`` form
    covers that hour. At spring-forward the two are identical (both 01:59 EST →
    03:00 EDT, 60 fires each in the window), so this is a one-way improvement.

WHAT IT READS — BOTH HALVES OF A UNIT
    A zone claim lives in the ``.service`` Description as readily as in the
    ``.timer``. ``sibyl-lessons-daily-synth.service`` said "(10:30 UTC)" over a
    timer that had fired 10:30 ET since May, and a checker that globs
    ``*.timer`` cannot see it — three units hid there. The paired service is
    resolved through ``Unit=`` when the timer sets one, else by basename.

THE BASELINE IS A RATCHET, NOT AN ALLOWLIST
    ``scripts/timer_zone_baseline.txt`` holds one content fingerprint per line,
    sorted. A NEW fingerprint fails; a retired one is reported only. Identity is
    ``rule + FILE + the offending spec text`` — never ``path:line`` — so adding a
    comment above a recorded site does not disturb it, and *changing* the spec
    produces a new fingerprint, which fails as new. A unit cannot be renamed or
    reworded out of the baseline. It leaves by naming a zone — or by being
    DELETED or moved out of the scanned root, which retires the fingerprint and
    is reported, never fatal. That third exit is the ratchet's deliberate
    asymmetry: it bounds growth and does not force shrinkage.

    The file ships EMPTY, because all 42 were fixed rather than recorded. An
    empty ratchet and a flat prohibition agree today and diverge the first time
    someone genuinely cannot resolve one: the mechanism makes that a reviewable
    line in a tracked file instead of a bypassed gate.

    Contradictions are NOT baselineable. A unit whose own text names a zone its
    schedule does not is always a hard fail — that is the defect the script was
    written for, and there are currently zero.

WHAT COUNTS AS A CONTRADICTION
    A comment names a zone for two different reasons, and only one of them is a
    claim about the schedule:

        # 09:30 ET — NYSE cash open              <- claims THIS fires at 09:30 ET
        # after CME pit close (16:00 CT)         <- states a fact about the world

    Flagging the second produces noise that gets the gate bypassed. So for a
    ZONED schedule, a prose zone contradicts only when it names the SAME CLOCK
    TIME with a DIFFERENT zone: `OnCalendar=02:00 America/New_York` against
    "02:00 UTC" is two statements about one instant, while "16:00 CT" next to an
    18:00 schedule is describing something else entirely.

    For a BARE schedule the rule is deliberately wider — ANY zone-stamped time in
    the prose convicts it, whatever clock time it names. A bare spec honours no
    zone the file mentions except by luck, and the shipped defect wrote
    "09:30 ET ~ 14:30 UTC" above a bare `14:30`, where the two times differ ON
    PURPOSE because the author was converting. Panel review 2026-09-16 was right
    that the paragraph above, read alone, described only the zoned branch.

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

KNOWN LIMITS OF THE CONTRADICTION HALF (the presence half is unconditional)
    A systemd STEP expression is not enumerated: `00/2:15:00` means hours
    0,2,4,... at :15, and the time regex sees only `2:15`. Enumerating one is a
    parser, not a regex. Comma lists ARE handled — every `H:MM` in a spec is
    compared, not just the first.

    Prose shapes `14:30 (UTC)`, `09:30 AM ET` and numeric offsets are not read as
    claims, and two claims for one clock time keep the last.

    Drop-ins (`*.timer.d/*.conf`) can redefine `OnCalendar=` and are not scanned.
    The repo ships none; if it ever does, this is the line that is wrong.

EXIT CODES follow `monitoring/exit_contract.py`: 0 clean, 2 findings, 1 broken.
A finding is a DETECTION, not a crash. "Broken" includes a scan that covered NO
units: reporting an empty walk as clean is how a gate lies with a true sentence.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
import zoneinfo
from datetime import date
from pathlib import Path

BASELINE = Path("scripts/timer_zone_baseline.txt")

_ONCALENDAR = re.compile(r"^\s*OnCalendar\s*=\s*(?P<spec>.+?)\s*$", re.MULTILINE)
_TIMEZONE_DIRECTIVE = re.compile(r"^\s*Timezone\s*=\s*(?P<tz>\S+)", re.MULTILINE)
_UNIT_DIRECTIVE = re.compile(r"^\s*Unit\s*=\s*(?P<unit>\S+)\s*$", re.MULTILINE)
#: A live OR commented-out OnCalendar line. Neither is prose about the schedule.
_IS_ONCALENDAR_LINE = re.compile(r"^\s*#?\s*OnCalendar\s*=")

#: An IANA zone is `Area/City` with a REAL tz-database area. Accepting any
#: slash-separated pair made "STOP/GO", "NaN/anomaly", "I/O" and
#: "ingest/training" read as timezones, which false-flagged six units on the
#: first run of this rule. A lint that fires on prose punctuation gets bypassed.
_IANA_AREA = (
    r"(?:Africa|America|Antarctica|Arctic|Asia|Atlantic|Australia|Brazil"
    r"|Canada|Chile|Etc|Europe|Indian|Mexico|Pacific|US)"
)
#: `America/Indiana/Indianapolis` and `America/Argentina/Buenos_Aires` are real
#: three-segment zone ids. Verified accepted on gmk:
#:   systemd-analyze calendar "*-*-* 03:00:00 America/Indiana/Indianapolis"
#:   -> Normalized form: *-*-* 03:00:00 America/Indiana/Indianapolis
#: Matching only `Area/City` reported those as NAMING NO ZONE — fail-closed, but
#: the noise kind, and noise is how a gate gets bypassed.
_IANA = _IANA_AREA + r"(?:/[A-Za-z_+\-0-9]+)+"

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


def _rel(path: Path, root: Path) -> str:
    """The unit's path relative to the scanned root, as a stable string."""
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.name


def timer_files(root: Path) -> list[Path]:
    """THE list of units this gate covers. One definition, used by both the scan
    and the summary line.

    Panel review 2026-09-16 found the reason this is a function. With the count
    computed separately from the walk, changing ``rglob`` to ``glob`` here made
    the gate scan zero files — every unit lives in ``deploy/systemd*/``, a
    subdirectory — while still printing "all 210 timer files under deploy: every
    OnCalendar names a zone". The whole suite stayed green, because every test
    writes its fixtures into the root of a tmp_path. A summary that cannot
    disagree with the walk is the only version of that message worth printing.
    """
    return sorted(root.rglob("*.timer"))


def _zone_is_real(token: str) -> bool:
    """Does the tz database know this name? ``America/New_Yrok`` does not.

    A typo'd zone is worse than a missing one: systemd cannot parse the spec, so
    the timer does not fire at all, and a presence-only check calls it correct.
    """
    if token.upper() in {"UTC", "GMT"}:
        return True
    try:
        zoneinfo.ZoneInfo(token)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
        return False
    return True


def fingerprint(rule: str, path: str, spec: str) -> str:
    """Identity of a finding: rule + FILE + offending text. Never path:line.

    Not the line, so a comment added above a recorded site does not rotate its
    fingerprint out of the baseline and fail as "new". Not the text alone, so
    two units sharing ``OnCalendar=hourly`` are two entries and fixing one does
    not silently cover the other.
    """
    digest = hashlib.sha256(f"{rule}\0{path}\0{spec}".encode()).hexdigest()
    return digest[:16]


def load_baseline(path: Path) -> set[str]:
    """Recorded fingerprints. A missing file WAIVES NOTHING.

    It is not a pass and not a failure on its own: with no findings the run is
    clean anyway. What matters is that deleting the file — the obvious way to
    make a ratchet stop ratcheting — records nothing, so every live site reads
    as new and fails loudly.
    """
    if not path.exists():
        return set()
    try:
        body = path.read_text()
    except (OSError, UnicodeDecodeError):
        # A baseline that cannot be read waives nothing, same as an absent one.
        return set()
    out: set[str] = set()
    for line in body.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            out.add(line.split()[0])
    return out


def _schedule_zone(spec: str) -> str | None:
    """The zone a spec names, or ``None`` when it inherits the host's."""
    m = _ZONE_TOKEN.search(spec)
    if not m:
        return None
    return m.group("utc") or m.group("iana")


def _paired_service_text(timer: Path, timer_text: str) -> tuple[str, str | None]:
    """The .service this timer drives, as text, or "" when there is none.

    `Unit=` wins when the timer sets one — several units drive a service whose
    name is not the timer's basename. A template's `%i` is not resolvable from
    the repo (the instance is chosen at enable time), so the literal
    `foo@.service` on disk is the right read.
    """
    directive = _UNIT_DIRECTIVE.search(timer_text)
    candidates = []
    if directive:
        candidates.append(directive.group("unit").replace("%i", ""))
    candidates.append(timer.name[: -len(".timer")] + ".service")
    for name in candidates:
        svc = timer.parent / name
        if svc.is_file():
            try:
                return svc.read_text(), None
            except (OSError, UnicodeDecodeError):
                # Round 2 of panel review: this returned "", which reads as "no
                # prose claims" — the unreadable-is-clean bug the timer read had
                # just been fixed for, still live on the file that carries half
                # of the contradiction contract. UnicodeDecodeError was not
                # caught at all and escaped `scan()` as a traceback, losing every
                # finding already collected from other units.
                return "", svc.name
    return "", None


def scan(root: Path, *, today: date | None = None) -> tuple[list[dict], list[dict]]:
    """Return ``(missing_zone, contradicting)`` findings over ``root``'s timers.

    ``missing`` = a wall-clock schedule with no zone token and no prose claim to
    check it against. ``contradicting`` = prose and schedule that name the same
    clock time in different zones, which is two statements about one instant.
    """
    today = today or date.today()
    missing: list[dict] = []
    contradicting: list[dict] = []

    for path in timer_files(root):
        try:
            text = path.read_text()
        except (OSError, UnicodeDecodeError) as exc:
            # A unit this gate could not read is not a unit it checked. Skipping
            # it turned an IO problem into a clean bill of health; UnicodeDecode
            # wasn't even caught, so the two unreadable cases disagreed.
            contradicting.append(
                {
                    "unit": path.name,
                    "path": str(path),
                    "specs": [f"<unreadable: {type(exc).__name__}>"],
                    "claims": None,
                    "unreadable": True,
                }
            )
            continue

        specs = [m.group("spec") for m in _ONCALENDAR.finditer(text)]
        # NO shape filter. The 2026-09-05 version kept only specs containing a
        # `H:MM`, which excused `daily` (= `*-*-* 00:00:00`, a civil-day
        # boundary), `hourly`, and every `*:0/N` — 17 of the 42 found in #2117.
        # Every OnCalendar names a zone; see the module docstring.

        # `Timezone=` IS NOT A SYSTEMD DIRECTIVE. The 2026-09-05 version let one
        # satisfy the zone requirement for every spec in the file. Verified on
        # gmk, systemd 257:
        #     systemd-analyze verify tzprobe.timer
        #     tzprobe.timer:5: Unknown key 'Timezone' in section [Timer], ignoring.
        # So the key is dropped and the schedule runs HOST-LOCAL — the exact
        # defect this gate exists to catch, admitted through its own side door.
        # No shipped unit uses it (`grep -rn '^\s*Timezone\s*=' deploy/` is
        # empty), so this closes a hole rather than fixing a live unit.
        bogus_tz = _TIMEZONE_DIRECTIVE.search(text)
        # AFTER reading `Timezone=`, not before. A monotonic timer (21 of them
        # use OnUnitActiveSec=/OnBootSec= and correctly have no calendar) has
        # nothing to check — but a bogus `Timezone=` on one is still a bogus
        # directive, and returning early on `not specs` hid it.
        if not specs and bogus_tz is None:
            continue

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
        #
        # The paired .service counts as this unit's prose: three units carried
        # their UTC claim there and nowhere else, invisible to a *.timer glob.
        service_text, unreadable_service = _paired_service_text(path, text)
        prose = "\n".join(
            ln
            for ln in (text + "\n" + service_text).splitlines()
            # A COMMENTED-OUT OnCalendar is dead config, not a claim about when
            # this fires. `#OnCalendar=... UTC` survived the old filter and
            # manufactured a CONTRADICTS finding, which is never baselineable
            # and so could not be waived.
            if not _IS_ONCALENDAR_LINE.match(ln)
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

        if unreadable_service is not None:
            conflicts.append(
                f"<paired service {unreadable_service} is unreadable — this "
                "unit's prose was only half checked>"
            )

        if bogus_tz is not None:
            conflicts.append(
                f"Timezone={bogus_tz.group('tz')}   (NOT a systemd directive — "
                "systemd logs \"Unknown key 'Timezone'\" and ignores it, so the "
                "schedule runs host-local; put the zone on each OnCalendar=)"
            )

        for spec in specs:
            zone = _schedule_zone(spec)
            # EVERY clock time the spec names, not the first one the regex trips
            # over. `Mon..Fri 09:00,15:00 UTC` states two, and comparing only
            # 09:00 let a prose claim about 15:00 pass unchecked.
            # Known limit: a step like `00/2:15:00` means hours 0,2,4… at :15,
            # and this sees only `2:15`. Enumerating a systemd step expression
            # is a parser, not a regex; the spec is recorded here so the next
            # reader knows which specs the contradiction half under-checks.
            spec_times = {(int(m.group("h")), int(m.group("m"))) for m in _SPEC_TIME.finditer(spec)}
            disagreeing = [
                claims[t]
                for t in sorted(spec_times)
                if t in claims and _family(zone or "") != _family(claims[t])
            ]
            claimed = next(iter(disagreeing), None) if zone else None

            if zone is not None and not _zone_is_real(zone):
                conflicts.append(f"{spec}   (zone {zone!r} is not in the tz database)")
                continue

            if zone is None:
                # A bare schedule inherits whatever the host happens to be set
                # to, so it cannot be honouring ANY zone the file names except by
                # luck. The same-instant rule below is too narrow here: the
                # shipped defect wrote "09:30 ET ≈ 14:30 UTC" above a bare
                # `14:30`, where the prose time and the spec time deliberately
                # DIFFER — that is the author converting, and getting it wrong.
                if any_claim is not None:
                    # sorted(), not next(iter(set)) — the reported zone must not
                    # depend on set iteration order for a multi-time spec.
                    first = next(iter(sorted(spec_times)), (-1, -1))
                    claimed_zone = claims.get(first) or any_claim[1]
                    conflicts.append(f"{spec}   (prose says {claimed_zone})")
                else:
                    unzoned.append(spec)
                continue

            # A zoned schedule is only wrong where it disagrees about ONE
            # instant. Comparing every zone the prose mentions would flag
            # "after CME pit close (16:00 CT)" next to an 18:00 America/New_York
            # schedule, which is a fact about the world, not a claim about when
            # this fires — and that noise is how a gate gets bypassed.
            if claimed is not None:
                claimed_zone = claimed
                conflicts.append(f"{spec}   (prose says {claimed})")

        # A hold suppresses the CONTRADICTION and nothing else. As a
        # loop-level `continue` it also skipped the `unzoned` append below,
        # which four panel legs caught in round 2 and a run confirmed: a unit
        # with `Timezone=UTC`, a bare `OnCalendar=daily` and an unexpired
        # TZ-DEFERRED exited 0 with the bare spec never printed and its
        # fingerprint never emitted, so it could not even be ratcheted.
        #
        # I had argued the case was unreachable because `missing` and
        # `contradicting` were mutually exclusive per unit. That was true until
        # this same round added `Timezone=` and bogus-zone conflicts, which
        # arise with no prose claim at all — so a unit can now hold both. The
        # invariant was load-bearing, undocumented in the branch that relied on
        # it, and I broke it two edits later. Missing-zone has its own mechanism
        # (the baseline); a deferral is not a second one.
        hold = deferred_until is not None and deferred_until > today

        if conflicts and not hold:
            entry = {
                "unit": path.name,
                "path": str(path),
                "specs": conflicts,
                "claims": claimed_zone,
            }
            if deferred_until is not None:
                entry["expired_deferral"] = deferral.group("date")  # type: ignore[union-attr]
            contradicting.append(entry)
        # `if`, not the `elif` this replaces, and NOT inside the hold above.
        # A unit really can be both now (see the `hold` comment), so this is
        # load-bearing rather than defensive.
        if unzoned:
            missing.append(
                {
                    "unit": path.name,
                    "path": str(path),
                    "specs": unzoned,
                    # Fingerprint the path RELATIVE to the scanned root. Using
                    # the path as invoked made every recorded entry read as new
                    # when CI spelled `--root` differently from whoever emitted
                    # the baseline (`deploy` vs `./deploy` vs absolute).
                    "fps": {s: fingerprint("missing-zone", _rel(path, root), s) for s in unzoned},
                }
            )

    return missing, contradicting


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default="deploy", help="directory to scan")
    ap.add_argument(
        "--baseline",
        default=str(BASELINE),
        help="recorded missing-zone fingerprints (a ratchet, not an allowlist)",
    )
    ap.add_argument(
        "--emit-baseline",
        action="store_true",
        help="print the baseline for the CURRENT tree and exit 0; never run to "
        "silence a finding you introduced",
    )
    args = ap.parse_args(argv)

    root = Path(args.root)
    if not root.is_dir():
        print(f"BROKEN: {root} is not a directory — nothing scanned", file=sys.stderr)
        return 1

    scanned = timer_files(root)
    if not scanned:
        # A scan that covered nothing is BROKEN, not clean. Without this, a
        # wrong-but-existing --root, a partial checkout, or a walk that stopped
        # descending printed "every OnCalendar names a zone" over zero files.
        print(
            f"BROKEN: no *.timer files under {root} — nothing was checked",
            file=sys.stderr,
        )
        return 1

    missing, contradicting = scan(root)

    if args.emit_baseline:
        print("# OnCalendar= specs that name no timezone.")
        print("# One content fingerprint per line, sorted. A NEW fingerprint")
        print("# fails the gate; a retired one is reported only.")
        print("# Regenerate: python scripts/check_timer_timezones.py --emit-baseline")
        for fp in sorted({fp for e in missing for fp in e["fps"].values()}):
            print(fp)
        return 0

    recorded = load_baseline(Path(args.baseline))
    live = {fp for e in missing for fp in e["fps"].values()}

    # A unit whose own text names a zone its schedule does not is the shipped
    # defect: two statements about one instant, and the one that executes is the
    # one nobody reads. Never baselineable.
    for e in contradicting:
        if e.get("unreadable"):
            print(f"UNREADABLE: {e['unit']}")
        elif "expired_deferral" in e:
            print(f"EXPIRED DEFERRAL: {e['unit']} (TZ-DEFERRED {e['expired_deferral']} has passed)")
        else:
            print(f"CONTRADICTS: {e['unit']}")
        for s in e["specs"]:
            print(f"    {s}" if s.startswith(("Timezone=", "<")) else f"    OnCalendar={s}")

    new_units = 0
    for e in missing:
        fresh = [s for s in e["specs"] if e["fps"][s] not in recorded]
        if not fresh:
            continue
        new_units += 1
        print(f"NO ZONE: {e['unit']}")
        for s in fresh:
            print(f"    OnCalendar={s}      [{e['fps'][s]}]")

    # Retired sites are reported, never fatal — the ratchet bounds growth.
    for fp in sorted(recorded - live):
        print(f"retired (no longer present, drop from the baseline): {fp}")

    total = len(contradicting) + new_units
    if total:
        print(
            f"\n{total} unit(s). Add the zone the unit MEANS, e.g.\n"
            "    OnCalendar=Tue 09:00 America/Chicago      (a market boundary)\n"
            "    OnCalendar=*-*-* 06:30:00 UTC             (a cadence, or a\n"
            "                                               genuine UTC instant)\n"
            "A market/session rule takes the IANA zone, never a UTC approximation:\n"
            "'09:30 ET ≈ 14:30 UTC' is true for part of the year only.\n"
            "A CADENCE (`hourly`, `*:0/15`) takes UTC: a host-local cadence skips\n"
            "the hour DST repeats, and that hour is 60 minutes of no runs.\n"
            "Cannot resolve one yet? Hold it with an EXPIRING waiver, not a comment:\n"
            "    # TZ-DEFERRED(2026-10-15): upstream feed timing unmeasured",
            file=sys.stderr,
        )
        return 2
    # The count comes from the SAME call that drove the walk. When it was an
    # independent rglob, a scan that covered nothing still reported 210 files.
    print(
        f"all {len(scanned)} timer files under {root}: every OnCalendar names a "
        "zone that exists, and none contradicts its own documentation"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
