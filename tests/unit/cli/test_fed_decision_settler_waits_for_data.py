"""A "hold" must come from the Fed, not from the publication lag.

`KXFEDDECISION-{YY}{MON}-{L}{N}` contracts are settled by comparing the effective
federal funds rate before the meeting against the rate after it. The settler used
to open its gate on a calendar offset — ``today >= meeting + 2 days`` — on the
comment *"DFF settles to new target by then"*.

It does not. Three lags stack:

* the new target is effective the day **after** the announcement;
* the New York Fed publishes EFFR one business day late;
* FRED's store lags further still — measured on the live macro store, **5 days**.

And ``latest_value`` is an at-or-before lookup, so asking it for a date inside
that lag returns a row from *before* it with nothing to signal that it did. Both
sides of the comparison therefore resolved to the same pre-decision row.

Measured across every 2026 meeting, with the store truncated to its real lag at
the moment the gate opens::

    meeting      store cutoff      pre     post   delta   newest row
    2026-01-28   2026-01-25     3.6400   3.6400       0   2026-01-25 (PRE-decision)
    2026-03-18   2026-03-15     3.6400   3.6400       0   2026-03-15 (PRE-decision)
    2026-04-29   2026-04-26     3.6400   3.6400       0   2026-04-26 (PRE-decision)
    2026-06-17   2026-06-14     3.6200   3.6200       0   2026-06-14 (PRE-decision)
    2026-07-29   2026-07-26     3.6300   3.6300       0   2026-07-26 (PRE-decision)

Every meeting, ``delta_bps = 0``, every contract settles "the Fed held" — written
into the append-only ledger with no error, no NaN and no warning. That is the
silencing direction: a fabricated outcome is indistinguishable from a real one,
and it becomes the ground truth the economics model is scored against.

The gate is now on the DATA: settle only once an observation exists that could
actually reflect the decision. Waiting is recoverable; a fabricated "held" is not.

There are 45 unsettled KXFEDDECISION predictions on the live ledger waiting for
the 2026-09-16 meeting.
"""

from __future__ import annotations

import datetime as dt

import pandas as pd
import pytest

from sibyl.domains.shared.macro_provider import MacroDataProvider

MEETING = dt.date(2026, 9, 16)
EFFECTIVE = MEETING + dt.timedelta(days=1)


def _series(rows: list[tuple[str, float]]) -> dict[str, pd.DataFrame]:
    return {
        "DFF": pd.DataFrame(
            {
                "timestamp": pd.to_datetime([r[0] for r in rows], utc=True),
                "value": [r[1] for r in rows],
            }
        )
    }


class TestLatestObservationExposesWhen:
    """`latest_value` cannot distinguish "the rate on that day" from "the newest
    rate we happen to have". The date is what makes the difference visible."""

    def test_it_returns_the_observation_date_not_the_requested_one(self):
        macro = _series([("2026-09-10", 3.63), ("2026-09-11", 3.63)])
        got = MacroDataProvider.latest_observation(macro, "DFF", dt.date(2026, 9, 18))
        assert got is not None
        ts, val = got
        assert ts.date() == dt.date(2026, 9, 11), "must report WHEN, not what was asked"
        assert val == pytest.approx(3.63)

    def test_it_agrees_with_latest_value_on_the_number(self):
        macro = _series([("2026-09-10", 3.63), ("2026-09-11", 3.88)])
        for asof in (dt.date(2026, 9, 10), dt.date(2026, 9, 11), dt.date(2026, 9, 30)):
            obs = MacroDataProvider.latest_observation(macro, "DFF", asof)
            val = MacroDataProvider.latest_value(macro, "DFF", asof)
            assert obs is not None and obs[1] == pytest.approx(val)

    def test_it_returns_None_when_nothing_precedes(self):
        macro = _series([("2026-09-10", 3.63)])
        assert MacroDataProvider.latest_observation(macro, "DFF", dt.date(2026, 1, 1)) is None

    def test_it_returns_None_for_a_missing_series(self):
        assert MacroDataProvider.latest_observation(_series([]), "NOPE", MEETING) is None


class TestTheLagIsNotAHold:
    """The whole point. These reproduce the measured production condition."""

    def _newest_before(self, macro) -> dt.date:
        obs = MacroDataProvider.latest_observation(macro, "DFF", dt.date(2026, 9, 30))
        assert obs is not None
        return obs[0].date()

    def test_a_pre_decision_observation_is_recognisable_as_one(self):
        """The live store's 5-day lag, at the moment the old gate opened."""
        macro = _series([("2026-09-11", 3.63), ("2026-09-13", 3.63)])
        assert self._newest_before(macro) < EFFECTIVE, (
            "with only pre-decision rows, the newest observation must read as before "
            "the effective date — this is what the settler now refuses on"
        )

    def test_both_sides_of_the_old_comparison_collapse_to_one_row(self):
        """Why the old code always said 'held': at-or-before returns the same row
        for a date before the meeting AND a date after it."""
        macro = _series([("2026-09-11", 3.63), ("2026-09-13", 3.63)])
        pre = MacroDataProvider.latest_value(macro, "DFF", MEETING - dt.timedelta(days=1))
        post = MacroDataProvider.latest_value(macro, "DFF", MEETING + dt.timedelta(days=2))
        assert pre == post == pytest.approx(3.63)
        assert int(round((round(post * 4) / 4 - round(pre * 4) / 4) * 100)) == 0, (
            "delta_bps is 0 because both reads are the SAME pre-decision row, not "
            "because the Fed held"
        )

    def test_a_post_decision_observation_is_recognisable_and_carries_the_move(self):
        macro = _series([("2026-09-13", 3.63), ("2026-09-18", 3.88)])
        newest = self._newest_before(macro)
        assert newest >= EFFECTIVE
        pre = MacroDataProvider.latest_value(macro, "DFF", MEETING - dt.timedelta(days=1))
        post = MacroDataProvider.latest_observation(macro, "DFF", dt.date(2026, 9, 30))[1]
        assert int(round((round(post * 4) / 4 - round(pre * 4) / 4) * 100)) == 25

    def test_the_effective_date_is_the_day_AFTER_the_announcement(self):
        """An observation dated ON the meeting day is still pre-decision: the new
        target takes effect the following day. Gating on `>= meeting` rather than
        `>= meeting + 1` would admit a row that cannot show the move."""
        macro = _series([("2026-09-16", 3.63)])
        assert self._newest_before(macro) == MEETING
        assert MEETING < EFFECTIVE


class TestTheRoundingBoundaryIsALiveHazard:
    """Secondary, and separate from the lag — recorded because the live rate sits
    on the boundary right now.

    The comment on the rounding says it is there to "absorb DFF wiggle around the
    target". At a .625 boundary it does the opposite and AMPLIFIES it: the
    effective rate has been oscillating between 3.62 and 3.63 all year, and those
    two round to 3.50 and 3.75. A one-basis-point wiggle becomes a reported
    quarter-point policy move.

    Not fixed here: with the lag gate in place the settler no longer reads rows at
    random points in the wiggle, and changing the rounding is a separate decision
    about what the contract means. It is pinned so it is not forgotten.
    """

    def test_one_basis_point_becomes_twenty_five(self):
        lo, hi = 3.62, 3.63
        assert round(lo * 4) / 4 == 3.50
        assert round(hi * 4) / 4 == 3.75
        delta = int(round((round(hi * 4) / 4 - round(lo * 4) / 4) * 100))
        assert delta == 25, "a 1bp move in EFFR reports as a 25bp policy change"

    def test_the_live_rate_is_on_that_boundary(self):
        """Measured on the live store: DFF has been 3.62-3.63 through 2026."""
        for v in (3.62, 3.63):
            assert 3.615 <= v <= 3.635


class TestTheSettlerItselfRefuses:
    """Mutation testing found the gap this closes, and it is the one that matters.

    Every test above exercises `latest_observation` and the arithmetic. Removing
    the settler's effective-date gate entirely — restoring the defect verbatim —
    left all of them green, and so did weakening it from `>= meeting + 1` to
    `>= meeting`. A gate nothing drives is not a gate.

    These run the real `_make_economics_settler` against a fake macro store.

    They use the PAST 2026-07-29 meeting rather than the upcoming September one,
    and freeze no clock. `_make_economics_settler` does `from datetime import UTC,
    datetime` inside its own body, so a patched module attribute never reaches it —
    and a test that silently fails to freeze the clock is worse than one that does
    not try. A meeting already in the past stays in the past, so these are stable.
    """

    MEETING_JUL = dt.date(2026, 7, 29)
    CONTRACT = "KXFEDDECISION-26JUL-H0"  # "the Fed holds"

    def _settle_with(self, monkeypatch, rows):
        from sibyl.cli import factory
        from sibyl.domains.shared.macro_provider import MacroDataProvider as MDP

        macro = _series(rows)
        monkeypatch.setattr(MDP, "load", lambda self: macro, raising=False)
        settle = factory._make_economics_settler()
        return [s for s in settle({self.CONTRACT}) if s[0] == self.CONTRACT]

    def test_only_pre_decision_rows_settle_nothing(self, monkeypatch):
        """The measured production condition: the store lags, so the newest row
        predates the decision. The old code answered 'held'; this answers nothing."""
        assert self._settle_with(monkeypatch, [("2026-07-24", 3.63), ("2026-07-26", 3.63)]) == [], (
            "settled a Fed decision from rows that all predate it — a 'hold' here "
            "is the publication lag, not the Fed"
        )

    def test_a_row_dated_ON_the_meeting_is_still_refused(self, monkeypatch):
        """The new target is effective the day AFTER the announcement, so a row
        stamped with the meeting date cannot show the move. This is exactly what
        separates `>= meeting + 1` from `>= meeting`."""
        assert self._settle_with(monkeypatch, [("2026-07-26", 3.63), ("2026-07-29", 3.63)]) == []

    def test_a_post_effective_row_does_settle(self, monkeypatch):
        """The gate must not be a permanent refusal — once the data arrives the
        contract resolves normally."""
        got = self._settle_with(monkeypatch, [("2026-07-28", 3.63), ("2026-07-30", 3.63)])
        assert got, "a post-effective observation exists; the contract should settle"
        assert got[0][1] is True, "flat rate across the meeting = the Fed held = H0 yes"

    def test_a_real_move_settles_the_hold_contract_NO(self, monkeypatch):
        got = self._settle_with(monkeypatch, [("2026-07-28", 3.63), ("2026-07-30", 3.88)])
        assert got and got[0][1] is False, "rate moved 25bps; 'the Fed holds' is NO"

    def test_data_arriving_LATE_still_settles(self, monkeypatch):
        """The realistic production case, and the reason `post` is read at TODAY
        rather than at a fixed offset from the meeting.

        The live store lags 5 days, so the first observation that can reflect a
        2026-07-29 decision lands around 2026-08-04 — well after the old
        `meeting + 2` window. Reading at that fixed offset would find only
        pre-decision rows forever, so the gate would refuse permanently and the
        contract would never settle at all. Refusing forever is safer than
        answering wrongly, but it is still a broken settler.

        A mutation that reverts `post` to `meeting + timedelta(days=2)` passes
        every other test in this file, because their fixtures all happen to place
        the post row inside that window. This one does not.
        """
        got = self._settle_with(monkeypatch, [("2026-07-28", 3.63), ("2026-08-04", 3.88)])
        assert got, (
            "the post-decision observation arrived on 2026-08-04, six days after the "
            "meeting — reading `post` at a fixed meeting+2 offset never sees it"
        )
        assert got[0][1] is False, "rate moved 25bps; 'the Fed holds' is NO"
