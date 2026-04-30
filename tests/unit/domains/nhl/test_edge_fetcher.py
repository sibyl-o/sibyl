"""Unit tests for NHLEdgeFetcher.

Tests pin the parse contract (raw API JSON -> row dicts), not the URL —
so the production fetcher can update endpoints without breaking tests.
No live HTTP calls.
"""

from __future__ import annotations

from unittest.mock import patch

import httpx
import pytest

from sibyl.domains.nhl.data.edge_fetcher import (
    NHL_EDGE_API_BASE,
    NHLEdgeFetcher,
)


@pytest.fixture
def fetcher() -> NHLEdgeFetcher:
    return NHLEdgeFetcher()


class TestSeasonString:
    def test_2026_maps_to_20252026(self) -> None:
        assert NHLEdgeFetcher._season_str(2026) == "20252026"

    def test_2023_maps_to_20222023(self) -> None:
        assert NHLEdgeFetcher._season_str(2023) == "20222023"


class TestSkaterSeasonEdgeParse:
    def test_skips_zero_player_id(self, fetcher: NHLEdgeFetcher) -> None:
        raw = {"skaters": [{"playerId": 0, "topSkatingSpeed": 22.5}]}
        rows = fetcher._parse_skater_season_edge(raw, season=2026)
        assert rows == []

    def test_extracts_core_fields(self, fetcher: NHLEdgeFetcher) -> None:
        raw = {
            "skaters": [
                {
                    "playerId": 8478402,
                    "teamAbbrev": "EDM",
                    "gamesPlayed": 78,
                    "topSkatingSpeed": 23.84,
                    "topShotSpeed": 102.7,
                    "skatingDistance": 187.4,
                    "skatingSpeed22PlusPct": 0.18,
                    "shotsOnGoal": 320,
                    "midrangeShotPct": 0.32,
                    "longRangeShotPct": 0.41,
                    "highDangerShotPct": 0.27,
                    "offensiveZoneTimePct": 0.55,
                    "neutralZoneTimePct": 0.27,
                    "defensiveZoneTimePct": 0.18,
                }
            ]
        }
        rows = fetcher._parse_skater_season_edge(raw, season=2026)
        assert len(rows) == 1
        row = rows[0]
        assert row["season"] == 2026
        assert row["player_id"] == 8478402
        assert row["team"] == "EDM"
        assert row["games_played"] == 78
        assert row["top_skating_speed"] == pytest.approx(23.84)
        assert row["top_shot_speed"] == pytest.approx(102.7)
        assert row["skating_distance_miles"] == pytest.approx(187.4)
        assert row["high_danger_shot_pct"] == pytest.approx(0.27)
        assert row["off_zone_time_pct"] == pytest.approx(0.55)

    def test_handles_missing_optional_fields(self, fetcher: NHLEdgeFetcher) -> None:
        raw = {"skaters": [{"playerId": 12345, "teamAbbrev": "TOR"}]}
        rows = fetcher._parse_skater_season_edge(raw, season=2026)
        assert len(rows) == 1
        assert rows[0]["top_skating_speed"] is None
        assert rows[0]["games_played"] is None

    def test_coerces_string_floats(self, fetcher: NHLEdgeFetcher) -> None:
        raw = {
            "skaters": [
                {
                    "playerId": 999,
                    "teamAbbrev": "BOS",
                    "topSkatingSpeed": "21.45",
                    "midrangeShotPct": "bogus",
                }
            ]
        }
        rows = fetcher._parse_skater_season_edge(raw, season=2026)
        assert rows[0]["top_skating_speed"] == pytest.approx(21.45)
        assert rows[0]["midrange_shot_pct"] is None

    def test_empty_payload(self, fetcher: NHLEdgeFetcher) -> None:
        assert fetcher._parse_skater_season_edge({}, season=2026) == []
        assert fetcher._parse_skater_season_edge({"skaters": []}, season=2026) == []


class TestGameSkaterTrackingParse:
    def test_extracts_per_game_metrics(self, fetcher: NHLEdgeFetcher) -> None:
        raw = {
            "skaters": [
                {
                    "playerId": 8478402,
                    "teamAbbrev": "EDM",
                    "toi": 1248,
                    "milesSkated": 4.7,
                    "topSpeed": 22.1,
                    "avgSpeed": 8.4,
                    "shifts": 26,
                    "offensiveZoneTimePct": 0.61,
                    "neutralZoneTimePct": 0.22,
                    "defensiveZoneTimePct": 0.17,
                    "puckPossession": 84,
                    "shotsOnGoal": 5,
                    "highDangerShots": 2,
                }
            ]
        }
        rows = fetcher._parse_game_skater_tracking(raw, game_id=2025020123)
        assert len(rows) == 1
        row = rows[0]
        assert row["game_id"] == 2025020123
        assert row["player_id"] == 8478402
        assert row["team"] == "EDM"
        assert row["toi_seconds"] == 1248
        assert row["miles_skated"] == pytest.approx(4.7)
        assert row["puck_possession_seconds"] == 84
        assert row["high_danger_shots"] == 2

    def test_skips_zero_player_id(self, fetcher: NHLEdgeFetcher) -> None:
        raw = {"skaters": [{"playerId": 0}]}
        assert fetcher._parse_game_skater_tracking(raw, 1) == []


class TestGamePuckTrackingParse:
    def test_returns_none_when_no_data(self, fetcher: NHLEdgeFetcher) -> None:
        assert fetcher._parse_game_puck_tracking({}, 1) is None
        assert fetcher._parse_game_puck_tracking({"home": {}}, 1) is None

    def test_returns_home_and_away(self, fetcher: NHLEdgeFetcher) -> None:
        raw = {
            "home": {
                "teamAbbrev": "EDM",
                "shotsOnGoal": 32,
                "highDangerShots": 8,
                "midrangeShots": 14,
                "longRangeShots": 10,
                "avgShotDistance": 31.4,
                "avgShotSpeed": 71.2,
                "maxShotSpeed": 99.4,
                "offensiveZoneTimePct": 0.55,
                "neutralZoneTimePct": 0.27,
                "defensiveZoneTimePct": 0.18,
                "preShotMovementPct": 0.42,
                "rushShotPct": 0.31,
            },
            "away": {
                "teamAbbrev": "VGK",
                "shotsOnGoal": 27,
                "highDangerShots": 6,
                "midrangeShots": 12,
                "longRangeShots": 9,
                "avgShotDistance": 33.7,
                "avgShotSpeed": 69.5,
                "maxShotSpeed": 95.0,
                "offensiveZoneTimePct": 0.45,
                "neutralZoneTimePct": 0.30,
                "defensiveZoneTimePct": 0.25,
                "preShotMovementPct": 0.38,
                "rushShotPct": 0.27,
            },
        }
        result = fetcher._parse_game_puck_tracking(raw, game_id=2025020999)
        assert result is not None
        assert result["home"]["team"] == "EDM"
        assert result["home"]["shots_on_goal"] == 32
        assert result["home"]["high_danger_shots"] == 8
        assert result["home"]["avg_shot_speed_mph"] == pytest.approx(71.2)
        assert result["away"]["team"] == "VGK"
        assert result["away"]["rush_shot_pct"] == pytest.approx(0.27)
        assert result["home"]["game_id"] == 2025020999
        assert result["away"]["game_id"] == 2025020999


class TestHTTPClient:
    def test_uses_api_base(self, fetcher: NHLEdgeFetcher) -> None:
        assert str(fetcher._client.base_url).rstrip("/") == NHL_EDGE_API_BASE.rstrip("/")

    def test_get_raises_on_non_2xx(self, fetcher: NHLEdgeFetcher) -> None:
        mock_resp = httpx.Response(status_code=404, request=httpx.Request("GET", "/x"))
        with patch.object(fetcher._client, "get", return_value=mock_resp):
            with pytest.raises(httpx.HTTPStatusError):
                fetcher._get("/v1/edge/whatever")

    def test_context_manager_closes_client(self) -> None:
        with NHLEdgeFetcher() as f:
            client = f._client
        assert client.is_closed

    def test_fetch_skater_season_edge_calls_correct_endpoint(
        self,
        fetcher: NHLEdgeFetcher,
    ) -> None:
        with patch.object(fetcher, "_get", return_value={"skaters": []}) as mock_get:
            fetcher.fetch_skater_season_edge(2026, game_type=2)
        mock_get.assert_called_once_with("/v1/edge/skater-stats/20252026/2")

    def test_fetch_game_skater_tracking_calls_correct_endpoint(
        self,
        fetcher: NHLEdgeFetcher,
    ) -> None:
        with patch.object(fetcher, "_get", return_value={"skaters": []}) as mock_get:
            fetcher.fetch_game_skater_tracking(2025020123)
        mock_get.assert_called_once_with("/v1/edge/game/2025020123/skater-tracking")

    def test_fetch_game_puck_tracking_calls_correct_endpoint(
        self,
        fetcher: NHLEdgeFetcher,
    ) -> None:
        with patch.object(fetcher, "_get", return_value={}) as mock_get:
            fetcher.fetch_game_puck_tracking(2025020123)
        mock_get.assert_called_once_with("/v1/edge/game/2025020123/puck-tracking")
