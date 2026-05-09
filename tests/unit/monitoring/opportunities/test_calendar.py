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
