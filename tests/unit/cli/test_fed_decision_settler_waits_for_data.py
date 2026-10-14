"""A "hold" must come from the Fed, not from the publication lag.

`KXFEDDECISION-{YY}{MON}-{L}{N}` contracts are settled by comparing the effective
federal funds rate before the meeting against the rate after it. The settler used
to open its gate on a calendar offset — ``today >= meeting + 2 days`` — on the
comment *"DFF settles to new target by then"*.

It does not. Three lags stack:

* the new target is effective the day **after** the announcement (the FOMC
  implementation note: "Effective <next business day>, the Committee directs the
  Desk to ... maintain the federal funds rate in a target range of ...");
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

The gate is now on the DATA: the settler waits for the observation dated ON the
effective date and reports the contract PENDING until that row exists (the
forecast sweep retries a pending id every cycle and never dead-letters it — see
``SettlementBatch``). Waiting is recoverable; a fabricated "held" is not.

There are 45 unsettled KXFEDDECISION predictions on the live ledger waiting for
the 2026-09-16 meeting.

How the store is modelled here (PR #2162 panel, OpenAI): FRED rows carry their
OBSERVATION date — ``macro_fetcher`` stamps ``obs.date`` — however late they reach
the parquet. "Late data" is therefore a store whose CONTENTS change between
sweeps while every row keeps its own date: ``_Store.arrive`` appends rows to a
live store the same settler instance reads on its next call. A fixture dated
``meeting + 6`` is not late data; it is a different day's observation.

On clocks: the settler tests use the PAST 2026-07-29 meeting so nothing needs
freezing — the outcome is a pure function of the store (``today`` only chooses a
log level). Where a calendar gate must be exercised (a RATECUTCOUNT horizon, a CPI
release date) ``datetime.datetime`` IS patched before the factory call: the
factory's inner ``from datetime import UTC, datetime`` executes at construction
time, so the patch reaches it. (An earlier docstring here claimed it could not;
that was wrong — Kimi, PR #2162 panel.)
"""

from __future__ import annotations

import datetime as dt
import logging

import pandas as pd
import pytest

from sibyl.cli import factory
from sibyl.domains.shared.macro_provider import MacroDataProvider
from sibyl.execution.live_trader import SettlementBatch

MEETING = dt.date(2026, 9, 16)
EFFECTIVE = MEETING + dt.timedelta(days=1)
MEETING_JUL = dt.date(2026, 7, 29)
EFFECTIVE_JUL = MEETING_JUL + dt.timedelta(days=1)

H0, H25, H26, C25, C26 = (f"KXFEDDECISION-26JUL-{c}" for c in ("H0", "H25", "H26", "C25", "C26"))
PARTITION = {H0, H25, H26, C25, C26}


def _series(rows: list[tuple[str, float]]) -> dict[str, pd.DataFrame]:
    return {
        "DFF": pd.DataFrame(
            {
                "timestamp": pd.to_datetime([r[0] for r in rows], utc=True),
                "value": [r[1] for r in rows],
            }
        )
    }


class _Store:
    """A macro store whose CONTENTS change between settler calls while every row
    keeps its own observation date — the shape of the real FRED ingest."""

    def __init__(self, rows: list[tuple[str, float]]):
        self.rows = list(rows)
        self.load_error: Exception | None = None

    def arrive(self, *rows: tuple[str, float]) -> None:
        self.rows.extend(rows)

    def macro(self) -> dict[str, pd.DataFrame]:
        if self.load_error is not None:
            raise self.load_error
        return _series(sorted(self.rows))

    def break_ingest(self, exc: Exception | None) -> None:
        """Make the next ``provider.load()`` raise — a parquet being replaced by a
        deploy, an ingest lock, a disk hiccup. Transient, not a contract fact."""
        self.load_error = exc


@pytest.fixture
def build(monkeypatch):
    """The REAL ``_make_economics_settler`` reading a live ``_Store``.

    Returns ``(settle, store)``; ``settle`` is one settler INSTANCE, so calling it
    again after ``store.arrive(...)`` is "the next sweep, no restart"."""

    def _build(rows: list[tuple[str, float]]):
        store = _Store(rows)
        monkeypatch.setattr(MacroDataProvider, "load", lambda self: store.macro())
        return factory._make_economics_fred_reader(), store

    return _build


def _pin_today(monkeypatch, y: int, m: int, d: int) -> None:
    import datetime as _dt
    from datetime import UTC, datetime

    class FakeDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(y, m, d, tzinfo=tz or UTC)

    monkeypatch.setattr(_dt, "datetime", FakeDateTime)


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

    def test_both_sides_of_the_old_comparison_collapse_to_one_row(self):
        """Why the old code always said 'held': at-or-before returns the same row
        for a date before the meeting AND a date after it."""
        macro = _series([("2026-09-11", 3.63), ("2026-09-13", 3.63)])
        pre = MacroDataProvider.latest_value(macro, "DFF", MEETING - dt.timedelta(days=1))
        post = MacroDataProvider.latest_value(macro, "DFF", MEETING + dt.timedelta(days=2))
        assert pre == post == pytest.approx(3.63)
        obs = MacroDataProvider.latest_observation(macro, "DFF", MEETING + dt.timedelta(days=2))
        assert obs is not None and obs[0].date() == dt.date(2026, 9, 13) < EFFECTIVE, (
            "the 'post' read is a pre-decision row — visible only through the date"
        )


class TestFirstObservationOnOrAfter:
    """The complement the settler actually needs: the row ON the event date,
    waited for — never "the newest row we happen to have"."""

    def test_it_returns_the_first_row_at_or_after(self):
        macro = _series([("2026-09-13", 3.63), ("2026-09-17", 3.88), ("2026-09-25", 3.62)])
        got = MacroDataProvider.first_observation_on_or_after(macro, "DFF", EFFECTIVE)
        assert got is not None
        assert got[0].date() == EFFECTIVE and got[1] == pytest.approx(3.88)

    def test_it_returns_None_while_no_such_row_exists(self):
        """The publication lag, as the settler sees it: nothing to read YET."""
        macro = _series([("2026-09-13", 3.63), ("2026-09-16", 3.63)])
        assert MacroDataProvider.first_observation_on_or_after(macro, "DFF", EFFECTIVE) is None

    def test_it_skips_a_gap_to_the_next_row(self):
        macro = _series([("2026-09-13", 3.63), ("2026-09-19", 3.88)])
        got = MacroDataProvider.first_observation_on_or_after(macro, "DFF", EFFECTIVE)
        assert got is not None and got[0].date() == dt.date(2026, 9, 19)

    def test_it_handles_a_tz_naive_frame(self):
        df = pd.DataFrame({"timestamp": pd.to_datetime(["2026-09-17"]), "value": [3.88]})
        got = MacroDataProvider.first_observation_on_or_after({"DFF": df}, "DFF", EFFECTIVE)
        assert got is not None and got[1] == pytest.approx(3.88)

    def test_missing_series_or_empty_store(self):
        assert MacroDataProvider.first_observation_on_or_after(_series([]), "DFF", MEETING) is None
        assert MacroDataProvider.first_observation_on_or_after(None, "DFF", MEETING) is None


class TestTheSettlerWaitsForTheEffectiveDayRow:
    """These run the real ``_make_economics_settler`` against a live fake store.

    Mutation testing on the first version of this PR found that every test
    exercised ``latest_observation`` and the arithmetic but never drove the
    settler — removing the gate entirely left them all green. A gate nothing
    drives is not a gate. Every test here drives it.
    """

    def _only(self, result, cid):
        return [s for s in result if s[0] == cid]

    def test_only_pre_decision_rows_are_PENDING_not_settled(self, build):
        """The measured production condition: the store lags, so the newest row
        predates the decision. The old code answered 'held'; this answers
        'not yet' — and says so, so the sweep does not count it as a miss."""
        settle, _ = build([("2026-07-24", 3.63), ("2026-07-26", 3.63)])
        result = settle({H0})
        assert self._only(result, H0) == [], (
            "settled a Fed decision from rows that all predate it — a 'hold' here "
            "is the publication lag, not the Fed"
        )
        assert isinstance(result, SettlementBatch) and H0 in result.pending, (
            "a not-yet-published print must be reported PENDING, or the forecast "
            "sweep dead-letters the row after three misses and never asks again"
        )

    def test_a_row_dated_ON_the_meeting_is_still_pending(self, build):
        """The new target is effective the day AFTER the announcement, so a row
        stamped with the meeting date cannot show the move."""
        settle, _ = build([("2026-07-26", 3.63), ("2026-07-29", 3.63)])
        result = settle({H0})
        assert self._only(result, H0) == [] and H0 in result.pending

    def test_a_meeting_still_ahead_is_pending_not_unresolvable(self, build):
        """The 45 live rows on 2026-09-09: the September meeting has not happened.
        Under the old sweep accounting they would be dead-lettered in three
        sweeps (three minutes at a 60s poll) a week before the decision."""
        sep_h0 = "KXFEDDECISION-26SEP-H0"
        settle, _ = build([("2026-09-07", 3.63), ("2026-09-08", 3.63)])
        result = settle({sep_h0})
        assert result == [] and sep_h0 in result.pending

    def test_the_effective_day_row_settles_a_hold(self, build):
        settle, _ = build([("2026-07-28", 3.63), ("2026-07-30", 3.63)])
        got = self._only(settle({H0}), H0)
        assert got == [(H0, True, 0.0)], "flat rate across the meeting = the Fed held = H0 yes"

    def test_data_arriving_LATE_settles_once_it_arrives(self, build):
        """The realistic production case, modelled as the ingest actually behaves.

        Sweep 1: the store holds only the pre-decision row — the effective-day
        observation has not been published. PENDING. Then the 2026-07-30 row
        ARRIVES (still dated 07-30: a late row keeps its observation date) and
        the SAME settler instance — no restart — settles on its next call.
        """
        settle, store = build([("2026-07-28", 3.63)])
        first = settle({H0})
        assert first == [] and H0 in first.pending
        store.arrive(("2026-07-30", 3.88))
        got = self._only(settle({H0}), H0)
        assert got == [(H0, False, 25.0)], "rate moved 25bps; 'the Fed holds' is NO"

    def test_post_is_the_effective_day_row_not_the_newest_row(self, build):
        """After a pause the store can hold rows well past the meeting — a later
        meeting's print, an intermeeting move. The decision is read from the
        row ON the effective date; a move three weeks later is not this meeting's.
        (Grok, Kimi, OpenAI — PR #2162 panel.)"""
        settle, _ = build([("2026-07-28", 3.63), ("2026-07-30", 3.63), ("2026-08-20", 3.88)])
        got = self._only(settle({H0}), H0)
        assert got == [(H0, True, 0.0)], (
            "the Fed held on 07-29 (07-28 → 07-30 flat); the 08-20 move belongs to "
            "something else and must not be attributed to this meeting"
        )

    def test_a_hole_across_the_effective_date_is_unresolvable_not_answered_later(
        self, build, caplog
    ):
        """No row on/near the effective date, next row three weeks on: the store
        has a hole. That row may be a different event's print, so the read is
        UNRESOLVABLE (a WARNING, and it counts toward dead-letter) — it is
        neither settled from the later row nor reported as merely pending."""
        settle, _ = build([("2026-07-28", 3.63), ("2026-08-20", 3.88)])
        with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
            result = settle({H0})
        assert self._only(result, H0) == []
        assert H0 not in result.pending
        assert any(
            "UNRESOLVABLE" in r.getMessage() and "hole" in r.getMessage() for r in caplog.records
        )

    def test_pre_is_the_row_before_the_meeting_not_the_meeting_day_row(self, build):
        """The pre side is gated too (the panel found ``_pre_ts`` was read by no
        gate). A meeting-day print differing from the day before must not become
        'pre': the comparison is meeting-1 → effective."""
        settle, _ = build([("2026-07-28", 3.63), ("2026-07-29", 3.88), ("2026-07-30", 3.88)])
        got = self._only(settle({H25}), H25)
        assert got == [(H25, True, 25.0)], "pre is the 07-28 row (3.63): a 25bp hike"

    def test_a_missing_pre_row_is_unresolvable_never_a_crash(self, build):
        """DeepSeek's mutation: an unguarded unpack of a missing pre row raised
        ``TypeError``, which ``_settle_expired`` swallows — taking the WHOLE
        batch down with it. Missing pre is unresolvable for that contract only."""
        settle, _ = build([("2026-07-30", 3.88)])
        result = settle({H0})
        assert self._only(result, H0) == [] and H0 not in result.pending

    def test_a_pre_row_far_before_the_meeting_is_unresolvable(self, build):
        """A gappy store (…June 1, then the effective date) would otherwise compute
        a 'move' across two months of missing prints."""
        settle, _ = build([("2026-06-01", 3.63), ("2026-07-30", 3.63)])
        result = settle({H0})
        assert self._only(result, H0) == [] and H0 not in result.pending

    @pytest.mark.parametrize(
        ("post_date", "expect_resolved"),
        [
            ("2026-07-30", True),   # gap 0 — the effective day itself
            ("2026-07-31", True),   # gap 1 — one skipped '.' row
            ("2026-08-02", True),   # gap 3 — the documented bound, inclusive
            ("2026-08-03", False),  # gap 4 — past the bound: a hole
        ],
    )  # fmt: skip
    def test_the_post_gap_bound_is_exactly_three_days(self, build, post_date, expect_resolved):
        """`_FED_POST_MAX_GAP_DAYS = 3` was pinned only from ONE side: every
        resolving fixture had its post row ON the effective date (gap 0) and the
        hole fixture was 21 days out, so tightening the bound to `>= 1` — which
        rejects a store with a single skipped print — survived the suite (Kimi,
        Grok, round 2). Both sides of the boundary now have a case.
        """
        settle, _ = build([("2026-07-28", 3.63), (post_date, 3.88)])
        got = [s for s in settle({H25}) if s[0] == H25]
        assert bool(got) is expect_resolved, (
            f"a post row at {post_date} must {'resolve' if expect_resolved else 'be a hole'}"
        )

    def test_still_pending_long_after_the_meeting_escalates_to_a_WARNING(
        self, build, monkeypatch, caplog
    ):
        """`_FED_SETTLE_STALE_DAYS` is the ONLY persistent operator signal for a
        dead ingest — the condition the production pause record is built around
        ("check sibyl-macro ingest ... before this becomes 'never settled'"). Round
        2 (Kimi) found that deleting the escalation branch left the whole suite
        green: caplog was only ever used on the UNRESOLVABLE line.

        Waiting is not a miss, so nothing else will ever page anyone.
        """
        _pin_today(monkeypatch, 2026, 8, 15)  # 17 days after the 07-29 meeting
        settle, _ = build([("2026-07-28", 3.63)])  # the print never arrived
        with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
            result = settle({H0})
        assert H0 in result.pending, "a missing print stays pending — it is never a hold"
        assert any(
            "STILL pending" in r.getMessage() and "ingest has not caught up" in r.getMessage()
            for r in caplog.records
        ), "a print still missing 17 days after the FOMC must escalate past INFO"

    def test_it_does_NOT_escalate_while_the_wait_is_still_normal(self, build, monkeypatch, caplog):
        """The other side of the threshold. Without this, "escalate immediately"
        is a surviving mutation and the WARNING stops meaning "something is wrong"
        (round 3: Kimi). FRED's measured lag is 5 days; `_FED_SETTLE_STALE_DAYS`
        is 10, so day 5 must stay quiet."""
        _pin_today(monkeypatch, 2026, 8, 3)  # 5 days after the 07-29 meeting
        settle, _ = build([("2026-07-28", 3.63)])
        with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
            result = settle({H0})
        assert H0 in result.pending
        assert not any("STILL pending" in r.getMessage() for r in caplog.records), (
            "a normal publication lag must not page anyone"
        )

    def test_the_sign_of_the_move_is_settled_not_only_its_magnitude(self, build):
        """Kimi's surviving mutation: swapping pre and post negates the delta and
        H0 alone (``delta == 0``) cannot see it. C25 and H25 can."""
        settle, _ = build([("2026-07-28", 3.63), ("2026-07-30", 3.38)])
        result = settle({H25, C25})
        assert {s[0]: (s[1], s[2]) for s in result} == {C25: (True, -25.0), H25: (False, -25.0)}


class TestTheObservationDayNamesItsBasis:
    """ADR-029: the day a DFF row is observed on must not be a property of the
    PARQUET's timezone.

    ``post_ts.date()`` / ``pre_ts.date()`` read a tz-aware ``pd.Timestamp`` in
    **whatever zone the frame happens to carry** — Python returns the LOCAL date of
    an aware datetime, it does not convert. The production path stamps UTC twice
    over (``macro_fetcher`` writes ``strptime(obs.date).replace(tzinfo=UTC)``;
    ``MacroDataProvider._load_uncached`` then forces ``pd.to_datetime(..., utc=True)``),
    so today both spellings agree — which is exactly why nothing here noticed that
    the *rule* was "inherit the storage layer's zone", the one basis ADR-029 names
    as never correct.

    The gap it opens is a real settlement outcome, not a cosmetic one:
    ``_FED_POST_MAX_GAP_DAYS`` is counted in days from the derived day, so a row one
    day either side of the boundary is the difference between RESOLVED and
    "a hole in the store". These tests pin the derivation on one named basis,
    ``Basis.INTERNAL_UTC`` — the basis the ingest actually writes, declared rather
    than inherited — and they fail on the previous ``.date()`` spelling.
    """

    @staticmethod
    def _zoned(rows: list[tuple[str, float]], tz: str | None) -> dict[str, pd.DataFrame]:
        """A DFF frame carrying *tz*, or tz-naive when *tz* is ``None``.

        ``_series`` above always forces UTC, so it cannot express the question:
        the two zones have to disagree for the derivation to be observable at all.
        """
        stamps = pd.to_datetime([r[0] for r in rows])
        if tz is not None:
            stamps = stamps.tz_localize(tz)
        return {"DFF": pd.DataFrame({"timestamp": stamps, "value": [r[1] for r in rows]})}

    def _settle(self, monkeypatch, macro: dict[str, pd.DataFrame], ids: set[str]):
        monkeypatch.setattr(MacroDataProvider, "load", lambda self: macro)
        return factory._make_economics_fred_reader()(ids)

    # The 2026-07-29 meeting is effective 2026-07-30, and _FED_POST_MAX_GAP_DAYS is
    # 3 — so 2026-08-02 is the last day a post row may be dated and still resolve,
    # and 2026-08-03 is the first that is a hole. A stamp at 23:30 ET on 08-02 is
    # 03:30 UTC on 08-03; a stamp at 00:30 ET the same ET day is 04:30 UTC on 08-02.
    # One ET day, two UTC days, straddling the gate.
    _PRE = ("2026-07-27 12:00", 3.63)  # mid-day: the same day in both zones

    @pytest.mark.parametrize(
        ("clock", "expect_settled", "expect_day"),
        [
            pytest.param("00:30", True, "2026-08-02", id="0030-ET-is-still-2026-08-02-in-UTC"),
            pytest.param("23:30", False, "2026-08-03", id="2330-ET-is-already-2026-08-03-in-UTC"),
        ],
    )
    def test_two_stamps_on_one_ET_day_are_two_UTC_observation_days(
        self, monkeypatch, clock, expect_settled, expect_day
    ):
        """The discriminating pair. Under ``.date()`` on an ET-zoned frame BOTH
        stamps derive 2026-08-02 and both settle — the 23:30 row's extra day is
        invisible, because the day was read in the frame's zone.
        """
        macro = self._zoned([self._PRE, (f"2026-08-02 {clock}", 3.88)], "America/New_York")

        status, delta, detail = factory._read_fed_decision(macro, MEETING_JUL)
        assert expect_day in detail, (
            f"a row stamped {clock} ET on 2026-08-02 is {expect_day} in UTC; the "
            f"settler reported {detail!r} — it read the day in the frame's zone"
        )

        result = self._settle(monkeypatch, macro, {H25})
        if expect_settled:
            assert list(result) == [(H25, True, 25.0)]
            assert status == "resolved" and delta == 25
        else:
            assert list(result) == [], (
                "a post row 4 days after the effective date is past "
                "_FED_POST_MAX_GAP_DAYS — settling it attributes a possibly "
                "different event's print to this meeting"
            )
            assert H25 not in result.pending, "a hole in the store is not a wait"
            assert status == "unresolvable" and delta is None

    def test_one_instant_settles_the_same_whatever_zone_the_frame_carries(self, monkeypatch):
        """The rule, stated directly: the answer is a function of the INSTANT, not
        of how the parquet spells it.

        ``2026-08-03 03:30Z`` and ``2026-08-02 23:30-04:00`` are the same instant.
        Under ``.date()`` the UTC frame refuses and the ET frame settles — the same
        row, two answers, decided by a storage detail no caller can see.
        """
        answers = {
            zone: factory._read_fed_decision(
                self._zoned([self._PRE, (stamp, 3.88)], zone), MEETING_JUL
            )
            for zone, stamp in (
                ("UTC", "2026-08-03 03:30"),
                ("America/New_York", "2026-08-02 23:30"),
            )
        }
        assert len({(a[0], a[1]) for a in answers.values()}) == 1, (
            f"one instant, two frames, two settlement outcomes: {answers}"
        )
        # And both of them refuse, rather than both resolving: the instant really
        # is 4 days past the effective date.
        assert {a[0] for a in answers.values()} == {"unresolvable"}

        # Drives the settler for each zone too — a pure-function assertion cannot
        # see a gate the dispatch loop applies.
        for zone, stamp in (("UTC", "2026-08-03 03:30"), ("America/New_York", "2026-08-02 23:30")):
            result = self._settle(monkeypatch, self._zoned([self._PRE, (stamp, 3.88)], zone), {H25})
            assert list(result) == [] and H25 not in result.pending, f"frame zone {zone}"

    def test_a_zoneless_frame_settles_rather_than_abandoning_the_whole_sweep(self, monkeypatch):
        """``civil_day`` raises on a naive instant, and a raise HERE is not a local
        failure.

        A tz-naive DFF frame is a shape this tree pins as supported —
        ``TestFirstObservationOnOrAfter.test_it_handles_a_tz_naive_frame`` above, and
        ``MacroDataProvider._series_and_stamp``'s own ``tz_localize(None)`` branch.
        Both settler call sites catch ``Exception`` and ``return`` with no batch
        (``live_trader.py:4432`` and ``:5009``), so one raise inside
        ``_read_fed_decision`` makes EVERY id in the sweep a miss — three sweeps and
        all 45 September rows are dead-lettered until a daemon restart. That is
        round 2's defect (``TestATransientStoreFailureIsNotAContractFact``) through a
        new door, so the naive stamp is restored to the basis the ingest wrote
        rather than refused.
        """
        macro = self._zoned([("2026-07-27", 3.63), ("2026-07-30", 3.88)], None)
        result = self._settle(monkeypatch, macro, PARTITION)
        assert {s[0]: (s[1], s[2]) for s in result} == {
            H0: (False, 25.0),
            H25: (True, 25.0),
            H26: (False, 25.0),
            C25: (False, 25.0),
            C26: (False, 25.0),
        }, "a zoneless frame carries the same labels with the zone dropped, not no answer"

    def test_the_zoneless_stamp_is_restored_to_UTC_and_not_to_some_other_zone(self, monkeypatch):
        """Round 5 (GLM): the test above uses MIDNIGHT stamps, and a midnight stamp
        restored to ANY zone lands on the same UTC day — so mutating
        ``replace(tzinfo=UTC)`` to ``replace(tzinfo=ZoneInfo("America/New_York"))``
        survived all 57 tests. Measured, not reasoned: the mutated tree ran
        ``57 passed``.

        A non-midnight zoneless stamp on the gate boundary separates them. The post
        row is 22:00 on 2026-08-02, the last day inside ``_FED_POST_MAX_GAP_DAYS``:
        restored to UTC it stays 2026-08-02 and resolves; restored to ET it becomes
        2026-08-03 02:00Z — one day past the gate — and the contract would be
        refused as a hole. UTC is the restoration the ingest's own convention
        implies, so RESOLVED is the correct side.
        """
        macro = self._zoned([("2026-07-27 12:00", 3.63), ("2026-08-02 22:00", 3.88)], None)
        result = self._settle(monkeypatch, macro, {H25})
        assert list(result) == [(H25, True, 25.0)], (
            "a zoneless 22:00 stamp restored to anything east of UTC crosses into "
            "the next UTC day and falls outside _FED_POST_MAX_GAP_DAYS"
        )

    def test_the_PRE_side_is_converted_too_and_it_moves_a_settlement(self, monkeypatch):
        """Round 5, 7/7 legs: every fixture above pins only the POST site.

        ``_PRE`` is deliberately midday, so reverting ONLY
        ``pre_day = _observation_day(pre_ts)`` to ``pre_ts.date()`` survived the whole
        file. Measured, not reasoned: the mutated tree ran ``57 passed``.

        The discriminating pre input is the ``_FED_PRE_MAX_GAP_DAYS`` boundary
        (OpenAI's case, verified against the real provider). A pre row at
        2026-07-21 23:30 ET is 2026-07-22 03:30Z:

        * old ``.date()`` → 2026-07-21, gap to the 07-29 meeting is 8 > 7 →
          UNRESOLVABLE, "a hole in the store";
        * ``civil_day(..., INTERNAL_UTC)`` → 2026-07-22, gap 7 → RESOLVED, +25bp.

        NOT the other pre gate. Two legs proposed pinning ``pre_day < meeting`` with a
        23:30 stamp dated ``meeting - 1``; that gate is structurally immune and their
        fixture is unreachable. ``_series_and_stamp`` localises the naive ``as_of``
        into the FRAME's zone, so the pre cutoff is ``(meeting-1) 00:00`` frame-local
        and an evening stamp on ``meeting-1`` is filtered out before any derivation
        happens — ``latest_observation`` returns None for it, measured. Every row
        that survives the cutoff has a UTC day of at most ``meeting-1``, so the UTC
        reading can never push ``pre_day`` up onto the meeting.
        """
        macro = self._zoned(
            [("2026-07-21 23:30", 3.63), ("2026-07-30 12:00", 3.88)], "America/New_York"
        )
        result = self._settle(monkeypatch, macro, {H25})
        assert list(result) == [(H25, True, 25.0)], (
            "the pre row is 2026-07-22 in UTC — exactly _FED_PRE_MAX_GAP_DAYS before "
            "the meeting. Read in the frame's own zone it is 2026-07-21, one day too "
            "far, and the contract is refused as a hole that is not there"
        )


class TestTheQuantizationBoundaryDoesNotSettleWrong:
    """The `.625` boundary — decided, not pinned (PR #2162 panel, 7/7).

    Rounding each LEVEL to the 25bp grid put the decision boundary at x.625 and
    x.875 — exactly where the effective rate sits (a few bp under the top of its
    range: 3.62-3.63 inside 3.50-3.75, ~3.87 after a 25bp hike). So a 1bp wobble
    across a hold read as a 25bp move (3.62→3.50, 3.63→3.75: H0 NO, H25 YES) and a
    real 24bp hike read as a hold (3.63→3.75, 3.87→3.75: H0 YES). Kimi's point,
    verified: after a real hike the target mid is itself a boundary, so every
    contract code is exposed at some meeting.

    The move is now the RAW basis-point delta quantized to the nearest 25, which
    puts the boundaries at ±12.5bp and ±37.5bp — where the rate never sits across
    one meeting absent a policy move. Each case below drives all five contracts
    of the partition through the settler and asserts the ONE code that settles
    YES plus the realized delta every row carries.
    """

    @pytest.mark.parametrize(
        ("pre", "post", "yes_code", "delta"),
        [
            pytest.param(3.62, 3.63, H0, 0.0, id="hold-1bp-wobble-up-across-.625"),
            pytest.param(3.63, 3.62, H0, 0.0, id="hold-1bp-wobble-down-across-.625"),
            pytest.param(3.63, 3.63, H0, 0.0, id="hold-flat"),
            pytest.param(3.63, 3.87, H25, 25.0, id="hike-25-landing-under-3.875"),
            pytest.param(3.63, 3.88, H25, 25.0, id="hike-25-landing-over-3.875"),
            pytest.param(3.62, 3.88, H25, 25.0, id="hike-26bp-raw"),
            pytest.param(3.63, 3.38, C25, -25.0, id="cut-25"),
            pytest.param(3.63, 3.37, C25, -25.0, id="cut-26bp-raw-was-read-as-50"),
            pytest.param(3.63, 4.13, H26, 50.0, id="hike-50"),
            pytest.param(3.63, 3.12, C26, -50.0, id="cut-51bp-raw"),
        ],
    )
    def test_exactly_one_code_settles_yes_and_it_is_the_right_one(
        self, build, pre, post, yes_code, delta
    ):
        settle, _ = build([("2026-07-28", pre), ("2026-07-30", post)])
        result = {s[0]: (s[1], s[2]) for s in settle(PARTITION)}
        assert set(result) == PARTITION, "every leg of the partition settles together"
        assert {cid for cid, (yes, _) in result.items() if yes} == {yes_code}, (
            f"{pre} → {post}: the partition must resolve exactly {yes_code} YES, got "
            f"{[cid for cid, (yes, _) in result.items() if yes]}"
        )
        assert {rv for _, rv in result.values()} == {delta}


class TestRateCutCountUsesTheSameGate:
    """KXRATECUTCOUNT had the identical defect and was untouched by the first
    version of this PR (Gemini, Grok, GLM): ``latest_value`` at meeting-1 and
    meeting+2, both the same pre-decision row, so every cut count was computed
    from data that could not show a cut. Every meeting inside the horizon is now
    read exactly as a KXFEDDECISION contract is — the effective-day row, waited for.
    """

    T3 = "KXRATECUTCOUNT-26DEC31-T3"

    # Cuts at Mar 18, Sep 16 and Dec 9; holds elsewhere. Pre row at meeting-1 and
    # the effective-day row for every meeting EXCEPT December, whose print has not
    # been published when the horizon passes (the store lags).
    ROWS_LAGGING_AT_DEC = [
        ("2026-01-27", 4.50),
        ("2026-01-29", 4.50),
        ("2026-03-17", 4.50),
        ("2026-03-19", 4.25),
        ("2026-04-28", 4.25),
        ("2026-04-30", 4.25),
        ("2026-06-16", 4.25),
        ("2026-06-18", 4.25),
        ("2026-07-28", 4.25),
        ("2026-07-30", 4.25),
        ("2026-09-15", 4.25),
        ("2026-09-17", 4.00),
        ("2026-10-27", 4.00),
        ("2026-10-29", 4.00),
        ("2026-12-08", 4.00),
    ]

    def test_a_meeting_whose_print_is_not_yet_published_makes_the_count_PENDING(
        self, build, monkeypatch
    ):
        """Three cuts happened; the store cannot show the third yet. The old read
        counted two (the December pre-decision row on both sides) and settled
        'fewer than 3 cuts' — a fabricated NO. Now: pending until the row lands."""
        _pin_today(monkeypatch, 2027, 1, 5)
        settle, store = build(self.ROWS_LAGGING_AT_DEC)
        first = settle({self.T3})
        assert first == [] and self.T3 in first.pending, (
            "the December print is not in the store — the count is not knowable yet"
        )
        store.arrive(("2026-12-10", 3.75))
        assert settle({self.T3}) == [(self.T3, True, 3.0)]

    def test_a_horizon_still_ahead_is_pending(self, build, monkeypatch):
        _pin_today(monkeypatch, 2026, 6, 1)
        settle, _ = build(self.ROWS_LAGGING_AT_DEC)
        result = settle({self.T3})
        assert result == [] and self.T3 in result.pending

    def test_a_sub_quarter_wobble_at_a_hold_meeting_is_not_a_cut(self, build, monkeypatch):
        """Under level-rounding a 3.63 → 3.62 wobble at a hold meeting counted as a
        25bp cut. With the delta quantized it is 0."""
        _pin_today(monkeypatch, 2027, 1, 5)
        rows = [(d, v) for d, v in self.ROWS_LAGGING_AT_DEC if not d.startswith("2026-12")]
        rows += [("2026-12-08", 3.63), ("2026-12-10", 3.62)]
        settle, _ = build(rows)
        # Sep cut (4.25 → 4.00) + Mar cut = 2; the December wobble is not a third.
        assert settle({self.T3}) == [(self.T3, False, 2.0)]

    # One 25bp cut in March, one FIFTY-bp cut in September, holds elsewhere.
    # The contract counts 25bp cuts, so the September move is TWO of them: the
    # correct count is 3, and `cut_count += 1` would make it 2.
    ROWS_WITH_A_50BP_CUT = [
        ("2026-01-27", 4.50), ("2026-01-29", 4.50),
        ("2026-03-17", 4.50), ("2026-03-19", 4.25),   # −25bp
        ("2026-04-28", 4.25), ("2026-04-30", 4.25),
        ("2026-06-16", 4.25), ("2026-06-18", 4.25),
        ("2026-07-28", 4.25), ("2026-07-30", 4.25),
        ("2026-09-15", 4.25), ("2026-09-17", 3.75),   # −50bp: counts as TWO cuts
        ("2026-10-27", 3.75), ("2026-10-29", 3.75),
        ("2026-12-08", 3.75), ("2026-12-10", 3.75),
    ]  # fmt: skip

    def test_a_50bp_cut_counts_as_two(self, build, monkeypatch):
        """`cut_count += (-delta) // 25` — the line's own comment promises "50bp
        counts as 2, 75bp as 3", and round 2 found nothing pinned it: every cut in
        the other fixtures is exactly 25bp, so `cut_count += 1` gave the same
        answer and survived all 41 tests (Gemini, Grok, GLM, Kimi).

        Not hypothetical: the Fed cut 50bp in September 2024, and 50bp then 100bp
        in March 2020. Under the mutation this contract settles NO on a count of 2
        and writes 2.0 as the realized value into the APPEND-ONLY ledger.
        """
        _pin_today(monkeypatch, 2027, 1, 5)
        settle, _ = build(self.ROWS_WITH_A_50BP_CUT)
        assert settle({self.T3}) == [(self.T3, True, 3.0)], (
            "one 25bp cut plus one 50bp cut is THREE 25bp cuts, not two"
        )

    def test_a_hole_at_one_meeting_never_settles_a_partial_count(self, build, monkeypatch):
        """A partial count is a wrong count (round 1), and round 2 (GLM) found the
        guard that enforces it — `if blocked is not None: continue` — was deletable
        with every test still green: no fixture had an UNRESOLVABLE meeting inside
        a horizon. Without it the contract settles from the meetings BEFORE the
        hole and silently drops the rest.

        Only September's effective-day print is dropped, so the next row is six
        weeks on and that meeting is a hole. October still RESOLVES and December is
        still PENDING after it — which is what makes the test discriminate: with
        `break` the FIRST non-resolved status wins (unresolvable → refuse), with
        `continue` the LAST one would (pending → retried forever, never
        dead-lettered), so a permanent hole would masquerade as a recoverable
        wait. Round 3 (Kimi) found the earlier fixture could not tell those apart
        because it had no resolved meeting after the hole.
        """
        _pin_today(monkeypatch, 2027, 1, 5)
        rows = [(d, v) for d, v in self.ROWS_LAGGING_AT_DEC if d != "2026-09-17"]
        settle, _ = build(rows)
        result = settle({self.T3})
        assert list(result) == [], "a count computed across a hole must not settle"
        assert self.T3 not in result.pending, (
            "a hole is a data-quality fact, not a timing one — it is unresolvable, not "
            "pending; a later pending meeting must not downgrade it to a wait"
        )

    def test_a_year_with_no_FOMC_CALENDAR_never_settles_a_count_of_zero(
        self, build, monkeypatch, caplog
    ):
        """`meetings = [d for d in _FOMC_MEETINGS.get(year, []) if d <= horizon]` is
        EMPTY for a year past `_FOMC_HORIZON_YEAR` (verified: only 2026-2028 are
        populated). The loop then never runs, `blocked` stays None, and the
        contract settled `cut_count = 0` — a fabricated NO from an absent calendar,
        not from data (Kimi, round 2).

        An empty calendar is exactly the condition `_fomc_meeting_for` already
        WARNS about; the settler must refuse, not answer.
        """
        _pin_today(monkeypatch, 2030, 1, 5)
        cid = "KXRATECUTCOUNT-29DEC31-T3"
        settle, _ = build(self.ROWS_LAGGING_AT_DEC)
        with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
            result = settle({cid})
        assert list(result) == [], "no FOMC calendar for 2029 — a count of 0 is fabricated"
        assert cid not in result.pending, "an absent calendar will not fix itself by waiting"
        # Asserted on the refusal's own line, not on `_fomc_meeting_for`'s
        # calendar-lapsed warning: that one is stamped once per process per year
        # (`_FOMC_WARNED_YEARS`), so under xdist it may already have fired.
        assert any("NO FOMC meetings on record" in r.getMessage() for r in caplog.records), (
            "refusing an absent calendar must say so"
        )

    def test_a_horizon_BEFORE_the_years_first_meeting_still_settles_zero(
        self, build, monkeypatch, caplog
    ):
        """An empty FILTERED list is not an absent calendar.

        The first version of the guard above tested `if not meetings:` — the
        horizon-FILTERED list — which is also empty for a POPULATED year whose
        first meeting falls after the horizon. `KXRATECUTCOUNT-26JAN15-T1` is
        exactly that: 2026 is in `_FOMC_MEETINGS` and its first meeting is Jan 28,
        so no meeting is on/before Jan 15 and the count is provably ZERO — the
        calendar's own presence is the evidence, and no macro data is even needed.

        The guard refused it instead, and deterministically: three misses, then
        dead-lettered, re-dead-lettered after every restart, never settled. Round 3
        caught it (Gemini, Grok, DeepSeek, GLM, Kimi, Mistral) — the mirror image,
        in the fail-safe direction, of the bug this PR exists to fix. The predicate
        is now on the YEAR MAP.
        """
        _pin_today(monkeypatch, 2026, 2, 1)  # the Jan-15 horizon has passed
        cid = "KXRATECUTCOUNT-26JAN15-T1"
        settle, _ = build(self.ROWS_LAGGING_AT_DEC)
        with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
            result = settle({cid})
        assert list(result) == [(cid, False, 0.0)], (
            "zero cuts by Jan 15 is a real answer from a real calendar, not a refusal"
        )
        assert not any("NO FOMC meetings on record" in r.getMessage() for r in caplog.records), (
            "a populated year must not be reported as an absent calendar"
        )


class TestATransientStoreFailureIsNotAContractFact:
    """A macro-load failure must not dead-letter the rows it could not read.

    Round 2 (Grok HIGH, Kimi HIGH-blocking, GLM MEDIUM): the load-failure branch
    returned the batch accumulated SO FAR, so every id the settler had not yet
    reached was in neither the list nor ``pending`` — a miss. At
    ``_FORECAST_DEAD_LETTER_MISSES = 3`` and the economics daemon's 60s poll,
    three consecutive minutes of parquet trouble (a deploy replacing the file, an
    ingest lock, a disk hiccup) dead-lettered all 45 September rows until someone
    restarted the daemon. That is round 1's exact outcome — "never settled until
    restart" — through a side door, triggered by a routine event.

    A store that cannot be read is a fact about the STORE, not about any
    contract, so no contract may be judged on it.
    """

    def test_a_load_failure_reports_pending_never_a_miss(self, build, caplog):
        settle, store = build([("2026-07-28", 3.63), ("2026-07-30", 3.88)])
        store.break_ingest(OSError("parquet is being replaced"))
        with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
            result = settle(PARTITION)
        assert list(result) == [], "nothing may settle from a store that did not load"
        assert result.pending == PARTITION, (
            "every id the settler was asked about must be PENDING while the store is "
            "unreadable — anything else is a miss, and three misses dead-letter the row"
        )
        assert any("macro load failed" in r.getMessage() for r in caplog.records)

    def test_it_settles_normally_once_the_store_comes_back(self, build):
        settle, store = build([("2026-07-28", 3.63), ("2026-07-30", 3.88)])
        store.break_ingest(OSError("parquet is being replaced"))
        assert settle({H25}).pending == {H25}
        store.break_ingest(None)
        assert settle({H25}) == [(H25, True, 25.0)]

    @pytest.mark.parametrize(
        ("cid", "today"),
        [
            pytest.param(H0, (2026, 8, 20), id="KXFEDDECISION"),
            pytest.param("KXRATECUTCOUNT-26DEC31-T3", (2027, 1, 5), id="KXRATECUTCOUNT"),
            pytest.param("KXCPI-26JUL-T0.3", (2026, 8, 20), id="KXCPI"),
        ],
    )
    def test_every_load_site_reports_pending(self, build, monkeypatch, cid, today):
        """The fold changed THREE `provider.load()` sites — the KXFEDDECISION
        branch, the KXRATECUTCOUNT branch and the CPI/PAYROLLS branch. Round 3
        (Kimi) noted the store-failure tests drove only the first, so reverting
        any ONE of the other two to the old partial-batch return would survive.
        Each contract family reaches its own load site here.
        """
        _pin_today(monkeypatch, *today)
        settle, store = build([("2026-07-28", 3.63), ("2026-07-30", 3.88)])
        store.break_ingest(OSError("parquet is being replaced"))
        result = settle({cid})
        assert list(result) == []
        assert cid in result.pending, (
            f"the load site reached by {cid} still returns a partial batch — that id "
            "is a miss, and three misses dead-letter it until a daemon restart"
        )


class TestCalendarGatesReportPending:
    """The other 'not yet' gates in the same settler — a release date not reached,
    a series that has not been ingested for the month — were already refusing
    correctly; they just never told the sweep, which dead-lettered them."""

    def test_cpi_before_its_release_date_is_pending(self, build, monkeypatch):
        _pin_today(monkeypatch, 2026, 8, 1)  # July CPI releases 2026-08-13
        settle, _ = build([])
        cid = "KXCPI-26JUL-T0.3"
        result = settle({cid})
        assert result == [] and cid in result.pending

    def test_cpi_after_release_but_before_ingest_is_pending(self, monkeypatch):
        _pin_today(monkeypatch, 2026, 8, 20)
        df = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2026-05-01", "2026-06-01"], utc=True),
                "value": [320.0, 321.0],
            }
        )
        monkeypatch.setattr(MacroDataProvider, "load", lambda self: {"CPIAUCSL": df})
        settle = factory._make_economics_fred_reader()
        cid = "KXCPI-26JUL-T0.3"
        result = settle({cid})
        assert result == [] and cid in result.pending

    def test_an_unparseable_id_is_neither_settled_nor_pending(self, build):
        settle, _ = build([("2026-07-28", 3.63), ("2026-07-30", 3.63)])
        result = settle({"KXRATECUTCOUNT-26DEC31"})  # strike-less: unresolvable forever
        assert result == [] and result.pending == frozenset()


class TestComposedSettlerUnionsPending:
    def test_pending_ids_survive_composition_and_plain_lists_contribute_none(self):
        first = lambda ids: [("A", True)]  # noqa: E731 — a legacy plain-list settler
        second = lambda ids: SettlementBatch([("B", False, 1.0)], pending={"C"})  # noqa: E731
        composed = factory._compose_settlers([first, second])
        out = composed({"A", "B", "C"})
        assert list(out) == [("A", True), ("B", False, 1.0)]
        assert out.pending == frozenset({"C"})
