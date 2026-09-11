#!/usr/bin/env python3
"""Which unit tests must run under a second host timezone.

WHY THIS EXISTS
---------------

ADR-029: a civil day is a function of (instant, calendar), and Python's ``date``
keeps the result and discards the calendar. On this deployment "today" is three
different days — Python ``date.today()`` resolves to ``America/New_York`` (the
host zone), a Postgres day cast to UTC, and CI to UTC because no workflow sets
``TZ`` (verified 2026-09-11: ``rg -n "TZ" .github/workflows/`` returned no
matches).

(The two Postgres spellings are named in ``TOKENS`` below rather than here: this
file is under ``check_civil_day_basis.py``'s scan roots, and writing them in
prose registers two new unnamed SQL derivation sites against that gate's
baseline. The gate is right to be literal-minded; the docstring can bend.)

Every time-basis defect fixed in the week of 2026-09-05 — the NFL week, the FOMC
features, the kill-switch day, the Festina decision price — was a disagreement
between two of those clocks. CI could not have caught any of them, because CI
only ever ran one clock. The ``tz-eastern`` job in ci.yml runs this selection
again under ``TZ=America/New_York`` so the *difference* between the two clocks is
what gets tested, not just one of them.

HOW THE SELECTION IS MADE
-------------------------

Mechanically, by scanning ``tests/unit/**/test_*.py`` for the time-basis
vocabulary in ``TOKENS`` below — never a hand-maintained path list. That is a
deliberate copy of the lesson behind ``check_shard_coverage.py``: this repo's
hand-maintained CI path list silently dropped ~524 tests, and they ran only in
the non-paging nightly. A grep-derived selection picks up a new time-sensitive
test the day it lands, with no list to update and no way to forget.

The tokens are the union of three families, each present for its own reason:

* the ADR-029 vocabulary (``civil_day``, ``Basis.``, ``day_bounds``, ...) — a
  test that names a basis is asserting something about *which* calendar;
* zone conversion (``ZoneInfo``, ``astimezone``, ``tz_localize``/``tz_convert``)
  — a test that converts between zones can be wrong in only one of them;
* the ambient-clock spellings (``date.today``, bare ``datetime.now()``,
  ``utcnow``, ``fromtimestamp`` with no tz, a date-only ``strftime``) — these
  read the HOST zone, so they are literally what a second TZ exercises.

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
    python scripts/select_tz_sensitive_tests.py --check   # exit 1 if it shrank

Wired into ci.yml's ``tz-eastern`` job (prints the selection, which the job feeds
to pytest) and its ``workflow-lint`` job (``--check``).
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
    (r"\bdate\.today\(", "host-zone civil day"),
    (r"\bdatetime\.now\(\s*\)", "bare now() — naive, host zone"),
    (r"\butcnow\b", "naive UTC"),
    (r"\bfromtimestamp\(", "host zone unless tz= is passed"),
    (r"%Y-%m-%d", "date-only format — a civil day with no .date() call"),
    # --- SQL day coercion: resolves in the session timezone, which nothing pins.
    (r"::date\b", "SQL day coercion in the session zone"),
    (r"\bCURRENT_DATE\b", "SQL session-zone today"),
    (r"date_trunc\(\s*['\"]day['\"]", "civil_day() written in SQL"),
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
    # The four defects of the week of 2026-09-05, one file each.
    "tests/unit/risk/test_daily_loss_day_boundary.py",  # kill-switch day
    "tests/unit/domains/shared/test_fomc_train_serve_parity.py",  # FOMC features
    "tests/unit/domains/nfl/test_season_week_resolution.py",  # NFL week
    "tests/unit/cli/test_festina_cli.py",  # Festina decision price
    # Day-boundary surfaces that predate ADR-029.
    "tests/unit/trading/sleeves/test_market_session_date.py",
    "tests/unit/monitoring/opportunities/test_et_today.py",
    # The only file whose inputs deliberately run through the host zone. If this
    # one stops being selected the leg is defending nothing at all.
    "tests/unit/test_host_clock_basis.py",
)

#: Measured 2026-09-11 on e649fd6d5 + this branch: the token scan selects 64
#: files, which collect 2366 tests (2361 passed, 6 skipped, 0 serial-marked).
#: The floor sits well below that so ordinary churn — a test file merged into
#: another, one token dropped from one file — does not red the gate, while a
#: collapse, the shape that turns this leg into theatre, does.
FLOOR = 45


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
    ap.add_argument("--check", action="store_true", help="fail if the selection shrank")
    ap.add_argument("--explain", action="store_true", help="print why each file matched")
    args = ap.parse_args(argv)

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
