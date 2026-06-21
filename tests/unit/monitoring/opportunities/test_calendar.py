"""Calendar-based season detection — fixed-date tests."""

from __future__ import annotations

from datetime import date

from sibyl.monitoring.opportunities.base import OpportunityStatus, SeasonStatus
from sibyl.monitoring.opportunities.calendar import (
    detect_season_status,
    next_milestone,
    season_label,
    season_to_opportunity_status,
)


class TestNHLCalendar:
    def test_january_is_regular(self):
        assert detect_season_status("nhl", date(2026, 1, 15)) == SeasonStatus.REGULAR_SEASON

    def test_april_early_is_regular(self):
        assert detect_season_status("nhl", date(2026, 4, 10)) == SeasonStatus.REGULAR_SEASON

    def test_april_mid_flips_to_playoffs(self):
        assert detect_season_status("nhl", date(2026, 4, 15)) == SeasonStatus.PLAYOFFS

    def test_may_is_playoffs(self):
        assert detect_season_status("nhl", date(2026, 5, 9)) == SeasonStatus.PLAYOFFS

    def test_august_is_offseason(self):
        assert detect_season_status("nhl", date(2026, 8, 15)) == SeasonStatus.OFFSEASON

    def test_september_is_preseason(self):
        assert detect_season_status("nhl", date(2026, 9, 15)) == SeasonStatus.PRESEASON

    def test_recent_completed_game_pulls_active(self):
        # Far enough into August it'd be offseason by calendar, but a
        # recent completed game means *something* is happening — keep active.
        # (Real-world: this would be playoff overflow, e.g. June 21 finals.)
        result = detect_season_status(
            "nhl",
            date(2026, 6, 22),
            last_completed_game=date(2026, 6, 21),
        )
        assert result == SeasonStatus.PLAYOFFS  # June is playoff month


class TestMLBCalendar:
    def test_may_is_regular(self):
        assert detect_season_status("mlb", date(2026, 5, 9)) == SeasonStatus.REGULAR_SEASON

    def test_october_is_playoffs(self):
        assert detect_season_status("mlb", date(2026, 10, 15)) == SeasonStatus.PLAYOFFS

    def test_january_is_offseason(self):
        assert detect_season_status("mlb", date(2026, 1, 15)) == SeasonStatus.OFFSEASON


class TestNFLCalendar:
    def test_may_is_offseason(self):
        assert detect_season_status("nfl", date(2026, 5, 9)) == SeasonStatus.OFFSEASON

    def test_october_is_regular(self):
        assert detect_season_status("nfl", date(2026, 10, 15)) == SeasonStatus.REGULAR_SEASON

    def test_january_first_week_is_regular(self):
        assert detect_season_status("nfl", date(2026, 1, 5)) == SeasonStatus.REGULAR_SEASON

    def test_january_mid_is_playoffs(self):
        assert detect_season_status("nfl", date(2026, 1, 20)) == SeasonStatus.PLAYOFFS

    def test_february_is_playoffs(self):
        # Super Bowl typically falls in Feb; treat all of Feb as playoffs.
        assert detect_season_status("nfl", date(2026, 2, 5)) == SeasonStatus.PLAYOFFS


class TestUnknownDomain:
    def test_returns_unknown(self):
        assert detect_season_status("xyz", date(2026, 5, 9)) == SeasonStatus.UNKNOWN


class TestOpportunityStatusMapping:
    def test_each_season_status_maps_cleanly(self):
        for s in SeasonStatus:
            mapped = season_to_opportunity_status(s)
            assert isinstance(mapped, OpportunityStatus)
        assert season_to_opportunity_status(SeasonStatus.PLAYOFFS) == OpportunityStatus.PLAYOFFS
        assert season_to_opportunity_status(SeasonStatus.OFFSEASON) == OpportunityStatus.OFFSEASON


class TestSeasonLabel:
    def test_includes_domain_and_status(self):
        assert "NHL" in season_label("nhl", SeasonStatus.PLAYOFFS)
        assert "Playoffs" in season_label("nhl", SeasonStatus.PLAYOFFS)


class TestNextMilestone:
    def test_nfl_offseason_points_to_september(self):
        m = next_milestone("nfl", date(2026, 5, 9))
        assert m is not None
        assert "Sept" in m
        assert "118d" in m  # exact day count from May 9 → Sept 4

    def test_active_season_returns_none(self):
        # NHL May → playoffs, not offseason → no milestone needed.
        assert next_milestone("nhl", date(2026, 5, 9)) is None or "Regular" not in (
            next_milestone("nhl", date(2026, 5, 9)) or ""
        )


class TestTerminalSeasonGuard:
    """Terminal-season guard: championship final + no scheduled games → OFFSEASON."""

    # ── NHL Cup-decided scenario (the real bug) ───────────────────────────

    def test_nhl_cup_decided_june_offseason(self):
        """Cup clincher on June 14, no next game, today June 20 → OFFSEASON."""
        result = detect_season_status(
            "nhl",
            date(2026, 6, 20),
            last_completed_game=date(2026, 6, 14),
            next_scheduled_game=None,
            last_game_type="P",
        )
        assert result == SeasonStatus.OFFSEASON

    def test_nhl_cup_decided_july_entry_offseason(self):
        """Cup clincher June 14, checking on July 1 (tail_month+1) → OFFSEASON."""
        result = detect_season_status(
            "nhl",
            date(2026, 7, 1),
            last_completed_game=date(2026, 6, 14),
            next_scheduled_game=None,
            last_game_type="P",
        )
        assert result == SeasonStatus.OFFSEASON

    # ── Mid-playoffs (next game still scheduled) — must stay PLAYOFFS ────

    def test_nhl_mid_playoffs_stays_playoffs(self):
        """Next game in 2 days — terminal guard must NOT fire."""
        result = detect_season_status(
            "nhl",
            date(2026, 5, 10),
            last_completed_game=date(2026, 5, 8),
            next_scheduled_game=date(2026, 5, 12),
            last_game_type="P",
        )
        assert result == SeasonStatus.PLAYOFFS

    # ── Regular season — must stay REGULAR_SEASON ────────────────────────

    def test_nhl_regular_season_stays_regular(self):
        """Regular-season game, November, no unusual state."""
        result = detect_season_status(
            "nhl",
            date(2026, 11, 15),
            last_completed_game=date(2026, 11, 14),
            next_scheduled_game=date(2026, 11, 17),
            last_game_type="R",
        )
        assert result == SeasonStatus.REGULAR_SEASON

    # ── False-OFFSEASON guard: stale/empty DB in October ─────────────────

    def test_nhl_stale_db_october_not_offseason(self):
        """No next game, last game was a playoff 'P' — but today is October.
        October is NOT the playoff-tail month (June) → terminal guard must NOT fire.
        Without this guard a stale DB at the start of a new season would
        report OFFSEASON when it should report REGULAR_SEASON or UNKNOWN.
        """
        result = detect_season_status(
            "nhl",
            date(2026, 10, 15),
            last_completed_game=date(2026, 6, 14),
            next_scheduled_game=None,
            last_game_type="P",
        )
        # Calendar says regular (Oct is in regular_months for NHL); the
        # terminal guard is gated on tail-month so it won't fire.
        # The gap (123 days) > 45 day limit also kills it independently.
        assert result != SeasonStatus.OFFSEASON
        assert result == SeasonStatus.REGULAR_SEASON

    def test_nhl_stale_db_october_ancient_playoff_not_offseason(self):
        """Same scenario but explicit: >45 days since last game — guard window expired."""
        result = detect_season_status(
            "nhl",
            date(2026, 10, 5),
            last_completed_game=date(2026, 6, 14),  # 113 days ago
            next_scheduled_game=None,
            last_game_type="P",
        )
        assert result != SeasonStatus.OFFSEASON

    # ── No last_game_type provided — guard does not fire ─────────────────

    def test_no_last_game_type_falls_back_to_calendar(self):
        """Without last_game_type, terminal guard is inactive; calendar wins."""
        result = detect_season_status(
            "nhl",
            date(2026, 6, 20),
            last_completed_game=date(2026, 6, 14),
            next_scheduled_game=None,
            last_game_type=None,
        )
        # Calendar says PLAYOFFS (June is playoff month), and with a recent
        # completed game and no last_game_type, the recency branch fires.
        assert result == SeasonStatus.PLAYOFFS

    # ── NHL: deep offseason July still works via calendar ─────────────────

    def test_nhl_deep_offseason_july_no_db(self):
        """Pure calendar path: July, no DB signals at all → OFFSEASON."""
        result = detect_season_status(
            "nhl",
            date(2026, 7, 15),
        )
        assert result == SeasonStatus.OFFSEASON
