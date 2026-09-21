#!/usr/bin/env python3
"""Which unit tests must run under a second host timezone.

WHY THIS EXISTS
---------------

ADR-029: a civil day is a function of (instant, calendar), and Python's ``date``
keeps the result and discards the calendar. On this deployment "today" is two
different days in Python and Postgres: ``date.today()`` resolves to
``America/New_York`` and a Postgres day coercion to UTC.

(The two Postgres spellings are named in ``TOKENS`` below rather than here: this
file is under ``check_civil_day_basis.py``'s scan roots, and writing them in
prose registers two new unnamed SQL derivation sites against that gate's
baseline. The gate is right to be literal-minded; the docstring can bend.)

Every time-basis defect fixed in the week of 2026-09-05 — the NFL week, the FOMC
features, the kill-switch day, the Festina decision price — was a disagreement
between two clocks, and CI could not have caught one of them, because CI only
ever ran a single calendar.

WHICH calendar took some finding, and the answer inverted this whole file. The
natural assumption is that CI is UTC, on the grounds that no workflow sets
``TZ``. That is true of a GitHub-hosted runner and FALSE here: these are
self-hosted runners on gmk, gmk is ``America/New_York``, and an unset ``TZ``
inherits it. Verified on the live host — ``timedatectl`` on gmk reports
``Time zone: America/New_York (EDT, -0400)``, and the live process environment
of ALL EIGHT ``gh-runner*`` services (``tr '\0' '\n' < /proc/<MainPID>/environ``)
contains ``LANG`` and no ``TZ``.

``/proc/<pid>/environ`` is the sound citation and the only one used here. An
earlier draft also cited ``systemctl --user show -p Environment <unit>``, which
prints only ``Environment=`` directives declared in the unit file: a ``TZ``
exported into the user manager (``systemctl --user set-environment``) is
inherited by every service and is INVISIBLE to that command. It would have been
the right answer for the wrong reason. (Panel round 3, Kimi.)

So CI, gmk and the operator's Mac are all Eastern, and the calendar nothing runs
is UTC. The ``tz-utc`` job in ci.yml runs this selection under ``TZ=UTC`` so the
*difference* between the two calendars is what gets tested, not just one of
them; the ``test`` shards pin ``TZ=America/New_York`` to declare the clock they
already had. An Eastern-basis day accidentally taken from the ambient clock is
what this buys: without the UTC leg every machine in the project agrees with
that bug.

HOW THE SELECTION IS MADE
-------------------------

Mechanically, by scanning ``tests/unit/**/test_*.py`` for the time-basis
vocabulary in ``TOKENS`` below — never a hand-maintained path list. That is a
deliberate copy of the lesson behind ``check_shard_coverage.py``: this repo's
hand-maintained CI path list silently dropped ~524 tests, and they ran only in
the non-paging nightly. A grep-derived selection picks up a new time-sensitive
test the day it lands, with no list to update and no way to forget.

The tokens are the union of FOUR families, each present for its own reason:

* the ADR-029 vocabulary (``civil_day``, ``Basis.``, ``day_bounds``, ...) — a
  test that names a basis is asserting something about *which* calendar;
* zone conversion (``ZoneInfo``, ``astimezone``, ``tz_localize``/``tz_convert``)
  — a test that converts between zones can be wrong in only one of them;
* the ambient-clock spellings (``date.today``, bare ``datetime.now()``,
  ``utcnow``, ``fromtimestamp`` with no tz, a date-only ``strftime``) — these
  read the HOST zone, so they are literally what a second TZ exercises;
* SQL day coercion, which resolves in the session timezone that nothing pins.
  Matched case-insensitively, because SQL keywords are.

ANTI-THEATRE
------------

A leg that runs nothing time-sensitive is theatre, and the cheapest way to get
there is for the selection to quietly shrink to nothing — a rename, a token that
stops matching, a moved directory. ``--check`` therefore fails when the
selection drops below ``FLOOR`` files or when any path in ``ANCHORS`` stops being
selected. Both are predicates, not prose: they say what must still be true, and
they fail when it stops being true.

Run::

    python scripts/select_tz_sensitive_tests.py           # print the selection
    python scripts/select_tz_sensitive_tests.py --check   # exit 1 below FLOOR
                                                          # or on a lost anchor
    python scripts/select_tz_sensitive_tests.py --floor   # print FLOOR

Wired into ci.yml's ``tz-utc`` job (prints the selection, which the job feeds to
pytest, and ``--floor``, which that job asserts against before running anything)
and its ``workflow-lint`` job (``--check``).
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TEST_ROOT = REPO / "tests" / "unit"

#: Time-basis vocabulary. Regexes, matched against the file text. Each entry is
#: a shape whose correctness can depend on which calendar the process is on.
TOKENS: tuple[tuple[str, str], ...] = (
    # --- ADR-029 vocabulary: the test names a calendar, so it asserts one. ---
    (r"\bcivil_day\b", "names a civil day's basis"),
    (r"\bBasis\.", "names a Basis member"),
    (r"\bday_bounds\b", "widens a day into UTC instants"),
    (r"\bday_has_closed\b", "asks whether a civil day finished"),
    (r"\bbusiness_days_between\b", "counts business days"),
    (r"\bminus_business_days\b", "walks back business days"),
    (r"\bDayCount\.", "names a business-day calendar"),
    # --- Zone conversion: can be right in one zone and wrong in another. ---
    (r"\bZoneInfo\b", "constructs a zone"),
    (r"\.astimezone\b", "converts between zones (no-arg form uses the HOST zone)"),
    (r"\.tz_localize\b", "attaches/strips a pandas zone"),
    (r"\.tz_convert\b", "converts a pandas zone"),
    # --- Ambient-clock spellings: these read the HOST zone directly. ---
    # NOTE the deliberate absence of a leading \b on `date\.today\(`. `_` is a
    # word character, so `\bdate\.today\(` does NOT match `_date.today()` — and
    # `_date` is exactly the alias `sibyl/risk/kill_switch.py` imports
    # (`from datetime import date as _date`). A word boundary there would have
    # excused the single most likely spelling of this defect in this repo.
    #
    # The `\b` on `\bnow\(` below is fine and is deliberately kept: an aliased
    # call is spelled `x.now()`, and `.` is a NON-word character, so the
    # boundary is satisfied there. It only excludes `foonow()`, which is what
    # it is for. Pinned by test_select_tz_sensitive_tests.py.
    (r"date\.today\(", "host-zone civil day (incl. the _date/dt aliases)"),
    (r"\.today\(\s*\)", "ambient today() through any alias"),
    (r"(?:datetime|dt)\.now\(\s*\)", "bare now() — naive, host zone"),
    (r"\bnow\(\s*\)", "ambient now() through any alias"),
    (r"\butcnow\b", "naive UTC"),
    (r"\bfromtimestamp\(", "host zone unless tz= is passed"),
    (r"\bmktime\b|\blocaltime\b", "time module, host zone"),
    (r"%Y-%m-%d", "date-only format — a civil day with no .date() call"),
    # --- SQL day coercion: resolves in the session timezone, which nothing pins.
    # The inline `(?i)` is deliberate and the rest of this tuple deliberately
    # lacks it. SQL keywords are case-INSENSITIVE, so `select current_date` and
    # `DATE_TRUNC('day', …)` are the same query as the upper/lower spellings
    # written here — a case-sensitive pattern would simply not see them, which
    # is a hole, not a filter. Measured 2026-09-12: adding `(?i)` pulls in ZERO
    # extra files today, so it costs nothing now and closes the drift later.
    # It can over-select in future (a Python local named `current_date` matches)
    # — that is the intended direction. This list is a SUPERSET by design: a
    # file that did not need the second clock costs a few seconds, a file that
    # needed it and was missed is the theatre this whole leg exists to avoid.
    #
    # `::date` carries it too, for the same reason and on the same measurement
    # (5 files either way): `x::DATE` is valid Postgres and the round-4 reviewer
    # who spotted it was right that leaving this one token case-sensitive would
    # be the identical hole, one line over. (Panel round 4, GLM.)
    (r"(?i)::date\b", "SQL day coercion in the session zone"),
    (r"(?i)\bCURRENT_DATE\b", "SQL session-zone today"),
    (r"(?i)date_trunc\(\s*['\"]day['\"]", "civil_day() written in SQL"),
)

_COMPILED = tuple((re.compile(pat), why) for pat, why in TOKENS)

#: Files that must always be in the selection. These are the tests written for
#: the four time-basis defects fixed in the week of 2026-09-05 plus the ADR-029
#: contract itself; if one stops being selected the selection has a hole exactly
#: where this repo has already been burned.
ANCHORS: tuple[str, ...] = (
    # The ADR-029 contract itself.
    "tests/unit/test_civil.py",
    "tests/unit/risk/test_civil_vectors.py",
    # The FOUR defects of the week of 2026-09-05, one file each. Four, not
    # five: the fifth of the programme is MLB, which landed a week later and is
    # anchored separately just below. This line read "FIVE" with four files
    # under it — the same miscount ci.yml carried, corrected there in round 4
    # and missed here.
    "tests/unit/risk/test_daily_loss_day_boundary.py",  # kill-switch day
    "tests/unit/domains/shared/test_fomc_train_serve_parity.py",  # FOMC features
    "tests/unit/domains/nfl/test_season_week_resolution.py",  # NFL week
    "tests/unit/cli/test_festina_cli.py",  # Festina decision price
    # MLB game_date, landed on main in 233af9fd9 WHILE this branch was open.
    # The grep picked it up with no edit here — which is the design working, and
    # exactly why it now needs an anchor: the PR narrative leans on this file
    # joining automatically, and an automatic arrival can leave just as quietly.
    # Without this line a rename in an MLB cleanup drops the newest time-basis
    # regression test out of the leg and nothing notices. (Panel round 3: Grok
    # and GLM both found the anchor set one defect behind the story.)
    "tests/unit/domains/mlb/test_game_date_is_the_local_day.py",
    # Day-boundary surfaces that predate ADR-029.
    "tests/unit/trading/sleeves/test_market_session_date.py",
    "tests/unit/monitoring/opportunities/test_et_today.py",
    # The only file whose inputs deliberately run through the host zone. If this
    # one stops being selected the leg is defending nothing at all.
    "tests/unit/test_host_clock_basis.py",
)

#: Re-measured 2026-09-16 after merging main at dfc3aefc1: the token scan
#: selects 82 files, which collect 3058 tests (0 of them serial-marked).
#:
#: The count MOVED on its own — 77 -> 79 -> 82 across two merges of main, with
#: no edit to this file either time. That is the point of grepping rather than
#: listing. 233af9fd9 brought in:
#:
#:   tests/unit/domains/mlb/test_game_date_is_the_local_day.py
#:       the MLB game_date fix — a fifth time-basis defect of the same ADR-029
#:       programme, fixed 2026-09-12 rather than during the 2026-09-05 week.
#:       Now also an ANCHOR, above.
#:   tests/unit/scripts/test_runner_disk_check_shell.py
#:       matched on the date-only ``%Y-%m-%d`` token. A disk-check test is not
#:       time-basis work; it is the superset doing what a superset does, and it
#:       costs a second. Named here so the arithmetic closes for a reader
#:       instead of looking like an off-by-one. (Panel round 4, Kimi.)
#:
#: and dfc3aefc1 brought in three more, two of them squarely ADR-029 work that
#: nobody told this file about:
#:
#:   tests/unit/domains/weather/test_local_day_closed.py     (#2134, station-local day)
#:   tests/unit/domains/equities/test_labeling_basis.py      (#2201, FF5 two-clock join)
#:   tests/unit/cli/test_copy_cli_risk_pipeline.py           (#2186, superset again)
#:
#: A hand list would have needed five edits and would have got none of them.
#:
#: The number a CI run prints can legitimately EXCEED the number measured on
#: the branch: a `pull_request` run checks out `refs/pull/N/merge`, so it sees
#: main's tip rather than the branch's merge base. Run 34696826667 printed
#: "selected 80 files" at a head whose own tree selects 79. Not drift — just a
#: different tree. Do not reconcile the two by editing this comment.
#:
#: The floor sits below that so ordinary churn — a test file merged into
#: another, one token dropped from one file — does not red the gate, while a
#: collapse, the shape that turns this leg into theatre, does. It is deliberately
#: NOT a ratchet to the current count: that would red on every legitimate test
#: deletion and would be edited away within a month. The targeted-hole case (the
#: count stays healthy but the ONE file that discriminates stops being selected)
#: is not the floor's job and is covered by ANCHORS above.
#:
#: RAISED 45 -> 65 on 2026-09-12. 45 was set against a 77-file selection and
#: meant 42% of the leg could evaporate silently; four panel legs independently
#: called that a tripwire set too low to trip. 65 leaves 17 files of headroom
#: against today's 82 — so a genuine deletion does not page, while a collapse to
#: half the suite does. Read it as a TRIPWIRE, never as "healthy": the number
#: that says the leg is doing its job is ANCHORS, not this. Left at 65 rather
#: than re-raised with the count: chasing the selection upward is how a
#: tripwire quietly becomes a ratchet, and this one is explicitly not one.
FLOOR = 65


def selected(root: Path | None = None) -> list[Path]:
    """Unit-test files whose text contains any time-basis token, sorted.

    ``root`` defaults to :data:`TEST_ROOT` — resolved HERE rather than as a
    parameter default, because a default is bound once at def time and would
    make the module global unpatchable, so this gate's own null test could not
    point it at a fixture tree.
    """
    root = root if root is not None else TEST_ROOT
    hits: list[Path] = []
    for path in sorted(root.rglob("test_*.py")):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:  # pragma: no cover - unreadable file is not a selection
            continue
        if any(rx.search(text) for rx, _ in _COMPILED):
            hits.append(path)
    return hits


def _rel(path: Path) -> str:
    """Repo-relative path, or the path itself when it is outside the repo.

    The fallback exists for this gate's own tests, which point ``TEST_ROOT`` at
    a tmp tree; without it ``--check`` would die of ``ValueError`` instead of
    reporting the shrink it was asked about.
    """
    try:
        return str(path.relative_to(REPO))
    except ValueError:
        return str(path)


def reasons(path: Path) -> list[str]:
    """Why ``path`` was selected — every token family it matched."""
    text = path.read_text(encoding="utf-8", errors="replace")
    return [why for rx, why in _COMPILED if rx.search(text)]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--check",
        action="store_true",
        help="exit 1 if the selection is below FLOOR or has lost an anchor",
    )
    ap.add_argument("--explain", action="store_true", help="print why each file matched")
    ap.add_argument(
        "--floor",
        action="store_true",
        help="print FLOOR and exit — so ci.yml asserts against this number "
        "instead of keeping a second copy of it that can drift",
    )
    args = ap.parse_args(argv)

    if args.floor:
        print(FLOOR)
        return 0

    hits = selected()
    rel = [_rel(p) for p in hits]

    if args.check:
        problems: list[str] = []
        if len(rel) < FLOOR:
            problems.append(
                f"selection collapsed to {len(rel)} files, floor is {FLOOR}. A TZ leg "
                "that runs nothing time-sensitive is theatre — find out what stopped "
                "matching before lowering this."
            )
        missing = [a for a in ANCHORS if a not in rel]
        if missing:
            problems.append(
                "anchor files no longer selected (renamed, deleted, or the token they "
                f"matched was removed): {', '.join(missing)}"
            )
        if problems:
            for problem in problems:
                print(f"select_tz_sensitive_tests: {problem}", file=sys.stderr)
            return 1
        print(f"select_tz_sensitive_tests: OK — {len(rel)} files, {len(ANCHORS)} anchors present")
        return 0

    if args.explain:
        for p in hits:
            print(f"{_rel(p)}\n    {'; '.join(reasons(p))}")
        return 0

    print("\n".join(rel))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
