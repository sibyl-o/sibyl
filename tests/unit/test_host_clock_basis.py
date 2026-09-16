"""A civil day must come from its named calendar, never from the host's zone.

WHAT THIS FILE IS FOR
---------------------

ADR-029 fixed four time-basis defects in the week of 2026-09-05 — the NFL week,
the FOMC features, the kill-switch day, the Festina decision price. Every one was
a disagreement between two clocks, and CI could not have caught one of them,
because CI only ever ran a single calendar.

WHICH calendar is the part that is easy to get backwards, and getting it
backwards makes the whole exercise theatre. No workflow set ``TZ``, which on a
GitHub-hosted runner would mean UTC. These runners are **self-hosted on gmk**,
and gmk is ``America/New_York``, so an unset ``TZ`` inherits Eastern.

An unset ``TZ`` proves only that ``TZ`` is unset; it says nothing about what
unset RESOLVES to, and only a reading taken INSIDE a job settles that.
Re-verified 2026-09-16, from process environments rather than unit files
(``systemctl --user show -p Environment`` prints only DECLARED directives and
cannot see a ``set-environment`` export, so it is not the citation):
``timedatectl`` on gmk reports ``America/New_York (EDT, -0400)``; all eight
user-scope ``gh-runner*`` listeners have no ``TZ`` in
``/proc/<MainPID>/environ`` (``--user`` is load-bearing — units with the same
names exist in system scope and are all ``inactive (dead)``); neither the user
nor the system manager environment carries one; and the environment of a
RUNNING job step — the ``bash -e`` process under ``Runner.Worker``, with
``GITHUB_JOB=test`` and ``GITHUB_WORKFLOW=CI`` — has no ``TZ`` either, where
``date +%Z`` is ``EDT``, ``datetime.now().astimezone().tzname()`` is ``EDT``
and ``time.tzname`` is ``('EST', 'EDT')``. There is no ``container:`` or
``services:`` block in ci.yml to change that between the host and the step. CI,
production and the operator's laptop are therefore all on the SAME calendar,
and the one nothing runs is UTC.

The week's fixes removed host-clock dependence by threading explicit instants
through the code. That worked, and it was measured rather than assumed: on
2026-09-16 the time-basis selection (82 files) was run under ``TZ=UTC`` and
under ``TZ=America/New_York``; both reported *3052 passed, 6 skipped*, and a
testcase-by-testcase comparison of the two JUnit reports found **0 differing
outcomes across 3058 testcases**. Repeated under two zones a full 26 hours
apart, which really were on different civil days at the time of the run
(``Pacific/Kiritimati`` 2026-09-17 vs ``Etc/GMT+12`` 2026-09-16), so that the
result is not an artefact of running in the twenty hours a day when UTC and
Eastern agree: *3051 passed, 7 skipped* both ways. So a second-calendar CI leg
containing only the PRE-EXISTING tests would be defending nothing whatsoever.

This file is what it defends. It is deliberately the one place in the suite whose
*inputs* run through the host zone, so that any regression of a day derivation
back to the ambient clock becomes a red test in exactly one of the two legs —
and, crucially, in a DIFFERENT one depending on which calendar the derivation was
supposed to use:

=================================  ===================  ==================
derivation regressed to the        under ``TZ=ET``      under ``TZ=UTC``
host clock, with basis ...         (`test` shards)      (the new `tz-utc`)
=================================  ===================  ==================
``KALSHI_ET`` / ``NYSE_SESSION``   GREEN — invisible    RED
``INTERNAL_UTC`` / ``VENUE_UTC``   RED                  GREEN — invisible
=================================  ===================  ==================

The top row is why the new leg exists. Every machine in this project — CI, gmk,
the operator's Mac — is Eastern, so an Eastern-basis day quietly taken from the
ambient clock agrees with all of them. The bottom row is why the leg is an
ADDITION and not a replacement: neither calendar alone sees both rows.
(Two-sided, always.)

"Invisible" is doing precise work in that table and is easy to overstate, so:
it means a derivation that KEEPS the instant and resolves it through the
ambient zone. A derivation that also discards the instant — the plain
``day = _date.today()`` — is caught by the Eastern shards anyway, because the
tests that pin instants explicitly stop agreeing with it (twelve of them do).
Measured 2026-09-16 on the narrower, genuinely invisible shape, ``_day_key``
resolving only the ``KALSHI_ET`` branch as ``(now or datetime.now(UTC))
.astimezone().date()``: ``test (domains)`` 9797 passed / 0 failed and
``test (non-domains)`` 24638 passed / 0 failed under ``TZ=America/New_York``,
while this selection under ``TZ=UTC`` reds 7. Both required shards green, this
leg red — which is the only form of evidence that establishes the leg adds
coverage rather than repeating it.

WHY THE CLOCK IS FROZEN
-----------------------

UTC and Eastern only disagree between 20:00 and 24:00 Eastern (19:00 in EST). A
test that read the real wall clock would therefore assert something different
depending on the hour it ran, and would be green for twenty hours a day no matter
how broken the code was. ``_HostClock`` below pins the instant so the
disagreement is always present, and ``TestTheFakeIsFaithful`` pins the fake
against the stdlib so the suite is not merely testing its own fixture.

There is no ``freezegun``/``time_machine`` in this tree and this file does not add
one: a new runtime dependency would have to clear the lock gate, both pip-audit
steps and the prod extra, which is a large bill for a nine-line class.
"""

from __future__ import annotations

import datetime as dt
import os
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from sibyl.civil import Basis, civil_day
from sibyl.risk.kill_switch import KillSwitch

CI_YML = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"

ET = ZoneInfo("America/New_York")
UTC = dt.UTC

#: 22:30 Eastern on 2026-09-10, which is 02:30 UTC on 2026-09-11. Inside the
#: window where the two calendars name different days, and on EDT rather than a
#: DST seam, so the offset is a plain -4 and the arithmetic is checkable by eye.
DISAGREEMENT = dt.datetime(2026, 9, 11, 2, 30, tzinfo=UTC)

#: The two answers that instant has. Which one is right is a property of the
#: DECISION, never of the machine the process happens to run on.
UTC_DAY = dt.date(2026, 9, 11)
ET_DAY = dt.date(2026, 9, 10)

#: The same seam in WINTER. 23:30 EST on 2027-01-14 is 04:30 UTC on 2027-01-15,
#: and Eastern is -5 here rather than -4.
#:
#: Present because every other instant in this file is in September, so a
#: derivation that hard-coded a fixed -4 offset instead of resolving the zone —
#: the obvious "simplification" of a ZoneInfo lookup, and a real defect class
#: this repo has already hit (`_NY_MIDNIGHT_UTC_HOUR = 4`, retired by ADR-029's
#: day_bounds) — is wrong here and correct at every other assertion in the file.
#:
#: THE HOUR IS LOAD-BEARING, and an earlier draft got it wrong. This constant was
#: 02:30 UTC until 2026-09-12, and at 02:30 the fixed-offset defect is INVISIBLE:
#:
#:     02:30Z - 5h (true EST)  = 21:30 Jan 14  -> 2027-01-14
#:     02:30Z - 4h (the defect)= 22:30 Jan 14  -> 2027-01-14   SAME DAY
#:
#: A fixed -4 derivation only names a different civil day than true EST when the
#: instant falls in the [04:00, 05:00) UTC window, so the winter row asserted
#: nothing about the defect it was written for and the docstring saying it "fails
#: this one" was false. Measured, not reasoned: with `civil_day`'s New_York zone
#: replaced by a fixed -4, this whole file was fully green under BOTH calendars
#: at 02:30 and reds exactly TWO tests under both at 04:30 —
#: `test_the_seam_holds_in_EST_too` and the production-surface
#: `test_a_kill_switch_book_rolls_on_the_winter_day`. Panel round 3 (OpenAI, GLM,
#: Kimi independently, each showing the arithmetic). Re-run on the merged head
#: 2026-09-16: `2 failed, 12 passed` under TZ=UTC and under TZ=America/New_York
#: alike — the defect is invisible to the CHOICE of clock and visible only to
#: this instant, which is why it needs its own row rather than a second leg.
#: (The pass count moves whenever a test is added to this file; the two NAMED
#: failures are the claim, not the total.)
#:
#:     04:30Z - 5h (true EST)  = 23:30 Jan 14  -> 2027-01-14   <- expected
#:     04:30Z - 4h (the defect)= 00:30 Jan 15  -> 2027-01-15   <- red
#:
#: WINTER_ET_DAY and WINTER_UTC_DAY are unchanged by the move; only the hour is.
WINTER_DISAGREEMENT = dt.datetime(2027, 1, 15, 4, 30, tzinfo=UTC)
WINTER_UTC_DAY = dt.date(2027, 1, 15)
WINTER_ET_DAY = dt.date(2027, 1, 14)


class _HostClock:
    """A ``datetime`` stand-in frozen at ``instant``, faithful about zones.

    Faithful is the load-bearing word. The no-argument spellings — ``now()``,
    ``today()`` — are exactly the ones that read the HOST zone in CPython, and
    they are the whole defect class. A fake that quietly returned UTC for them
    would collapse this file's entire model of the defect.

    It would not, however, go unnoticed, and an earlier version of this line
    claimed it would ("...would make this file green under every ``TZ`` and
    prove nothing"). Measured 2026-09-16 with ``now()`` returning naive UTC:
    ``14 passed`` under ``TZ=UTC`` and ``1 failed`` under
    ``TZ=America/New_York`` — :class:`TestTheFakeIsFaithful` catches it, on the
    Eastern shards, which is precisely what that class is for. Saying otherwise
    understated the suite in the course of praising it.
    """

    def __init__(self, instant: dt.datetime) -> None:
        self._instant = instant

    # `datetime.now(tz)` — aware in `tz`; `datetime.now()` — NAIVE, host zone.
    def now(self, tz: dt.tzinfo | None = None) -> dt.datetime:
        if tz is None:
            return self._instant.astimezone().replace(tzinfo=None)
        return self._instant.astimezone(tz)

    # `datetime.today()` — naive, host zone. Same as `now()` with no argument.
    def today(self) -> dt.datetime:
        return self.now()

    # `datetime.utcnow()` — naive UTC. Deprecated, still in this tree.
    def utcnow(self) -> dt.datetime:
        return self._instant.astimezone(UTC).replace(tzinfo=None)

    def __getattr__(self, name: str):  # pragma: no cover - passthrough
        return getattr(dt.datetime, name)


class _HostDate:
    """A ``date`` stand-in whose ``today()`` is the frozen instant's HOST day."""

    def __init__(self, instant: dt.datetime) -> None:
        self._instant = instant

    def today(self) -> dt.date:
        return self._instant.astimezone().date()

    def __getattr__(self, name: str):  # pragma: no cover - passthrough
        return getattr(dt.date, name)


def _host_day_of(instant: dt.datetime) -> dt.date:
    """The civil day ``instant`` falls on in whatever zone this process is in."""
    return instant.astimezone().date()


#: The two calendars CI actually runs, keyed by their UTC offset at
#: :data:`DISAGREEMENT`: the ``test`` shards (Eastern, hence EDT at a September
#: instant) and the new ``tz-utc`` leg. Keyed at the FROZEN instant, not "now",
#: so the mapping does not move at the DST seam the way a current-offset lookup
#: would — a January run of this file still sees -4 here.
_CI_LEGS: dict[dt.timedelta, dt.date] = {
    dt.timedelta(0): UTC_DAY,
    dt.timedelta(hours=-4): ET_DAY,
}


# ----------------------------------------------------------------------------
# The fixture must model the source, or it cannot catch a convention bug.
# ----------------------------------------------------------------------------


class TestTheFakeIsFaithful:
    """``_HostClock``/``_HostDate`` must match the stdlib spelling for spelling.

    Without this, every assertion below is an assertion about the fake.
    """

    def test_now_with_a_zone_is_the_instant(self):
        clock = _HostClock(DISAGREEMENT)
        assert clock.now(UTC) == DISAGREEMENT
        assert clock.now(ET) == DISAGREEMENT.astimezone(ET)

    def test_bare_now_is_naive_and_host_local(self):
        clock = _HostClock(DISAGREEMENT)
        got = clock.now()
        assert got.tzinfo is None, "datetime.now() is naive; a fake that returns aware lies"
        # The stdlib spelling of the same thing, computed independently.
        assert got == dt.datetime.fromtimestamp(DISAGREEMENT.timestamp())

    def test_date_today_is_the_host_day(self):
        assert _HostDate(DISAGREEMENT).today() == dt.date.fromtimestamp(DISAGREEMENT.timestamp())

    def test_utcnow_is_naive_utc(self):
        got = _HostClock(DISAGREEMENT).utcnow()
        assert got.tzinfo is None
        assert got == DISAGREEMENT.replace(tzinfo=None)


# ----------------------------------------------------------------------------
# The disagreement this leg exists to exercise.
# ----------------------------------------------------------------------------


class TestTheTwoCalendarsDisagree:
    def test_one_instant_two_days(self):
        """Not a quirk of a chosen hour: the same instant IS two civil days."""
        assert civil_day(DISAGREEMENT, Basis.INTERNAL_UTC) == UTC_DAY
        assert civil_day(DISAGREEMENT, Basis.KALSHI_ET) == ET_DAY
        assert UTC_DAY != ET_DAY

    def test_the_winter_probe_sits_where_a_fixed_offset_is_visible(self):
        """The constant's comment, made executable.

        Everything the winter row is worth depends on one number: the HOUR.
        Before this test existed, moving ``WINTER_DISAGREEMENT`` to 01:30Z or
        03:30Z left every other test in this file green in both legs —
        ``WINTER_UTC_DAY`` is still Jan 15, ``WINTER_ET_DAY`` is still Jan 14,
        and the ``utcoffset() == -5`` assertion passes at any January hour —
        while the row silently stopped discriminating a fixed -4. That is
        exactly how the defect got in the first time, and a comment cannot fail.

        Measured both ways on 2026-09-16: with the hour moved to 03:30Z, and
        again to 01:30Z, this test is the ONLY one that reds (`1 failed, 13
        passed` each time). Restored, the file is green.

        So assert the property directly: at this instant a -4 shift and a -5
        shift must land on DIFFERENT civil days. That is true precisely on
        [04:00, 05:00) UTC, the window the constant's comment claims.
        (Panel round 4: Grok, GLM and Kimi each proposed this line independently,
        after naming probe drift as the mutation the fold would still miss.)
        """
        four = (WINTER_DISAGREEMENT - dt.timedelta(hours=4)).date()
        five = (WINTER_DISAGREEMENT - dt.timedelta(hours=5)).date()
        assert four != five, (
            f"WINTER_DISAGREEMENT ({WINTER_DISAGREEMENT.isoformat()}) has drifted out "
            f"of the [04:00, 05:00) UTC window: a fixed -4 and a true EST -5 both name "
            f"{five}, so the winter row no longer discriminates the defect it exists for"
        )
        # ...and the REAL zone must agree with the -5 shift rather than the -4
        # one. That is what makes a fixed-offset derivation wrong here, not
        # merely different.
        assert WINTER_DISAGREEMENT.astimezone(ET).date() == five

    def test_the_seam_holds_in_EST_too(self):
        """The winter mirror: -5, not -4, and still two different days.

        A fixed -4 derivation passes every September assertion in this file and
        fails the KALSHI_ET line below. Zone resolution is not an optimisation to
        be inlined.

        That only works because ``WINTER_DISAGREEMENT`` sits in the [04:00,
        05:00) UTC window — the ONLY window in winter where a fixed -4 and a
        true -5 name different civil days. Moving the hour outside it (an
        earlier draft used 02:30) silently turns this test back into prose: it
        stays green under the defect. See the constant's comment for the
        measured before/after.
        """
        assert civil_day(WINTER_DISAGREEMENT, Basis.INTERNAL_UTC) == WINTER_UTC_DAY
        assert civil_day(WINTER_DISAGREEMENT, Basis.KALSHI_ET) == WINTER_ET_DAY
        assert WINTER_DISAGREEMENT.astimezone(ET).utcoffset() == dt.timedelta(hours=-5), (
            "January must be EST; if this reads -4 the zone is not being resolved"
        )

    def test_a_kill_switch_book_rolls_on_the_winter_day(self, monkeypatch):
        """...and the same through the production surface, not just civil_day."""
        import sibyl.risk.kill_switch as ks_mod

        monkeypatch.setattr(ks_mod, "datetime", _HostClock(WINTER_DISAGREEMENT))
        monkeypatch.setattr(ks_mod, "_date", _HostDate(WINTER_DISAGREEMENT))
        ks = KillSwitch(1_000_000, basis=Basis.KALSHI_ET)
        assert ks.snapshot_state()["current_day"] == f"{WINTER_ET_DAY.isoformat()}@KALSHI_ET"

    def test_named_bases_ignore_the_host_zone(self):
        """The assertion above holds in every zone — that is the ADR-029 contract.

        This is the half of the file that must be green in both legs. If it ever
        reds in one of them, ``civil_day`` has grown an ambient dependency.
        """
        for basis, expected in ((Basis.INTERNAL_UTC, UTC_DAY), (Basis.KALSHI_ET, ET_DAY)):
            assert civil_day(DISAGREEMENT, basis) == expected

    def test_the_host_spelling_does_not(self):
        """...and the ambient spelling is a different day in the two legs.

        This is the only assertion in the suite whose *value* is decided by
        ``TZ``. It is keyed off the host's OFFSET rather than written as a
        literal date, so it is correct in both legs and in neither's favour.

        Scoped to the two CI zones, and skipped outside them, because the host
        day is NOT a function of "is this UTC". Every zone from UTC-2:30 through
        UTC+14 that merely shares UTC's calendar date at this instant — Berlin,
        Kiritimati — sits on ``UTC_DAY`` without being UTC, so a "host day ==
        UTC day iff the host IS UTC" biconditional reds on a developer laptop in
        most of the world while nothing at all is wrong with the code. That is
        the shape that gets a leg disabled in a week, so it is not written here.

        UTC-2:30 is the real boundary and an earlier draft wrote UTC-4, which is
        wrong in an instructive way: at this probe UTC-4 is on ``ET_DAY``, not
        ``UTC_DAY`` — that is precisely why the Eastern leg maps to ``ET_DAY``
        below. Computed, not estimated: 02:30Z minus 2h30 lands at 00:00 on the
        11th, so offsets at or above -2:30 share UTC's date and everything below
        shares Eastern's. (Panel round 3, Grok.)
        """
        offset = DISAGREEMENT.astimezone().utcoffset()
        if offset not in _CI_LEGS:
            pytest.skip(f"host offset {offset} is neither CI leg (UTC or EDT)")
        assert _host_day_of(DISAGREEMENT) == _CI_LEGS[offset]

    def test_this_job_runs_on_the_clock_its_workflow_declared(self):
        """The declaration and the observation, checked against each other.

        Every other guard on this job's clock reads TEXT — the job's ``env:``
        block, or the characters of a step's ``run:`` body. Text is the wrong
        instrument, and five different one-line edits were demonstrated that
        put pytest back on Eastern while every one of those checks stayed
        green (each verified by running it, 2026-09-16):

            env SIBYL_TEST_MODE=1 TZ=America/New_York uv run pytest …
            declare -x TZ=America/New_York
            uv run env TZ=America/New_York pytest …
            echo TZ=America/New_York >> "$GITHUB_ENV"        (an EARLIER step)
            os.environ.pop("TZ"); time.tzset()               (in a conftest)

        The first four slip past a regex that has to guess at shell grammar;
        widening it just moves the hole (``timeout``, ``IFS=``, ``nice``, …).
        The fifth is not shell at all and no regex could ever see it. Four more
        were named in the next round and behave the same way — ``env -u
        GITHUB_JOB TZ=…``, ``GITHUB_JOB=test TZ=… uv run pytest``, a conftest
        that pops ``GITHUB_JOB``, and a worker-selective ``tzset()``.

        So stop parsing and MEASURE. This assertion runs in the pytest process
        and compares the clock that process is actually on against the one
        ``ci.yml`` says this job runs. All five edits above red it, because all
        five change the thing it looks at rather than the thing the others read.

        WHAT IT DOES NOT DO, because an earlier draft of this docstring said
        "and, under xdist, in each worker" and that is simply false — this is
        one test item and it executes in ONE worker. A conftest that rezoned
        only ``gw1`` would be caught only if this item landed there. (The
        conftest evasion above IS caught, but because conftest import precedes
        every test in every worker, which is a property of that mutation and
        not of this assertion.) Nor is it fail-closed against a step that also
        rewrites ``GITHUB_JOB``: nothing a step can set can authenticate a step.
        What this buys is that the cheap, plausible, one-line versions of the
        mistake now fail, and the remaining evasion is a conspicuous edit that
        has to lie about the job's identity in the same diff.

        The expected zone is READ FROM ci.yml, keyed by ``GITHUB_JOB``, and is
        never written down here: a second copy of the answer is a copy that can
        drift from the one the workflow enforces — the same reason the job
        reads ``--floor`` from the script instead of retyping the number.
        ``GITHUB_JOB`` is the job_id — the key of the ``jobs:`` mapping, not the
        rendered matrix name — observed as ``test`` in a live job step on the
        runner rather than assumed from the docs.

        SCOPED TO THIS WORKFLOW ON PURPOSE. ``nightly.yml``'s ``full-suite`` and
        ``coverage`` jobs run ``pytest tests/``, which includes this file, under
        job ids that are not in ci.yml and with no declared clock. Failing there
        would red the nightly for a contract it never signed — the declared PAIR
        is ci.yml's. Inside ci.yml the rule is strict: an unknown job id or a
        missing declaration FAILS rather than skipping, because in that file a
        pytest job without a declared clock is exactly the ambiguity ADR-029
        exists to end. (Reviewers proposed failing on any Actions run; that
        would have broken the nightly, which is why it is scoped instead.)

        BOTH seams are probed, not just September. An offset check at a single
        instant is satisfied by any zone that happens to share the offset there,
        and ``America/Santo_Domingo`` is -4 in January as well as September
        while ``America/New_York`` is -5/-4 — so a single-probe version of this
        would bless that substitution for the Eastern leg forever.
        """
        if os.environ.get("GITHUB_WORKFLOW") != "CI":
            pytest.skip(
                "not the CI workflow; only ci.yml declares the two-clock pair "
                "(nightly runs this same file with no declared clock)"
            )
        job = os.environ.get("GITHUB_JOB")
        jobs = (yaml.safe_load(CI_YML.read_text(encoding="utf-8")) or {}).get("jobs") or {}
        assert job, (
            "running under the CI workflow but GITHUB_JOB is unset. Refusing to skip: "
            "the variable that decides whether this check runs must not be the one "
            "thing an override can remove."
        )
        assert job in jobs, (
            f"GITHUB_JOB={job!r} is not a job in ci.yml. Either the job was renamed "
            "without updating this file, or the identity this check reads was rewritten."
        )
        declared = ((jobs.get(job) or {}).get("env") or {}).get("TZ")
        assert declared is not None, (
            f"ci.yml job {job!r} runs this file but declares no TZ. An unset TZ inherits "
            "the runner host's zone, which is precisely the ambiguity this module exists "
            "to end — declare the clock, or stop running this file in that job."
        )

        for probe in (DISAGREEMENT, WINTER_DISAGREEMENT):
            expected = probe.astimezone(ZoneInfo(declared)).utcoffset()
            actual = probe.astimezone().utcoffset()
            assert actual == expected, (
                f"job {job!r} declares TZ={declared!r} in ci.yml, but the pytest process "
                f"is on a clock whose offset at {probe.isoformat()} is {actual} rather "
                f"than {expected}. Something between the job env and this process "
                "reassigned the zone — an inline TZ= on the command, an export, a "
                "$GITHUB_ENV write, or a tzset() in test setup. The leg is running the "
                "wrong calendar."
            )


# ----------------------------------------------------------------------------
# The production surface. `snapshot_state()["current_day"]` is the value written
# into the PnL checkpoint and compared against on restart, so a wrong day here
# re-anchors a book's daily-loss budget mid-session.
# ----------------------------------------------------------------------------


def _frozen_kill_switch(monkeypatch: pytest.MonkeyPatch, basis: Basis) -> KillSwitch:
    """A ``KillSwitch`` built while the module's clock is frozen at the seam.

    Both symbols the module imported are replaced — ``datetime`` and the
    ``date as _date`` alias — so a regression to EITHER ambient spelling is
    exercised rather than silently reading the real wall clock.
    """
    import sibyl.risk.kill_switch as ks_mod

    monkeypatch.setattr(ks_mod, "datetime", _HostClock(DISAGREEMENT))
    monkeypatch.setattr(ks_mod, "_date", _HostDate(DISAGREEMENT))
    return KillSwitch(1_000_000, basis=basis)


class TestTheKillSwitchDayIsNotTheHostDay:
    """The regression guard. Green in both legs today; each row reds in one leg
    if ``_day_key`` goes back to an ambient derivation."""

    def test_a_utc_book_rolls_on_the_utc_day(self, monkeypatch):
        """Crypto/internal books. A host-clock regression here is invisible to
        the new UTC leg and caught by the Eastern `test` shards — so this row is
        what the EXISTING gate keeps defending, and why the new leg is an
        addition to it rather than a replacement for it."""
        ks = _frozen_kill_switch(monkeypatch, Basis.INTERNAL_UTC)
        assert ks.snapshot_state()["current_day"] == f"{UTC_DAY.isoformat()}@INTERNAL_UTC"

    def test_a_venue_utc_book_rolls_on_the_utc_day(self, monkeypatch):
        ks = _frozen_kill_switch(monkeypatch, Basis.VENUE_UTC)
        assert ks.snapshot_state()["current_day"] == f"{UTC_DAY.isoformat()}@VENUE_UTC"

    def test_an_eastern_book_rolls_on_the_eastern_day(self, monkeypatch):
        """THE row the new leg exists for. A host-clock regression here is
        invisible to every Eastern machine in the project — the `test` shards,
        gmk, the operator's laptop — because all of them agree with the bug.
        Only the UTC leg disagrees, so only the UTC leg can see it."""
        ks = _frozen_kill_switch(monkeypatch, Basis.KALSHI_ET)
        assert ks.snapshot_state()["current_day"] == f"{ET_DAY.isoformat()}@KALSHI_ET"

    def test_the_two_books_disagree_at_this_instant(self, monkeypatch):
        """Stated as a relation so neither leg can satisfy it by accident: at
        this instant the two books are on different days, whatever ``TZ`` says."""
        utc_book = _frozen_kill_switch(monkeypatch, Basis.INTERNAL_UTC)
        et_book = _frozen_kill_switch(monkeypatch, Basis.KALSHI_ET)
        utc_day = utc_book.snapshot_state()["current_day"].split("@")[0]
        et_day = et_book.snapshot_state()["current_day"].split("@")[0]
        assert utc_day != et_day
