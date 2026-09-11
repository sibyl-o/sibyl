"""The daily-loss budget must not renew in the middle of a trading session.

`KillSwitch.daily_pnl_pct` is measured against `_day_start_equity_cents`, and that
baseline is re-anchored whenever `datetime.now(UTC).strftime("%Y-%m-%d")` changes.
00:00 UTC is 20:00 America/New_York in EDT and 19:00 in EST — the middle of every
US evening slate these books trade.

So an Eastern trading day carries TWO independent loss budgets. A book can lose
just under its limit before 20:00 ET, have the baseline re-anchored to the reduced
equity, and lose the same fraction again of the smaller base before anything
trips. Nothing errors, nothing warns, and the limit the operator configured is not
the limit that binds.

Verified on the live host: `sibyl-paper-killswitch-reset.timer` — which calls
`rebase_for_paper_reset` and CLEARS a triggered halt — next fires
Tue 2026-09-08 20:06 EDT. A book halted at 19:00 ET for breaching its daily loss
is automatically un-halted six minutes past eight and resumes into the same slate.

This file pins the ARITHMETIC of that harm. It is written before the fix and is
deliberately independent of which boundary is chosen, because the property that
matters is not "the day is Eastern" — it is "one session, one budget". A fix that
moves the boundary without closing the double-budget hole would still fail here.

Direction: this is a silencing defect. A limit that does not bind is
indistinguishable from a limit that was never breached.
"""

from __future__ import annotations

import datetime as dt
import json
from zoneinfo import ZoneInfo

import pytest

ET = ZoneInfo("America/New_York")
UTC = dt.UTC


def _pnl_pct(current: int, baseline: int) -> float:
    """`KillSwitch.daily_pnl_pct`, transcribed."""
    return 0.0 if baseline == 0 else (current - baseline) / baseline


class TestTheUtcBoundaryFallsMidSession:
    """Established first, because the harm follows from where the line sits."""

    @pytest.mark.parametrize(
        ("day", "expected_et_hour"),
        [(dt.date(2026, 7, 15), 20), (dt.date(2026, 1, 15), 19)],
    )
    def test_utc_midnight_is_evening_in_new_york(self, day, expected_et_hour):
        utc_midnight = dt.datetime.combine(day, dt.time(0, 0), tzinfo=UTC)
        assert utc_midnight.astimezone(ET).hour == expected_et_hour

    def test_that_is_inside_a_us_evening_slate(self):
        """Kalshi's NFL/MLB/NHL evening games start roughly 19:00-22:00 ET, so the
        boundary lands between first pitch and the final whistle rather than
        between sessions."""
        boundary = dt.datetime(2026, 7, 16, 0, 0, tzinfo=UTC).astimezone(ET)
        assert dt.time(19, 0) <= boundary.time() <= dt.time(23, 0)


class TestOneSessionMustBeOneBudget:
    """The arithmetic of the double budget, independent of the chosen boundary."""

    LIMIT = 0.05  # deploy/config.prod.toml, a FRACTION not a percent

    def test_a_single_budget_binds_where_it_should(self):
        start = 1_000_000
        assert _pnl_pct(start - 49_000, start) > -self.LIMIT  # 4.9% — no trip
        assert _pnl_pct(start - 50_000, start) <= -self.LIMIT  # 5.0% — trips

    def test_re_anchoring_mid_session_nearly_doubles_the_loss_that_binds(self):
        """The measured harm. Lose just under the limit, get re-anchored, lose just
        under it again — and the limit never binds."""
        start = 1_000_000
        after_first = start - 49_000
        assert _pnl_pct(after_first, start) > -self.LIMIT, "first leg must not trip"

        rebaselined = after_first  # what the UTC day-roll does at 20:00 ET
        after_second = rebaselined - int(rebaselined * 0.049)
        assert _pnl_pct(after_second, rebaselined) > -self.LIMIT, "second leg must not trip"

        total = (after_second - start) / start
        assert total < -0.09, (
            f"lost {abs(total):.2%} of opening equity inside one Eastern day under a "
            f"{self.LIMIT:.0%} limit, with no trip"
        )
        # The figure, pinned: 1 - 0.951^2 = 9.56%. The PR body and a code comment
        # both said 9.65% (panel review, round 2 — four legs); that number would
        # need a 5.0% first leg, which trips. The prose was wrong, the test was not.
        assert round(total, 4) == -0.0956

    def test_the_same_loss_in_one_budget_would_have_tripped(self):
        """The comparison that makes it a defect rather than a quirk: identical
        equity path, one baseline, trips immediately."""
        start = 1_000_000
        end = start - 95_600  # the two-leg total above
        assert _pnl_pct(end, start) <= -self.LIMIT


class TestTheBudgetMustFollowOneSessionsClock:
    """What any correct fix has to satisfy. Deliberately expressed as a property of
    the boundary rather than as an assertion that it is Eastern, so it still holds
    if a per-venue basis is chosen instead of a single global one."""

    def _boundary_hour_et(self, zone: ZoneInfo) -> int:
        """The local hour in New York at which a day keyed on `zone` rolls."""
        midnight = dt.datetime(2026, 7, 16, 0, 0, tzinfo=zone)
        return midnight.astimezone(ET).hour

    def test_the_boundary_must_not_land_inside_the_evening_slate(self):
        assert self._boundary_hour_et(ET) == 0, "an ET-keyed day rolls at ET midnight"
        assert self._boundary_hour_et(UTC) == 20, (
            "a UTC-keyed day rolls at 20:00 ET — this is the defect, kept here as the "
            "counter-example the fix must move away from"
        )

    def test_an_et_boundary_gives_one_budget_per_slate(self):
        """Both legs of the losing path above fall on the same Eastern day, so an
        Eastern-keyed budget sees them as one."""
        first = dt.datetime(2026, 7, 15, 19, 0, tzinfo=ET)
        second = dt.datetime(2026, 7, 15, 22, 0, tzinfo=ET)
        assert first.date() == second.date()
        assert first.astimezone(UTC).date() != second.astimezone(UTC).date(), (
            "the same slate spans two UTC days — which is exactly the split"
        )


# ---------------------------------------------------------------------------
# The fix, driven through the real objects.
# ---------------------------------------------------------------------------

from sibyl.civil import Basis, civil_day  # noqa: E402
from sibyl.risk.kill_switch import _DOMAIN_BASIS, KillSwitch  # noqa: E402


def _ks(domain: str, equity: int = 1_000_000, limit: float = 0.05) -> KillSwitch:
    from sibyl.risk.kill_switch import KillSwitchConfig

    return KillSwitch(
        initial_equity_cents=equity,
        config=KillSwitchConfig(max_daily_loss_pct=limit),
        domain=domain,
    )


class TestEachBookGetsItsOwnDay:
    """A single global Eastern rule was rejected on review: it moves the straddle
    to 00:00 ET for the futures book, whose session runs overnight. Same defect,
    different clock, in a book that is running."""

    def test_one_instant_gives_three_different_days(self):
        instant = dt.datetime(2026, 9, 9, 0, 30, tzinfo=UTC)  # 20:30 ET Sep 8
        from sibyl.civil import civil_day

        assert civil_day(instant, Basis.KALSHI_ET) == dt.date(2026, 9, 8)
        assert civil_day(instant, Basis.VENUE_UTC) == dt.date(2026, 9, 9)

    def test_every_live_book_has_a_declared_basis(self):
        for dom in ("nfl", "mlb", "nhl", "economics", "weather", "equities", "futures"):
            assert dom in _DOMAIN_BASIS, f"{dom} has no daily-loss day"

    def test_futures_is_not_on_the_eastern_day(self):
        """The reason (a) was rejected, pinned."""
        assert _DOMAIN_BASIS["futures"] is Basis.CME_TRADE_DATE
        assert _DOMAIN_BASIS["futures"] is not _DOMAIN_BASIS["nfl"]

    def test_every_book_is_seated_on_the_calendar_its_venue_settles_on(self):
        """Every VALUE, as a literal — not read back from the table.

        Panel review, round 2: four legs independently found that the two tests
        above pin `futures`, `nfl` and `crypto` only, and the tests that drive
        `main()` compute their expectation from `_DOMAIN_BASIS` itself. So
        `"weather": Basis.VENUE_UTC` — or `equities` on `INTERNAL_UTC` — was a
        one-token change that stayed green while seating a live book back on the
        UTC day this PR exists to leave. That is the original incident, as a test
        gap. The expected values are written out by hand from the venue table in
        the PR body and must never be derived from the code under test.
        """
        assert _DOMAIN_BASIS == {
            "nfl": Basis.KALSHI_ET,
            "mlb": Basis.KALSHI_ET,
            "nhl": Basis.KALSHI_ET,
            "economics": Basis.KALSHI_ET,
            "weather": Basis.KALSHI_ET,
            "equities": Basis.NYSE_SESSION,
            "futures": Basis.CME_TRADE_DATE,
            "crypto": Basis.VENUE_UTC,
        }

    def test_an_undeclared_domain_is_refused_not_defaulted(self):
        with pytest.raises(ValueError, match="no daily-loss day basis"):
            KillSwitch(initial_equity_cents=1_000, domain="bonds")

    def test_a_switch_with_neither_domain_nor_basis_says_so_loudly(self, caplog):
        """The constructor comment promised "loudly" and the branch had no log
        (panel review, round 2 — Kimi). OCaml announces the fallback at startup
        via eprintf; Python was silent, and UTC is the calendar this defect
        lived on."""
        import logging

        with caplog.at_level(logging.WARNING, logger="sibyl.risk.kill_switch"):
            ks = KillSwitch(initial_equity_cents=1_000)
        assert ks._basis is Basis.INTERNAL_UTC
        said = [r.getMessage() for r in caplog.records if "INTERNAL_UTC" in r.getMessage()]
        assert said, "a switch seated on UTC by default must say so"
        assert "20:00" in said[0], "and say what that costs: the budget rolls at 20:00 ET"

    def test_and_a_switch_given_a_calendar_does_not_warn(self, caplog):
        import logging

        with caplog.at_level(logging.WARNING, logger="sibyl.risk.kill_switch"):
            KillSwitch(initial_equity_cents=1_000, domain="nfl")
            KillSwitch(initial_equity_cents=1_000, basis=Basis.INTERNAL_UTC)
        assert not [r for r in caplog.records if "INTERNAL_UTC" in r.getMessage()], (
            "a declared calendar — even a declared UTC — is not the silent default"
        )

    def test_the_day_key_carries_its_basis(self):
        assert _ks("nfl")._day_key().endswith("@KALSHI_ET")
        assert _ks("crypto")._day_key().endswith("@VENUE_UTC")

    # 20:30 EDT on Tuesday the 8th. UTC has rolled to the 9th; Eastern has not;
    # the CME trade date rolled at 17:00 CT and is already the 9th.
    EVENING = dt.datetime(2026, 9, 9, 0, 30, tzinfo=UTC)

    @pytest.mark.parametrize(
        ("domain", "expected"),
        [
            ("nfl", "2026-09-08@KALSHI_ET"),
            ("mlb", "2026-09-08@KALSHI_ET"),
            ("economics", "2026-09-08@KALSHI_ET"),
            ("equities", "2026-09-08@NYSE_SESSION"),
            ("futures", "2026-09-09@CME_TRADE_DATE"),
            ("crypto", "2026-09-09@VENUE_UTC"),
        ],
    )
    def test_the_day_key_is_the_books_day_not_the_utc_date(self, domain, expected):
        """The seam `_day_key(now=...)` was built for exactly this and no test used
        it (panel review, round 2 — Kimi). Every other assertion on a key's DATE
        reads the real clock, so `civil_day(now, basis)` → `now.date()` inside
        `_day_key` — the original defect wearing a truthful-looking tag — stayed
        green for the ~18 hours a day the UTC and Eastern dates agree. This is
        the direct port of OCaml's `test_day_key_carries_the_basis`."""
        assert _ks(domain)._day_key(now=self.EVENING) == expected

    def test_a_declared_utc_key_on_the_same_instant(self):
        ks = KillSwitch(initial_equity_cents=1_000, basis=Basis.INTERNAL_UTC)
        assert ks._day_key(now=self.EVENING) == "2026-09-09@INTERNAL_UTC"

    # Sunday 17:30 CDT — half an hour after the CME open, so the trade date is
    # already Monday's while every other calendar is still on Sunday.
    CME_OPEN = dt.datetime(2026, 9, 6, 22, 30, tzinfo=UTC)

    def test_the_futures_key_is_the_TRADE_DATE_not_the_utc_date(self):
        """`EVENING` does not separate CME from UTC, and it was the only instant.

        Panel review, round 3 (DeepSeek): at `2026-09-09T00:30Z` the CME trade
        date and the UTC date are BOTH `2026-09-09`, so the `futures` row of the
        parametrize above cannot tell them apart. A `_day_key` that computed the
        futures day on `INTERNAL_UTC` while still tagging it `@CME_TRADE_DATE`
        passed every test in this file — the futures book rolling its daily-loss
        budget at UTC midnight instead of 17:00 CT, wearing a truthful-looking
        tag. This instant separates them: the trade date is the 7th, everything
        else is the 6th.
        """
        assert _ks("futures")._day_key(now=self.CME_OPEN) == "2026-09-07@CME_TRADE_DATE"
        assert _ks("crypto")._day_key(now=self.CME_OPEN) == "2026-09-06@VENUE_UTC"
        assert _ks("nfl")._day_key(now=self.CME_OPEN) == "2026-09-06@KALSHI_ET"

    def test_the_production_branch_reads_the_clock_in_UTC(self, monkeypatch):
        """`now=None` is the branch production takes, and it is the one the new
        tests stopped driving.

        Panel review, round 3 (Grok) predicted that `datetime.now(UTC)` ->
        `datetime.now()` in the default arm would survive and seat a `VENUE_UTC`
        book on the host's Eastern date. Executed: it does NOT survive, and not
        for the reason the prediction gave. `civil_day` refuses a naive instant
        outright (`civil.py:131`, "the day it belongs to is unknowable"), so the
        mutation raises `ValueError` inside `KillSwitch.__init__` — every book
        fails to start, loudly, rather than running on the wrong calendar. The
        guard is one module down from the mutation and is the thing that closes
        it; `DTZ` is NOT in this repo's ruff select list, so ruff would not have.

        What remains worth pinning is the branch itself: every OTHER
        discriminating `_day_key` assertion goes through the injected seam, so
        nothing executed `now=None` at an instant where the answer could be
        wrong. The module's `datetime` is replaced with a stub that answers
        `now(UTC)` and `now()` DIFFERENTLY, the way a real Eastern host does, so
        this test is deterministic rather than a four-hours-a-day lottery.
        """
        real = dt.datetime

        class _EasternHostClock(real):  # type: ignore[misc]
            @classmethod
            def now(cls, tz=None):  # type: ignore[override]
                aware = real(2026, 9, 9, 0, 30, tzinfo=UTC)
                return aware if tz is not None else aware.astimezone(ET).replace(tzinfo=None)

        monkeypatch.setattr("sibyl.risk.kill_switch.datetime", _EasternHostClock)
        assert _ks("crypto")._day_key() == "2026-09-09@VENUE_UTC"
        assert _ks("nfl")._day_key() == "2026-09-08@KALSHI_ET"


class TestTheDeployCannotReAnchorMidSession:
    """The migration hazard, and it is live because `current_day` IS persisted —
    `snapshot_state` writes it into the PnL checkpoint and `cli/factory.py` restores
    it. Between 20:00 and 24:00 Eastern the string "2026-09-08" is a valid day under
    both the old UTC rule and the new Eastern one, and it means different days."""

    def test_a_legacy_untagged_key_does_not_trigger_a_roll(self):
        ks = _ks("nfl")
        ks.update_equity(950_000)  # down 5% of day-start... just at the limit
        before = ks._day_start_equity_cents
        ks.restore_state({"current_day": "2026-09-09", "day_start_equity_cents": before})
        assert ks._current_day.endswith("@KALSHI_ET"), "must adopt today's tagged key"
        assert ks._day_start_equity_cents == before, (
            "restoring a UTC-basis day must NOT re-anchor the budget — that is the "
            "deploy handing a losing book a fresh budget mid-slate"
        )

    def test_a_matching_tagged_key_is_adopted_verbatim(self):
        ks = _ks("nfl")
        key = ks._day_key()
        ks.restore_state({"current_day": key})
        assert ks._current_day == key

    def test_a_key_tagged_with_a_DIFFERENT_basis_is_discarded(self):
        """The gap panel review found. Every other test here uses an UNTAGGED key
        or a matching one, so the check could be weakened from
        `endswith(f"@{basis.name}")` to `"@" in restored` and stay green — while a
        book whose calendar was re-declared would adopt the old calendar's key,
        read a day roll on the next update, and re-anchor mid-session. That is the
        same defect as the untagged case, one config change later."""
        ks = _ks("nfl")
        today = civil_day(dt.datetime.now(dt.UTC), Basis.KALSHI_ET).isoformat()
        ks.restore_state({"current_day": f"{today}@VENUE_UTC", "day_start_equity_cents": 1_000_000})
        assert ks._current_day == f"{today}@KALSHI_ET", (
            "a key from another calendar must be replaced by this book's own"
        )
        assert ks._day_start_equity_cents == 1_000_000

    def test_and_the_next_update_does_not_roll_after_that_discard(self):
        """The consumer-level half. Asserting the field is not enough — what
        matters is that update_equity does not then take the day-roll branch."""
        ks = _ks("nfl", equity=1_000_000)
        today = civil_day(dt.datetime.now(dt.UTC), Basis.KALSHI_ET).isoformat()
        ks.restore_state({"current_day": f"{today}@VENUE_UTC", "day_start_equity_cents": 1_000_000})
        ks.update_equity(990_000)
        assert ks._day_start_equity_cents == 1_000_000, "the budget was re-anchored"

    def test_a_tagged_key_with_no_usable_date_is_discarded(self):
        """`"@KALSHI_ET"` and `"1xxx@KALSHI_ET"` carry the right tag and no date. A
        suffix check accepts both; the next comparison then reads a day roll."""
        for bad in ("@KALSHI_ET", "1xxx@KALSHI_ET", "2026-13-45@KALSHI_ET"):
            ks = _ks("nfl")
            ks.restore_state({"current_day": bad, "day_start_equity_cents": 1_000_000})
            assert ks._current_day != bad, f"{bad!r} was adopted as a day key"
            assert ks._current_day.endswith("@KALSHI_ET")


class TestTheHaltHoldsUntilTheBooksOwnDayRolls:
    """The coupling test. It fails if the boundary is right and the un-trip timer
    is not — which is exactly the state the old 00:05 UTC schedule produced."""

    def _reset_would_fire(self, stored: str, now: dt.datetime, domain: str) -> bool:
        import sys
        from pathlib import Path

        sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
        from paper_killswitch_daily_reset import _day_has_rolled

        from sibyl.civil import civil_day

        basis = _DOMAIN_BASIS[domain]
        return _day_has_rolled(stored, f"{civil_day(now, basis).isoformat()}@{basis.name}", domain)

    def test_the_old_timer_instant_does_not_clear_an_evening_halt(self):
        """20:06 EDT — the schedule's verified firing time on the host. The book
        halted at 19:00 ET on the same Eastern day, so the halt must hold."""
        halted_on = f"{dt.date(2026, 9, 8).isoformat()}@KALSHI_ET"
        at_2006_et = dt.datetime(2026, 9, 8, 20, 6, tzinfo=ET)
        assert not self._reset_would_fire(halted_on, at_2006_et, "nfl"), (
            "the reset fired inside the Eastern day the halt was recorded on — the "
            "book resumes into the same evening slate with a fresh budget"
        )

    def test_it_still_does_not_clear_at_2359_et(self):
        halted_on = f"{dt.date(2026, 9, 8).isoformat()}@KALSHI_ET"
        assert not self._reset_would_fire(
            halted_on, dt.datetime(2026, 9, 8, 23, 59, tzinfo=ET), "nfl"
        )

    def test_it_DOES_clear_once_the_eastern_day_rolls(self):
        """The gate must not be a permanent latch — the budget renews next day."""
        halted_on = f"{dt.date(2026, 9, 8).isoformat()}@KALSHI_ET"
        assert self._reset_would_fire(halted_on, dt.datetime(2026, 9, 9, 0, 5, tzinfo=ET), "nfl")

    def test_the_futures_book_clears_on_ITS_day_not_eastern_midnight(self):
        """00:05 ET is inside the CME trade date that opened at 17:00 CT, so a
        futures halt must still hold there."""
        halted_on = f"{dt.date(2026, 9, 9).isoformat()}@CME_TRADE_DATE"
        assert not self._reset_would_fire(
            halted_on, dt.datetime(2026, 9, 9, 0, 5, tzinfo=ET), "futures"
        )

    def test_a_legacy_untagged_key_does_NOT_clear_a_halt(self):
        """Migration day. An untagged key sorts BEFORE a tagged one for the same
        date, so a raw string compare reads it as 'yesterday' and clears a live
        halt as a side effect of the deploy. It must not."""
        at_noon = dt.datetime(2026, 9, 8, 12, 0, tzinfo=ET)
        assert not self._reset_would_fire("2026-09-08", at_noon, "nfl")

    def test_a_key_from_a_DIFFERENT_basis_does_not_clear_a_halt(self):
        """Clearing a halt from a day computed on somebody else's clock is the
        defect being fixed, not a recovery from it."""
        at_noon = dt.datetime(2026, 9, 9, 12, 0, tzinfo=ET)
        assert not self._reset_would_fire("2026-09-08@VENUE_UTC", at_noon, "nfl")

    def test_an_empty_key_never_clears(self):
        assert not self._reset_would_fire("", dt.datetime(2026, 9, 9, 12, 0, tzinfo=ET), "nfl")


class TestTheRebaseCannotSeatAnUninterpretableDay:
    """``rebase_for_paper_reset`` writes ``current_day`` directly, so it is the
    one path that can seat a key the book cannot read.

    The parameter was ``today_utc``. Renaming it to ``basis_day`` makes a caller
    that still computes a UTC day die with a ``TypeError`` instead of silently
    re-anchoring the budget on the wrong clock — but a renamed keyword only stops
    a caller that did not change. One that changed the NAME and kept passing a
    bare date would sail through, and the damage is identical: the next
    ``update_equity`` compares its own tagged key against the bare one, reads a
    day roll, and re-anchors the loss budget to whatever the balance happens to
    be at that moment.

    So the value is checked, not just the keyword. This is an operator-invoked
    reset path, not a hot path, and the failure it prevents is silent.
    """

    def test_a_key_on_this_books_basis_is_accepted(self):
        ks = _ks("nfl")
        ks.rebase_for_paper_reset(900_000, basis_day="2026-05-15@KALSHI_ET")
        assert ks.snapshot_state()["current_day"] == "2026-05-15@KALSHI_ET"

    def test_a_bare_date_is_refused(self):
        ks = _ks("nfl")
        with pytest.raises(ValueError, match="basis"):
            ks.rebase_for_paper_reset(900_000, basis_day="2026-05-15")

    def test_a_key_from_another_basis_is_refused(self):
        ks = _ks("nfl")
        with pytest.raises(ValueError, match="basis"):
            ks.rebase_for_paper_reset(900_000, basis_day="2026-05-15@VENUE_UTC")

    def test_a_refused_rebase_leaves_the_switch_untouched(self):
        """A rebase that raises halfway would be worse than one that never ran:
        it clears the trip first and rebaselines equity after."""
        ks = _ks("nfl")
        ks.trigger("daily_loss")
        with pytest.raises(ValueError):
            ks.rebase_for_paper_reset(900_000, basis_day="2026-05-15")
        assert ks.is_triggered is True, "a rejected rebase must not clear the trip"

    def test_omitting_the_day_uses_this_books_own_key(self):
        """The default is not 'UTC today' any more — it is this book's day,
        tagged, which is the only value the next update_equity can compare.

        Bracketed by a read before and after, because the rebase reads its own
        clock: a day roll landing between the two would fail a correct
        implementation once a day, and a flaky test in this file is worse than no
        test — it teaches the next reader to re-run rather than to look."""
        before = civil_day(dt.datetime.now(dt.UTC), Basis.KALSHI_ET)
        ks = _ks("nfl")
        ks.rebase_for_paper_reset(900_000)
        after = civil_day(dt.datetime.now(dt.UTC), Basis.KALSHI_ET)
        stored = ks.snapshot_state()["current_day"]
        assert stored.endswith("@KALSHI_ET")
        assert stored in {f"{before.isoformat()}@KALSHI_ET", f"{after.isoformat()}@KALSHI_ET"}

    def test_the_default_rebase_does_not_strand_the_next_update(self):
        """The consumer check: after a default rebase, the very next equity
        update must see the SAME day and leave the anchor alone."""
        ks = _ks("nfl", equity=1_000_000)
        ks.rebase_for_paper_reset(1_000_000)
        anchor = ks.snapshot_state()["day_start_equity_cents"]
        ks.update_equity(990_000)
        assert ks.snapshot_state()["day_start_equity_cents"] == anchor


class TestTheResetScriptActuallyResets:
    """End-to-end through ``_reset_one``, because nothing else drove it.

    Every other test here checks a helper: ``_day_has_rolled`` decides whether to
    act, and ``rebase_for_paper_reset`` performs the act. Both were green while
    the script itself could not complete a single reset — it built its
    ``KillSwitch`` with no domain, so the switch ran on ``INTERNAL_UTC`` while the
    day key handed to it was tagged ``@KALSHI_ET``, and the new validation
    rejected it.

    The failure would have been silent. ``_reset_one`` wraps the rebase in a bare
    ``except Exception`` that logs a warning and continues, and its ``finally``
    restarts the trader regardless — so every paper book would have come back up
    still halted, every hour, with nothing but a journal line saying so.

    A gate whose only tests are unit tests of its parts is not tested.
    """

    @staticmethod
    def _tripped_checkpoint(path, *, tripped_on: str, equity: int = 1_000_000):
        from sibyl.monitoring.pnl_tracker import PnLTracker

        tracker = PnLTracker(initial_equity_cents=equity)
        tracker.save_checkpoint(
            path,
            kill_switch_state={
                "triggered": True,
                "trigger_reason": "daily_loss",
                "peak_equity_cents": equity,
                "current_equity_cents": equity,
                "day_start_equity_cents": equity,
                "current_day": tripped_on,
                "consecutive_errors": 0,
            },
            drawdown_state={},
            tracked_orders=None,
        )

    def _run(self, tmp_path, monkeypatch, domain, *, tripped_on, now):
        import importlib
        import sys
        from pathlib import Path

        # Self-contained on purpose. An earlier test in this file also puts
        # scripts/ on the path, and relying on that would make these pass or fail
        # depending on collection order — which is randomised here.
        scripts = str(Path(__file__).resolve().parents[3] / "scripts")
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        mod = importlib.import_module("paper_killswitch_daily_reset")
        monkeypatch.setattr(mod, "DATA_DIR", tmp_path)
        # systemctl does not exist on this host and subprocess.run raises
        # FileNotFoundError even with check=False, so stub it. It is stopping and
        # starting the trader around the write, which is not what is under test.
        monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: None)

        state_file = tmp_path / f"paper_{domain}_state.json"
        self._tripped_checkpoint(state_file, tripped_on=tripped_on)

        basis = _DOMAIN_BASIS[domain]
        basis_day = f"{civil_day(now, basis).isoformat()}@{basis.name}"
        mod._reset_one(domain, basis, basis_day)
        return json.loads(state_file.read_text()), basis_day

    def test_a_halt_from_a_previous_day_is_cleared(self, tmp_path, monkeypatch):
        raw, basis_day = self._run(
            tmp_path,
            monkeypatch,
            "nfl",
            tripped_on="2026-09-07@KALSHI_ET",
            now=dt.datetime(2026, 9, 8, 12, 0, tzinfo=UTC),
        )
        ks = raw["kill_switch"]
        assert ks["triggered"] is False, "the halt was not cleared"
        assert ks["current_day"] == basis_day
        assert ks["day_start_equity_cents"] == 1_000_000

    def test_a_halt_from_the_SAME_day_is_left_alone(self, tmp_path, monkeypatch):
        """The book is still inside the session it halted in. Clearing here is
        the original defect, not a fix for it."""
        raw, _ = self._run(
            tmp_path,
            monkeypatch,
            "nfl",
            tripped_on="2026-09-08@KALSHI_ET",
            now=dt.datetime(2026, 9, 9, 1, 0, tzinfo=UTC),  # 21:00 ET on the 8th
        )
        assert raw["kill_switch"]["triggered"] is True

    def test_the_futures_book_resets_on_its_own_calendar(self, tmp_path, monkeypatch):
        """Not Eastern. A CME trade date opens 17:00 CT the previous day, so this
        instant is already the 9th for that book while Eastern is still the 8th."""
        raw, basis_day = self._run(
            tmp_path,
            monkeypatch,
            "futures",
            tripped_on="2026-09-08@CME_TRADE_DATE",
            now=dt.datetime(2026, 9, 8, 23, 0, tzinfo=UTC),  # 18:00 CT on the 8th
        )
        assert basis_day == "2026-09-09@CME_TRADE_DATE"
        assert raw["kill_switch"]["triggered"] is False

    def test_a_legacy_untagged_checkpoint_is_left_alone(self, tmp_path, monkeypatch):
        """Migration day, driven all the way through. The bare key is not
        comparable, so the script must decline rather than clear a live halt."""
        raw, _ = self._run(
            tmp_path,
            monkeypatch,
            "nfl",
            tripped_on="2026-09-07",
            now=dt.datetime(2026, 9, 8, 12, 0, tzinfo=UTC),
        )
        assert raw["kill_switch"]["triggered"] is True


class TestAConfigCanDeclareTheBasisToo:
    """The four OCaml dx books declare ``risk.day_basis`` in TOML, and the same
    files load through Python's strict config schema — so the key has to exist on
    both sides or the strict loader rejects the file outright.

    Accepting it without reading it would be worse than rejecting it: an operator
    could set the calendar their book runs on, see the config load cleanly, and
    have the value do nothing. So the field is wired end to end, and the domain
    table stays the default for books that do not declare one.
    """

    def test_the_schema_accepts_it(self):
        from sibyl.config.schema import RiskConfig

        assert RiskConfig(day_basis="KALSHI_ET").day_basis == "KALSHI_ET"
        assert RiskConfig().day_basis is None, "not declaring one must stay legal"

    def test_the_shipped_dx_configs_load_under_strict(self):
        """The regression that caught this: adding day_basis to the TOML without
        adding it to the schema made every one of these files fail strict load."""
        from pathlib import Path

        from sibyl.config.loader import load_config

        root = Path(__file__).resolve().parents[3] / "configs"
        for name in (
            "paper_kalshi_dx.toml",
            "paper_alpaca_dx_full.toml",
            "paper_ibkr_dx.toml",
            "paper_crypto_dx.toml",
        ):
            cfg = load_config(root / name, strict=True)
            assert cfg.risk.day_basis, f"{name} declares no day_basis"
            assert Basis[cfg.risk.day_basis], f"{name} declares an unresolvable basis"

    def test_an_explicit_basis_overrides_the_domain_table(self):
        from sibyl.risk.risk_manager import RiskManager

        rm = RiskManager(bankroll_cents=1_000_000, domain="nfl", day_basis="VENUE_UTC")
        assert rm.kill_switch._basis is Basis.VENUE_UTC, (
            "an explicitly declared calendar must win over the domain default"
        )

    def test_without_one_the_domain_table_still_decides(self):
        from sibyl.risk.risk_manager import RiskManager

        rm = RiskManager(bankroll_cents=1_000_000, domain="nfl")
        assert rm.kill_switch._basis is Basis.KALSHI_ET

    def test_an_unknown_basis_name_is_refused(self):
        """Same contract as OCaml's of_name_exn: a typo stops the book rather
        than seating it on a default calendar, which looks completely healthy.

        `ValueError` specifically, naming the valid calendars. Round 1 folded the
        bare `KeyError` into that message; this test then accepted either, so a
        revert to the bare `KeyError` stayed green (panel review, round 2 —
        Grok, Kimi)."""
        from sibyl.risk.risk_manager import RiskManager

        with pytest.raises(ValueError, match="KALSHI_ET, NYSE_SESSION, CME_TRADE_DATE"):
            RiskManager(bankroll_cents=1_000_000, domain="nfl", day_basis="KALSHI_EST")

    def test_an_empty_basis_name_is_refused_not_treated_as_absent(self):
        """`day_basis = ""` is a real value to find in TOML. "Declared as nothing"
        is a config mistake, not a request for the domain default — OCaml's
        `of_name_exn ""` raises the same way, and that case had a test while the
        Python one did not."""
        from sibyl.risk.risk_manager import RiskManager

        with pytest.raises(ValueError, match="''"):
            RiskManager(bankroll_cents=1_000_000, domain="nfl", day_basis="")


class TestAStaleAnchorDoesNotSurviveTheMigration:
    """Discarding an uninterpretable day key must not strand the day-start anchor.

    Measured on gmk, 2026-09-08: `paper_futures_state.json` holds
    `triggered=false, current_day="2026-09-07"` — untagged, UTC-derived, a day old.
    `paper_mlb_state.json` holds a halted book in the same format.

    Replacing such a key with TODAY'S key is right while it might describe the
    session still running. It is wrong once a day has demonstrably passed: the book
    would measure a new day's budget against an old day's equity, and because the
    daily-loss check runs BEFORE the day reset, a book that lost money before going
    down trips on its first update. A false halt whose reason misdescribes its
    cause.

    The fix keeps the DATE and re-tags it with this book's basis, so the ordinary
    roll handles it exactly as it handles any past-dated key. No second
    re-anchoring mechanism, and the restored anchor is preserved until a real
    update rolls it — which is the contract `test_restore_day_start_equity` has
    always pinned.

    "Demonstrably" means two or more days back. An untagged key is UTC-derived, so
    the event it describes falls on this book's day D, D-1 or D+1; inside that
    window the conservative choice stands.
    """

    def _restored(self, stored: str, *, equity: int = 900_000, anchor: int = 1_000_000):
        ks = _ks("nfl", equity=1_000_000)
        ks.restore_state(
            {
                "triggered": False,
                "peak_equity_cents": 1_000_000,
                "current_equity_cents": equity,
                "day_start_equity_cents": anchor,
                "current_day": stored,
            }
        )
        return ks

    def _today(self) -> dt.date:
        return civil_day(dt.datetime.now(dt.UTC), Basis.KALSHI_ET)

    def test_an_untagged_key_two_days_old_keeps_its_date(self):
        """The measured production case. An UNTAGGED key has no '@', so a parser
        that requires one returns None for it and the staleness test never fires —
        which is precisely the migration this had to cover."""
        old = (self._today() - dt.timedelta(days=2)).isoformat()
        ks = self._restored(old)
        assert ks.snapshot_state()["current_day"] == f"{old}@KALSHI_ET", (
            "a demonstrably past date must be re-tagged, not replaced by today"
        )

    def test_and_the_ordinary_roll_then_re_anchors_it(self):
        """The point of re-tagging rather than re-anchoring: no new mechanism, the
        existing day-roll path does the work."""
        old = (self._today() - dt.timedelta(days=2)).isoformat()
        ks = self._restored(old, equity=990_000)
        assert ks.snapshot_state()["day_start_equity_cents"] == 1_000_000
        ks.update_equity(990_000)
        assert ks.snapshot_state()["day_start_equity_cents"] == 990_000
        assert ks.snapshot_state()["current_day"].endswith("@KALSHI_ET")

    def test_and_the_roll_happens_once_not_on_every_poll(self):
        """Panel round 2, Kimi re-run: delete `self._current_day = today` from the
        roll branch and this file stayed green (1008 passed in tests/unit/risk).
        The first update re-anchors either way; what no test asked is whether the
        SECOND one leaves the anchor alone. With the key never advancing,
        `today != self._current_day` holds on every poll, the budget re-anchors to
        the last reported balance, and "loss since day-start" degenerates to "loss
        since the last poll" — a limit that cannot bind, the worst state this
        switch has. The test above ends one call too early to see it.
        """
        old = (self._today() - dt.timedelta(days=2)).isoformat()
        ks = self._restored(old, equity=990_000)
        ks.update_equity(990_000)
        assert ks.snapshot_state()["day_start_equity_cents"] == 990_000, "the roll itself"
        ks.update_equity(980_000)
        assert ks.snapshot_state()["day_start_equity_cents"] == 990_000, (
            "the second poll re-anchored the budget: the roll branch re-fired"
        )
        assert ks.snapshot_state()["current_day"] == f"{self._today().isoformat()}@KALSHI_ET", (
            "after a roll the key must be TODAY's, or every later poll reads a roll"
        )

    def test_an_untagged_key_from_yesterday_adopts_todays_key(self):
        """Inside the +/-1 ambiguity a UTC-derived key could still describe the
        session in progress, so no roll is invited."""
        y = (self._today() - dt.timedelta(days=1)).isoformat()
        ks = self._restored(y)
        assert ks.snapshot_state()["current_day"] == f"{self._today().isoformat()}@KALSHI_ET"
        assert ks.snapshot_state()["day_start_equity_cents"] == 1_000_000

    def test_a_foreign_tagged_key_two_days_old_keeps_its_date(self):
        old = (self._today() - dt.timedelta(days=2)).isoformat()
        ks = self._restored(f"{old}@VENUE_UTC")
        assert ks.snapshot_state()["current_day"] == f"{old}@KALSHI_ET"

    def test_a_malformed_key_adopts_todays_key(self):
        """No date to reason about means no evidence a day passed."""
        ks = self._restored("not-a-day@KALSHI_ET")
        assert ks.snapshot_state()["current_day"] == f"{self._today().isoformat()}@KALSHI_ET"
        assert ks.snapshot_state()["day_start_equity_cents"] == 1_000_000

    def test_a_key_on_this_basis_is_left_exactly_as_stored(self):
        """Not this method's job. A key we CAN read is adopted verbatim, and the
        ordinary day-roll path re-anchors it on the next equity update."""
        old = (self._today() - dt.timedelta(days=2)).isoformat()
        ks = self._restored(f"{old}@KALSHI_ET", equity=990_000)
        assert ks.snapshot_state()["current_day"] == f"{old}@KALSHI_ET"
        assert ks.snapshot_state()["day_start_equity_cents"] == 1_000_000
        # 990_000 against a 1_000_000 anchor is -1%, under the 5% limit. It has to
        # be: the daily-loss check runs BEFORE the day reset, deliberately, so a
        # book restored with a stale anchor and a real loss trips on its first
        # update instead of rolling. That ordering is what makes a stranded anchor
        # a false halt rather than a cosmetic one.
        ks.update_equity(990_000)
        assert ks.snapshot_state()["day_start_equity_cents"] == 990_000


class TestAFutureDatedKeyCannotReAnchorTheBudget:
    """ "Adopted verbatim" had no upper bound on the date.

    Panel review, round 2 (Grok, Kimi): a checkpoint carrying
    `"2026-09-10@KALSHI_ET"` — a forward-skewed host clock, a restored backup, a
    hand edit — parses, matches the basis, and was adopted as-is. The next
    `update_equity` then saw `today != self._current_day`, took the day-roll
    branch INSIDE the live session, and re-anchored the budget to the current
    balance: the mid-slate re-anchor this whole mechanism exists to prevent. The
    reset script already refused a future key (`_day_has_rolled` is an ordering);
    the restore path did not, in either language.

    A future date on this basis is now clamped to today's key with the anchor
    HELD, the same policy an unreadable key inside the ±1 window already gets.
    Relative to the real clock, because `_restore_day` reads it — a midnight
    landing mid-test leaves "two days ahead" still ahead, so the assertions hold.
    """

    def _restored(self, stored: str, *, equity: int = 990_000, anchor: int = 1_000_000):
        ks = _ks("nfl", equity=1_000_000)
        ks.restore_state(
            {
                "triggered": False,
                "peak_equity_cents": 1_000_000,
                "current_equity_cents": equity,
                "day_start_equity_cents": anchor,
                "current_day": stored,
            }
        )
        return ks

    def _today(self) -> dt.date:
        return civil_day(dt.datetime.now(dt.UTC), Basis.KALSHI_ET)

    def test_a_key_two_days_ahead_on_this_basis_is_clamped_to_today(self):
        ahead = (self._today() + dt.timedelta(days=2)).isoformat()
        ks = self._restored(f"{ahead}@KALSHI_ET")
        assert ks.snapshot_state()["current_day"] != f"{ahead}@KALSHI_ET", (
            "a future-dated key was adopted verbatim"
        )
        assert ks.snapshot_state()["current_day"].endswith("@KALSHI_ET")
        assert ks.snapshot_state()["day_start_equity_cents"] == 1_000_000, "the anchor moved"

    def test_one_day_ahead_is_still_ahead(self):
        ahead = (self._today() + dt.timedelta(days=1)).isoformat()
        ks = self._restored(f"{ahead}@KALSHI_ET")
        assert ks.snapshot_state()["current_day"] != f"{ahead}@KALSHI_ET"

    def test_and_the_next_update_does_not_roll(self):
        """The consumer-level half, and the one that matters: under "adopted
        verbatim" this update took the day-roll branch and moved the anchor to
        990_000."""
        ahead = (self._today() + dt.timedelta(days=2)).isoformat()
        ks = self._restored(f"{ahead}@KALSHI_ET", equity=990_000)
        ks.update_equity(990_000)
        assert ks.snapshot_state()["day_start_equity_cents"] == 1_000_000, (
            "the budget was re-anchored to the current balance mid-session"
        )

    def test_a_future_foreign_key_holds_the_anchor_too(self):
        """The sibling mutation (OpenAI): `abs((today - stored_date).days) >= 2` on
        the staleness line would re-tag a foreign key two days AHEAD as a future
        key on this basis, and the next update would roll. The difference is
        signed on purpose."""
        ahead = (self._today() + dt.timedelta(days=2)).isoformat()
        ks = self._restored(f"{ahead}@VENUE_UTC", equity=990_000)
        assert ks.snapshot_state()["current_day"] != f"{ahead}@KALSHI_ET", (
            "a future foreign key was re-tagged as a future key on this basis"
        )
        ks.update_equity(990_000)
        assert ks.snapshot_state()["day_start_equity_cents"] == 1_000_000

    def test_the_clamp_does_not_discard_the_trip(self):
        ahead = (self._today() + dt.timedelta(days=2)).isoformat()
        ks = _ks("nfl")
        ks.restore_state({"triggered": True, "current_day": f"{ahead}@KALSHI_ET"})
        assert ks.is_triggered is True

    def test_a_past_key_on_this_basis_is_still_adopted_verbatim(self):
        """The clamp is one-sided. A past date is a day that really passed and
        the ordinary roll must still handle it — `test_a_key_on_this_basis_is_left_exactly_as_stored`
        pins that; this is the boundary case, yesterday."""
        y = (self._today() - dt.timedelta(days=1)).isoformat()
        ks = self._restored(f"{y}@KALSHI_ET")
        assert ks.snapshot_state()["current_day"] == f"{y}@KALSHI_ET"


class TestTheRolledDecisionIsAnOrdering:
    """`have_day < want_day`, not `have_day != want_day`.

    Panel review found this: every other test in this file has
    `have_day <= want_day`, so `<` could be weakened to `!=` and stay green. The
    two differ only when the stored day is AHEAD of today — clock skew between the
    trader and the reset job, a checkpoint written by a forward-skewed host, a
    hand-edited file. `!=` reads that as rolled and clears a live halt.

    Malformed dates matter for the same reason and are the more likely input: the
    comparison is lexicographic on the date part, and `"1xxx" < "2026-09-09"` is
    true, so a corrupted key with the right tag would clear a halt.
    """

    def _fires(self, stored: str, now: dt.datetime, domain: str = "nfl") -> bool:
        import sys
        from pathlib import Path

        scripts = str(Path(__file__).resolve().parents[3] / "scripts")
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        from paper_killswitch_daily_reset import _day_has_rolled

        basis = _DOMAIN_BASIS[domain]
        return _day_has_rolled(stored, f"{civil_day(now, basis).isoformat()}@{basis.name}", domain)

    NOON = dt.datetime(2026, 9, 8, 16, 0, tzinfo=UTC)  # 12:00 ET

    def test_a_stored_day_in_the_FUTURE_does_not_clear(self):
        assert not self._fires("2026-09-10@KALSHI_ET", self.NOON)

    def test_a_stored_day_one_day_ahead_does_not_clear(self):
        assert not self._fires("2026-09-09@KALSHI_ET", self.NOON)

    def test_the_same_day_does_not_clear(self):
        assert not self._fires("2026-09-08@KALSHI_ET", self.NOON)

    def test_a_past_day_does_clear(self):
        assert self._fires("2026-09-07@KALSHI_ET", self.NOON)

    def test_a_date_that_sorts_low_but_is_not_a_date_does_not_clear(self):
        """`"1xxx" < "2026-09-09"` lexicographically. A string compare clears the
        halt; parsing refuses it."""
        for bad in ("1xxx@KALSHI_ET", "@KALSHI_ET", "0000-00-00@KALSHI_ET"):
            assert not self._fires(bad, self.NOON), f"{bad!r} cleared a halt"


class TestTheScriptsEntryPointUsesTheBooksCalendar:
    """`main()` was the one line no test executed.

    Panel review named the mutation: replace `civil_day(now, basis)` with
    `now.date()` in `main()` and every test still passes, because they all build
    `basis_day` themselves and call `_reset_one` directly. That mutation is the
    original defect wearing the new tag — at 20:06 EDT the UTC date is already
    tomorrow, so a Kalshi halt recorded that evening clears mid-slate with a basis
    that MATCHES and therefore prints nothing.
    """

    def test_main_resets_each_book_on_its_own_calendar(self, tmp_path, monkeypatch):
        import importlib
        import sys
        from pathlib import Path

        scripts = str(Path(__file__).resolve().parents[3] / "scripts")
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        mod = importlib.import_module("paper_killswitch_daily_reset")

        seen: dict[str, str] = {}
        monkeypatch.setattr(mod, "DATA_DIR", tmp_path)
        monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: None)
        monkeypatch.setattr(
            mod, "_reset_one", lambda domain, basis, basis_day: seen.__setitem__(domain, basis_day)
        )

        assert mod.main() == 0
        assert seen, "main() visited no domains"
        assert set(seen) == set(mod.DOMAINS), "main() skipped a book in DOMAINS"

        now = dt.datetime.now(UTC)
        for domain, basis_day in seen.items():
            basis = _DOMAIN_BASIS[domain]
            expected = f"{civil_day(now, basis).isoformat()}@{basis.name}"
            assert basis_day == expected, (
                f"main() handed {domain} the key {basis_day!r}; on this book's own "
                f"calendar today is {expected!r}. A UTC date wearing the book's tag "
                "clears an evening halt mid-slate and prints nothing."
            )

    def test_main_at_a_frozen_evening_instant_hands_each_book_its_own_day(
        self, tmp_path, monkeypatch
    ):
        """The test above reads the real clock, so the mutation it was written to
        kill — `now.date()` for `civil_day(now, basis)` in `main()` — survived
        whenever it ran between 04:00 and 22:00 UTC, which is most of the day
        (panel review, round 2 — OpenAI, GLM, Kimi; round 1 fold #2 judged
        incomplete). This drives `main()` at 20:30 EDT through its clock seam and
        writes every expectation out as a literal: no table, no clock.
        """
        import importlib
        import sys
        from pathlib import Path

        scripts = str(Path(__file__).resolve().parents[3] / "scripts")
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        mod = importlib.import_module("paper_killswitch_daily_reset")

        seen: dict[str, str] = {}
        monkeypatch.setattr(mod, "DATA_DIR", tmp_path)
        monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: None)
        monkeypatch.setattr(
            mod, "_reset_one", lambda domain, basis, basis_day: seen.__setitem__(domain, basis_day)
        )

        evening = dt.datetime(2026, 9, 9, 0, 30, tzinfo=UTC)  # 20:30 EDT on the 8th
        assert mod.main(now=evening) == 0
        assert seen == {
            "nfl": "2026-09-08@KALSHI_ET",
            "mlb": "2026-09-08@KALSHI_ET",
            "nhl": "2026-09-08@KALSHI_ET",
            "economics": "2026-09-08@KALSHI_ET",
            "weather": "2026-09-08@KALSHI_ET",
            "equities": "2026-09-08@NYSE_SESSION",
            "futures": "2026-09-09@CME_TRADE_DATE",
            "crypto": "2026-09-09@VENUE_UTC",
        }

    def test_every_domain_it_visits_has_a_declared_basis(self):
        """`DOMAINS` and `_DOMAIN_BASIS` live in different files with no coupling.
        A book in `DOMAINS` with no basis is skipped, so its halts never clear."""
        import importlib
        import sys
        from pathlib import Path

        scripts = str(Path(__file__).resolve().parents[3] / "scripts")
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        mod = importlib.import_module("paper_killswitch_daily_reset")
        missing = [d for d in mod.DOMAINS if d not in _DOMAIN_BASIS]
        assert not missing, f"domains with no daily-loss basis: {missing}"

    def test_and_every_book_with_a_basis_is_visited(self):
        """The other direction. The test above is `DOMAINS ⊆ _DOMAIN_BASIS`, so
        deleting `"nfl"` — or `"mlb"`, halted on gmk right now — from `DOMAINS`
        stayed green while the recovery job stopped visiting that book: a halt
        that never clears, with no log line, because an unvisited book never
        reaches the error branch (panel review, round 2 — DeepSeek, Kimi)."""
        import importlib
        import sys
        from pathlib import Path

        scripts = str(Path(__file__).resolve().parents[3] / "scripts")
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        mod = importlib.import_module("paper_killswitch_daily_reset")
        assert set(mod.DOMAINS) == set(_DOMAIN_BASIS), (
            f"DOMAINS and _DOMAIN_BASIS have drifted: "
            f"unvisited={set(_DOMAIN_BASIS) - set(mod.DOMAINS)}, "
            f"undeclared={set(mod.DOMAINS) - set(_DOMAIN_BASIS)}"
        )
