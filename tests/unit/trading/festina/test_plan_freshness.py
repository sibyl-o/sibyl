"""`festina execute` must refuse a plan from a previous cycle.

`_execute_impl` resolved its run with `repo.get_latest()` and read `run_at` only
to timestamp the ConvictionScore objects — never to decide whether the plan was
too old to act on.

`sibyl-festina-execute.service` declares `After=sibyl-festina-run.service`, which
ORDERS but does not PULL (there is no `Wants=`). So if `festina-run` fails, or
does not fire on a Tuesday, `festina-execute` still fires 45 minutes later and
rebalances the paper book against LAST WEEK's conviction scores — additively,
and logging an ordinary-looking `Placed: N`. Nothing in the pipeline would say
the plan was seven days old.

The guard is fail-closed: a run whose age cannot be established is refused, on
the same principle as `station_tz.local_day_has_closed` returning None rather
than guessing. An unverifiable plan is not a fresh one.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sibyl.trading.festina.plan_freshness import (
    DEFAULT_MAX_RUN_AGE_HOURS,
    stale_run_reason,
)

NOW = datetime(2026, 9, 8, 10, 45, tzinfo=UTC)


class TestTheNamedIncident:
    def test_a_week_old_plan_is_refused(self):
        """The failure this exists to prevent: run didn't fire, execute did."""
        last_tuesday = NOW - timedelta(days=7)
        reason = stale_run_reason(last_tuesday, now=NOW, max_age_hours=24)
        assert reason is not None
        assert "168" in reason or "7" in reason, f"reason should state the age: {reason}"

    def test_a_plan_from_this_morning_is_allowed(self):
        """The other direction. Without this, a guard that refuses EVERYTHING
        would pass the test above — and a permanently-blocked executor is its
        own outage, silent because a refusal looks like a safety feature."""
        forty_five_minutes_ago = NOW - timedelta(minutes=45)
        assert stale_run_reason(forty_five_minutes_ago, now=NOW, max_age_hours=24) is None


class TestFailClosed:
    @pytest.mark.parametrize(
        "bad",
        [None, "2026-09-08T10:00:00Z", 1757325600, object()],
        ids=["none", "string", "epoch-int", "not-a-datetime"],
    )
    def test_an_unestablishable_age_is_refused(self, bad):
        """`run_at` arrives from a JSONB row; a driver change could hand back a
        string or NULL. Trading on a plan whose age is unknown is the same
        mistake as trading on one known to be old."""
        reason = stale_run_reason(bad, now=NOW, max_age_hours=24)
        assert reason is not None

    def test_a_naive_run_at_is_refused_not_assumed_utc(self):
        """Assuming a zone is how the whole timezone class of defect starts —
        and a wrong assumption here is worth up to 5 hours of apparent age."""
        naive = datetime(2026, 9, 8, 10, 0)
        reason = stale_run_reason(naive, now=NOW, max_age_hours=24)
        assert reason is not None
        assert "naive" in reason.lower() or "timezone" in reason.lower()


class TestBoundary:
    def test_exactly_at_the_limit_is_allowed(self):
        assert stale_run_reason(NOW - timedelta(hours=24), now=NOW, max_age_hours=24) is None

    def test_one_second_past_the_limit_is_refused(self):
        at = NOW - timedelta(hours=24, seconds=1)
        assert stale_run_reason(at, now=NOW, max_age_hours=24) is not None

    def test_a_future_run_at_is_refused(self):
        """Clock skew or a bad backfill. A plan stamped in the future has an
        age this function cannot reason about, so it declines rather than
        computing a negative age that trivially passes any max."""
        reason = stale_run_reason(NOW + timedelta(hours=2), now=NOW, max_age_hours=24)
        assert reason is not None
        assert "future" in reason.lower()


class TestTheDefaultBracketsTheRealRequirement:
    """The default must sit between two named operational facts.

    A bound of "< 168h" alone passes for the wrong reason: 13h satisfies it and
    still refuses the ordinary next-day retry. Both edges are pinned to the
    scenarios that define them.
    """

    def test_refuses_last_weeks_plan_with_margin(self):
        """The incident: a plan from the previous Tuesday, ~168h old."""
        assert DEFAULT_MAX_RUN_AGE_HOURS < 144
        assert stale_run_reason(NOW - timedelta(hours=168), now=NOW) is not None

    def test_admits_a_next_day_retry_of_the_same_cycle(self):
        """Execute fails Tuesday on a transient broker error; the operator
        re-runs Wednesday morning. Still this week's plan — the next run is not
        until next Tuesday. Measured against the real gmk row, a 24h default
        refused this at 25.0h."""
        assert DEFAULT_MAX_RUN_AGE_HOURS >= 48
        assert stale_run_reason(NOW - timedelta(hours=25), now=NOW) is None

    def test_the_refusal_names_the_remediation(self):
        """A page at 10:46 on a Tuesday must carry its own fix."""
        reason = stale_run_reason(NOW - timedelta(hours=168), now=NOW)
        assert reason is not None
        assert "sibyl-festina-run.service" in reason


class TestClockSkewTolerance:
    """A few seconds of NTP drift must not refuse a fresh plan.

    `run_at` is written by Postgres and compared against the executing host's
    clock. Same box today, but a managed DB or ordinary drift would otherwise
    make a 45-minute-old plan fail as "in the FUTURE" — refusing good work for
    a rounding error.
    """

    def test_small_forward_skew_is_tolerated(self):
        assert stale_run_reason(NOW + timedelta(seconds=90), now=NOW) is None

    def test_large_forward_skew_is_still_refused(self):
        reason = stale_run_reason(NOW + timedelta(hours=2), now=NOW)
        assert reason is not None
        assert "future" in reason.lower()


class TestTheProductionShape:
    """The exact type the live repository hands back.

    Panel review flagged this as release-blocking on the theory that a JSONB
    `run_at` would deserialize to a string, making the guard refuse 100% of
    fresh plans while every test stayed green. Checked against gmk instead of
    assumed: `festina_runs.run_at` is a native `timestamp with time zone`
    column, and `FestinaRunRepository.get_latest()` returns

        datetime.datetime(2026, 9, 1, 14, 13, 6, 806768, tzinfo=datetime.timezone.utc)

    — an AWARE datetime, not a string. This test pins that shape so a schema or
    driver change that made it naive (or a str) fails here rather than in
    production at 10:45 on a Tuesday.
    """

    LIVE_ROW_RUN_AT = datetime(2026, 9, 1, 14, 13, 6, 806768, tzinfo=UTC)

    def test_the_live_row_shape_is_admitted_45_minutes_later(self):
        at_execute = self.LIVE_ROW_RUN_AT + timedelta(minutes=45)
        assert stale_run_reason(self.LIVE_ROW_RUN_AT, now=at_execute) is None

    def test_the_live_row_shape_is_refused_a_week_later(self):
        a_week_on = self.LIVE_ROW_RUN_AT + timedelta(days=7)
        assert stale_run_reason(self.LIVE_ROW_RUN_AT, now=a_week_on) is not None
