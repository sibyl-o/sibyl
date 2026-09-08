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

    def test_an_undeclared_domain_is_refused_not_defaulted(self):
        with pytest.raises(ValueError, match="no daily-loss day basis"):
            KillSwitch(initial_equity_cents=1_000, domain="bonds")

    def test_the_day_key_carries_its_basis(self):
        assert _ks("nfl")._day_key().endswith("@KALSHI_ET")
        assert _ks("crypto")._day_key().endswith("@VENUE_UTC")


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
        tagged, which is the only value the next update_equity can compare."""
        ks = _ks("nfl")
        ks.rebase_for_paper_reset(900_000)
        stored = ks.snapshot_state()["current_day"]
        assert stored.endswith("@KALSHI_ET")
        assert (
            stored == civil_day(dt.datetime.now(dt.UTC), Basis.KALSHI_ET).isoformat() + "@KALSHI_ET"
        )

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
        than seating it on a default calendar, which looks completely healthy."""
        from sibyl.risk.risk_manager import RiskManager

        with pytest.raises((KeyError, ValueError)):
            RiskManager(bankroll_cents=1_000_000, domain="nfl", day_basis="KALSHI_EST")
