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
and gmk is ``America/New_York``, so an unset ``TZ`` inherits Eastern. Verified
2026-09-11: ``timedatectl show -p Timezone`` on gmk returns
``America/New_York``; ``systemctl --user show -p Environment
gh-runner-2.service`` lists no ``TZ``; the live runner's
``/proc/<MainPID>/environ`` contains no ``TZ`` entry. CI, production and the
operator's laptop are therefore all on the SAME calendar, and the one nothing
runs is UTC.

The week's fixes removed host-clock dependence by threading explicit instants
through the code. That worked, and it was measured rather than assumed: on
2026-09-11 the time-basis selection was run under ``TZ=UTC`` and under
``TZ=America/New_York``; both reported *2834 passed, 6 skipped*, and a
testcase-by-testcase comparison of the two JUnit reports found **0 differing
outcomes across 2840 testcases**. So a second-calendar CI leg containing only the
PRE-EXISTING tests would be defending nothing whatsoever.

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
ambient clock agrees with all of them and is invisible *forever*. The bottom row
is why the leg is an ADDITION and not a replacement: neither calendar alone sees
both rows. (Two-sided, always.)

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
from zoneinfo import ZoneInfo

import pytest

from sibyl.civil import Basis, civil_day
from sibyl.risk.kill_switch import KillSwitch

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

#: The same seam in WINTER. 21:30 EST on 2027-01-14 is 02:30 UTC on 2027-01-15,
#: and Eastern is -5 here rather than -4.
#:
#: Present because every other instant in this file is in September, so a
#: derivation that hard-coded a fixed -4 offset instead of resolving the zone —
#: the obvious "simplification" of a ZoneInfo lookup, and a real defect class
#: this repo has already hit (`_NY_MIDNIGHT_UTC_HOUR = 4`, retired by ADR-029's
#: day_bounds) — would be CORRECT at every other assertion here and wrong only
#: from November to March. Neither CI leg would have noticed until it shipped.
#: Panel round 2 (GLM) named the gap; this closes it.
WINTER_DISAGREEMENT = dt.datetime(2027, 1, 15, 2, 30, tzinfo=UTC)
WINTER_UTC_DAY = dt.date(2027, 1, 15)
WINTER_ET_DAY = dt.date(2027, 1, 14)


class _HostClock:
    """A ``datetime`` stand-in frozen at ``instant``, faithful about zones.

    Faithful is the load-bearing word. The no-argument spellings — ``now()``,
    ``today()`` — are exactly the ones that read the HOST zone in CPython, and
    they are the whole defect class. A fake that quietly returned UTC for them
    would make this file green under every ``TZ`` and prove nothing.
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

    def test_the_seam_holds_in_EST_too(self):
        """The winter mirror: -5, not -4, and still two different days.

        A fixed-offset derivation passes every September assertion in this file
        and fails here. Zone resolution is not an optimisation to be inlined.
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
        day is NOT a function of "is this UTC". Every zone from UTC-4 through
        UTC+14 that merely shares UTC's calendar date at this instant — Berlin,
        Kiritimati — sits on ``UTC_DAY`` without being UTC, so a "host day ==
        UTC day iff the host IS UTC" biconditional reds on a developer laptop in
        most of the world while nothing at all is wrong with the code. That is
        the shape that gets a leg disabled in a week, so it is not written here.
        """
        offset = DISAGREEMENT.astimezone().utcoffset()
        if offset not in _CI_LEGS:
            pytest.skip(f"host offset {offset} is neither CI leg (UTC or EDT)")
        assert _host_day_of(DISAGREEMENT) == _CI_LEGS[offset]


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
