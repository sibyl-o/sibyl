"""FRED observation and legacy rate-cut-count proxy regressions.

KXFEDDECISION now requires an original FOMC statement; its outcome and retry
regressions live in test_economics_official_settlement.py. These tests preserve
lag, gap, UTC observation-label and quantization checks for _read_fed_decision,
which remains the explicitly limited KXRATECUTCOUNT proxy reader.
"""

from __future__ import annotations

import datetime as dt
import logging

import pandas as pd
import pytest

from sibyl.cli import factory
from sibyl.domains.economics.data.official_releases import OfficialReleaseProvider
from sibyl.domains.shared.macro_provider import MacroDataProvider
from sibyl.execution.live_trader import SettlementBatch


@pytest.fixture(autouse=True)
def no_official_release(monkeypatch):
    monkeypatch.setattr(OfficialReleaseProvider, "cpi", lambda *args: None)
    monkeypatch.setattr(OfficialReleaseProvider, "fed", lambda *args: None)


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
        return factory._make_economics_settler(), store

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


class TestLegacyEffectiveRateReader:
    @pytest.mark.parametrize(
        "rows,status,delta",
        [
            ([("2026-07-24", 3.63), ("2026-07-26", 3.63)], "pending", None),
            ([("2026-07-26", 3.63), ("2026-07-29", 3.63)], "pending", None),
            ([("2026-07-28", 3.63), ("2026-07-30", 3.63)], "resolved", 0),
            ([("2026-07-28", 3.63), ("2026-07-30", 3.38)], "resolved", -25),
            ([("2026-07-28", 3.63), ("2026-07-30", 3.63), ("2026-08-20", 3.88)], "resolved", 0),
            ([("2026-07-28", 3.63), ("2026-08-20", 3.88)], "unresolvable", None),
            ([("2026-07-28", 3.63), ("2026-07-29", 3.88), ("2026-07-30", 3.88)], "resolved", 25),
            ([("2026-07-30", 3.88)], "unresolvable", None),
            ([("2026-06-01", 3.63), ("2026-07-30", 3.63)], "unresolvable", None),
        ],
    )
    def test_lag_and_gaps_are_not_policy_observations(self, rows, status, delta):
        actual = factory._read_fed_decision(_series(rows), MEETING_JUL)
        assert actual[:2] == (status, delta)

    def test_late_arrival_is_read_without_changing_its_reference_day(self):
        store = _Store([("2026-07-28", 3.63)])
        assert factory._read_fed_decision(store.macro(), MEETING_JUL)[0] == "pending"
        store.arrive(("2026-07-30", 3.88))
        assert factory._read_fed_decision(store.macro(), MEETING_JUL)[:2] == ("resolved", 25)

    @pytest.mark.parametrize(
        "post_date,status",
        [
            ("2026-07-30", "resolved"),
            ("2026-07-31", "resolved"),
            ("2026-08-02", "resolved"),
            ("2026-08-03", "unresolvable"),
        ],
    )
    def test_post_gap_bound_is_three_days(self, post_date, status):
        assert (
            factory._read_fed_decision(
                _series([("2026-07-28", 3.63), (post_date, 3.88)]), MEETING_JUL
            )[0]
            == status
        )

    @pytest.mark.parametrize(
        "pre,post,delta",
        [
            (3.62, 3.63, 0),
            (3.63, 3.62, 0),
            (3.63, 3.63, 0),
            (3.63, 3.87, 25),
            (3.63, 3.88, 25),
            (3.62, 3.88, 25),
            (3.63, 3.38, -25),
            (3.63, 3.37, -25),
            (3.63, 4.13, 50),
            (3.63, 3.12, -50),
        ],
    )
    def test_delta_quantization_preserves_the_legacy_count_proxy(self, pre, post, delta):
        assert factory._read_fed_decision(
            _series([("2026-07-28", pre), ("2026-07-30", post)]), MEETING_JUL
        )[:2] == ("resolved", delta)

    @pytest.mark.parametrize(
        "post,zone,status",
        [
            ("2026-08-02 00:30", "America/New_York", "resolved"),
            ("2026-08-02 23:30", "America/New_York", "unresolvable"),
            ("2026-08-03 03:30", "UTC", "unresolvable"),
            ("2026-08-02 22:00", None, "resolved"),
        ],
    )
    def test_observation_label_uses_ingest_utc_basis(self, post, zone, status):
        stamps = pd.to_datetime(["2026-07-27 12:00", post])
        if zone:
            stamps = stamps.tz_localize(zone)
        macro = {"DFF": pd.DataFrame({"timestamp": stamps, "value": [3.63, 3.88]})}
        assert factory._read_fed_decision(macro, MEETING_JUL)[0] == status

    def test_pre_observation_is_also_converted_to_utc(self):
        stamps = pd.to_datetime(["2026-07-21 23:30", "2026-07-30 12:00"]).tz_localize(
            "America/New_York"
        )
        macro = {"DFF": pd.DataFrame({"timestamp": stamps, "value": [3.63, 3.88]})}
        assert factory._read_fed_decision(macro, MEETING_JUL)[:2] == ("resolved", 25)


class TestRateCutCountUsesTheSameGate:
    """KXRATECUTCOUNT had the identical defect and was untouched by the first
    version of this PR (Gemini, Grok, GLM): ``latest_value`` at meeting-1 and
    meeting+2, both the same pre-decision row, so every cut count was computed
    from data that could not show a cut. Every meeting inside the horizon is now
    read by the legacy effective-day proxy helper, waited for. Target-range
    decisions use official statements in a separate test module.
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
        settle, store = build([])
        store.break_ingest(OSError("parquet is being replaced"))
        ids = {f"KXRATECUTCOUNT-26JAN15-T{n}" for n in (1, 2, 3)}
        with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
            result = settle(ids)
        assert result == [] and result.pending == ids
        assert any("macro load failed" in r.getMessage() for r in caplog.records)

    def test_it_settles_normally_once_the_store_comes_back(self, build):
        settle, store = build([])
        cid = "KXRATECUTCOUNT-26JAN15-T1"
        store.break_ingest(OSError("parquet is being replaced"))
        assert settle({cid}).pending == {cid}
        store.break_ingest(None)
        assert settle({cid}) == [(cid, False, 0.0)]

    @pytest.mark.parametrize(
        "cid", ["KXRATECUTCOUNT-26JAN15-T1", "KXPAYROLLS-26JUL-T150000", "KXGDP-26Q1-T2"]
    )
    def test_every_remaining_macro_load_site_reports_pending(self, build, cid):
        settle, store = build([])
        store.break_ingest(OSError("parquet is being replaced"))
        result = settle({cid})
        assert result == [] and cid in result.pending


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
        settle = factory._make_economics_settler()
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
