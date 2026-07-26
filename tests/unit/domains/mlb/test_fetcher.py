"""Unit tests for MLBFetcher.

Tests focus on the _parse_* methods which transform raw API JSON into
flat dicts. No live HTTP calls are made.
"""

from __future__ import annotations

from datetime import date
from unittest.mock import patch

import pytest

from sibyl.domains.mlb.data.fetcher import TEAM_MAP, MLBFetcher

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def fetcher() -> MLBFetcher:
    return MLBFetcher()


# ---------------------------------------------------------------------------
# TEAM_MAP
# ---------------------------------------------------------------------------


class TestTeamMap:
    def test_has_30_teams(self) -> None:
        assert len(TEAM_MAP) == 30

    def test_all_values_are_2_or_3_char_strings(self) -> None:
        for team_id, abbr in TEAM_MAP.items():
            assert isinstance(abbr, str), f"Non-string abbr for team {team_id}"
            assert 2 <= len(abbr) <= 3, f"Bad abbr length for team {team_id}: {abbr!r}"

    def test_all_keys_are_ints(self) -> None:
        for team_id in TEAM_MAP:
            assert isinstance(team_id, int), f"Non-int key: {team_id!r}"

    def test_contains_major_teams(self) -> None:
        abbrs = set(TEAM_MAP.values())
        for expected in ("NYY", "BOS", "LAD", "CHC", "HOU", "ATL"):
            assert expected in abbrs, f"{expected} missing from TEAM_MAP values"

    def test_no_duplicate_abbreviations(self) -> None:
        abbrs = list(TEAM_MAP.values())
        assert len(abbrs) == len(set(abbrs)), "Duplicate abbreviations in TEAM_MAP"


# ---------------------------------------------------------------------------
# Schedule parsing
# ---------------------------------------------------------------------------


def _make_schedule_response(
    game_pk: int = 745304,
    home_id: int = 147,  # NYY
    away_id: int = 111,  # BOS
    home_score: int | None = 5,
    away_score: int | None = 3,
    home_pitcher_id: int | None = 592789,
    away_pitcher_id: int | None = 605400,
    game_date: str = "2025-04-05T18:10:00Z",
    official_date: str | None = None,
    status: str = "Final",
    day_night: str = "night",
    doubleheader: str = "N",
    game_number: int = 1,
    series_game_number: int | None = 2,
    series_length: int | None = 3,
    venue_name: str | None = "Yankee Stadium",
) -> dict:
    home_node: dict = {"team": {"id": home_id}}
    away_node: dict = {"team": {"id": away_id}}
    if home_score is not None:
        home_node["score"] = home_score
    if away_score is not None:
        away_node["score"] = away_score
    if home_pitcher_id is not None:
        home_node["probablePitcher"] = {"id": home_pitcher_id, "fullName": "Gerrit Cole"}
    if away_pitcher_id is not None:
        away_node["probablePitcher"] = {"id": away_pitcher_id, "fullName": "Brayan Bello"}
    game: dict = {
        "gamePk": game_pk,
        "gameDate": game_date,
        **({"officialDate": official_date} if official_date else {}),
        "teams": {"home": home_node, "away": away_node},
        "status": {"detailedState": status},
        "dayNight": day_night,
        "doubleHeader": doubleheader,
        "gameNumber": game_number,
    }
    if venue_name is not None:
        game["venue"] = {"name": venue_name}
    if series_game_number is not None:
        game["seriesGameNumber"] = series_game_number
    if series_length is not None:
        game["gamesInSeries"] = series_length
    return {"dates": [{"games": [game]}]}


class TestParseSchedule:
    def test_basic_fields(self, fetcher: MLBFetcher) -> None:
        raw = _make_schedule_response()
        games = fetcher._parse_schedule(raw, 2025)
        assert len(games) == 1
        g = games[0]
        assert g["game_id"] == 745304
        assert g["season"] == 2025
        assert g["home_team"] == "NYY"
        assert g["away_team"] == "BOS"
        assert g["home_score"] == 5
        assert g["away_score"] == 3
        assert g["status"] == "Final"
        assert g["day_night"] == "N"
        assert g["venue"] == "Yankee Stadium"

    def test_game_date_parsed(self, fetcher: MLBFetcher) -> None:
        raw = _make_schedule_response(game_date="2025-07-04T18:10:00Z")
        games = fetcher._parse_schedule(raw, 2025)
        assert games[0]["game_date"] == date(2025, 7, 4)

    def test_official_date_preferred_over_utc_rollover(self, fetcher: MLBFetcher) -> None:
        """P0-3a: a 20:05 ET first pitch is 00:05 UTC the NEXT day. Taking
        .date() of the UTC gameDate stored the evening slate under the wrong
        day — the (game_date, home, away) join missed, evening games served
        starved conf-0 stubs, and re-fetches minted duplicate rows under both
        dates. statsapi's officialDate is the game's local calendar date."""
        raw = _make_schedule_response(
            game_date="2026-07-25T00:05:00Z",  # = 2026-07-24 20:05 ET
            official_date="2026-07-24",
        )
        games = fetcher._parse_schedule(raw, 2026)
        assert games[0]["game_date"] == date(2026, 7, 24)

    def test_missing_official_date_falls_back_to_utc(self, fetcher: MLBFetcher) -> None:
        raw = _make_schedule_response(game_date="2026-07-25T00:05:00Z")
        games = fetcher._parse_schedule(raw, 2026)
        assert games[0]["game_date"] == date(2026, 7, 25)  # legacy behavior

    def test_series_fields(self, fetcher: MLBFetcher) -> None:
        raw = _make_schedule_response(series_game_number=2, series_length=3)
        g = fetcher._parse_schedule(raw, 2025)[0]
        assert g["series_game_number"] == 2
        assert g["series_length"] == 3

    def test_doubleheader_fields(self, fetcher: MLBFetcher) -> None:
        raw = _make_schedule_response(doubleheader="Y", game_number=2)
        g = fetcher._parse_schedule(raw, 2025)[0]
        assert g["doubleheader"] == "Y"
        assert g["game_number"] == 2

    def test_handles_missing_pitcher(self, fetcher: MLBFetcher) -> None:
        """probablePitcher may be absent for future games."""
        raw = _make_schedule_response(
            home_pitcher_id=None,
            away_pitcher_id=None,
        )
        g = fetcher._parse_schedule(raw, 2025)[0]
        assert g["home_starter_id"] is None
        assert g["away_starter_id"] is None

    def test_handles_missing_score_for_upcoming_game(self, fetcher: MLBFetcher) -> None:
        raw = _make_schedule_response(home_score=None, away_score=None)
        g = fetcher._parse_schedule(raw, 2025)[0]
        assert g["home_score"] is None
        assert g["away_score"] is None

    def test_handles_missing_venue(self, fetcher: MLBFetcher) -> None:
        raw = _make_schedule_response(venue_name=None)
        # venue node missing entirely
        raw["dates"][0]["games"][0].pop("venue", None)
        g = fetcher._parse_schedule(raw, 2025)[0]
        assert g["venue"] is None

    def test_empty_dates_returns_empty_list(self, fetcher: MLBFetcher) -> None:
        games = fetcher._parse_schedule({"dates": []}, 2025)
        assert games == []

    def test_skips_game_with_zero_game_pk(self, fetcher: MLBFetcher) -> None:
        raw = _make_schedule_response(game_pk=0)
        games = fetcher._parse_schedule(raw, 2025)
        assert games == []

    def test_unknown_team_id_maps_to_unk(self, fetcher: MLBFetcher) -> None:
        raw = _make_schedule_response(home_id=99999)
        g = fetcher._parse_schedule(raw, 2025)[0]
        assert g["home_team"] == "UNK"

    def test_day_game(self, fetcher: MLBFetcher) -> None:
        raw = _make_schedule_response(day_night="day")
        g = fetcher._parse_schedule(raw, 2025)[0]
        assert g["day_night"] == "D"

    def test_missing_series_fields_are_none(self, fetcher: MLBFetcher) -> None:
        raw = _make_schedule_response(series_game_number=None, series_length=None)
        g = fetcher._parse_schedule(raw, 2025)[0]
        assert g["series_game_number"] is None
        assert g["series_length"] is None


# ---------------------------------------------------------------------------
# Standings parsing
# ---------------------------------------------------------------------------


def _make_standings_response(
    team_id: int = 147,
    wins: int = 50,
    losses: int = 30,
    run_diff: int = 75,
    games_back: str = "3.5",
    division_name: str = "AL East",
) -> dict:
    return {
        "records": [
            {
                "division": {"nameShort": division_name},
                "teamRecords": [
                    {
                        "team": {"id": team_id},
                        "wins": wins,
                        "losses": losses,
                        "runDifferential": run_diff,
                        "gamesBack": games_back,
                    }
                ],
            }
        ]
    }


class TestParseStandings:
    def test_basic_fields(self, fetcher: MLBFetcher) -> None:
        raw = _make_standings_response()
        rows = fetcher._parse_standings(raw, 2025, date(2025, 7, 1))
        assert len(rows) == 1
        r = rows[0]
        assert r["team"] == "NYY"
        assert r["season"] == 2025
        assert r["wins"] == 50
        assert r["losses"] == 30
        assert r["run_diff"] == 75
        assert r["games_back"] == pytest.approx(3.5)
        assert r["as_of_date"] == date(2025, 7, 1)

    def test_division_and_league_derived(self, fetcher: MLBFetcher) -> None:
        raw = _make_standings_response(division_name="NL West")
        rows = fetcher._parse_standings(raw, 2025, date(2025, 7, 1))
        r = rows[0]
        assert r["league"] == "NL"
        assert "NL" in r["division"]

    def test_games_back_dash_becomes_zero(self, fetcher: MLBFetcher) -> None:
        """First-place team has '-' for gamesBack; should become 0.0."""
        raw = _make_standings_response(games_back="-")
        rows = fetcher._parse_standings(raw, 2025, date(2025, 7, 1))
        assert rows[0]["games_back"] == pytest.approx(0.0)

    def test_games_back_em_dash_becomes_zero(self, fetcher: MLBFetcher) -> None:
        raw = _make_standings_response(games_back="—")
        rows = fetcher._parse_standings(raw, 2025, date(2025, 7, 1))
        assert rows[0]["games_back"] == pytest.approx(0.0)

    def test_games_back_empty_string_becomes_zero(self, fetcher: MLBFetcher) -> None:
        raw = _make_standings_response(games_back="")
        rows = fetcher._parse_standings(raw, 2025, date(2025, 7, 1))
        assert rows[0]["games_back"] == pytest.approx(0.0)

    def test_negative_run_diff(self, fetcher: MLBFetcher) -> None:
        raw = _make_standings_response(run_diff=-42)
        rows = fetcher._parse_standings(raw, 2025, date(2025, 7, 1))
        assert rows[0]["run_diff"] == -42

    def test_empty_records_returns_empty_list(self, fetcher: MLBFetcher) -> None:
        rows = fetcher._parse_standings({"records": []}, 2025, date(2025, 7, 1))
        assert rows == []

    def test_multiple_teams_in_division(self, fetcher: MLBFetcher) -> None:
        raw = {
            "records": [
                {
                    "division": {"nameShort": "AL East"},
                    "teamRecords": [
                        {
                            "team": {"id": 147},
                            "wins": 50,
                            "losses": 30,
                            "runDifferential": 75,
                            "gamesBack": "-",
                        },
                        {
                            "team": {"id": 111},
                            "wins": 45,
                            "losses": 35,
                            "runDifferential": 30,
                            "gamesBack": "5",
                        },
                    ],
                }
            ]
        }
        rows = fetcher._parse_standings(raw, 2025, date(2025, 7, 1))
        assert len(rows) == 2
        teams = {r["team"] for r in rows}
        assert "NYY" in teams
        assert "BOS" in teams


# ---------------------------------------------------------------------------
# HTTP integration (mocked _get)
# ---------------------------------------------------------------------------


class TestFetchScheduleHTTP:
    def test_fetch_schedule_calls_correct_endpoint(self, fetcher: MLBFetcher) -> None:
        with patch.object(fetcher, "_get", return_value={"dates": []}) as mock_get:
            result = fetcher.fetch_schedule(2025)
        mock_get.assert_called_once()
        call_args = mock_get.call_args
        assert "/schedule" in call_args.args[0]
        params = (
            call_args.args[1] if len(call_args.args) > 1 else call_args.kwargs.get("params", {})
        )
        assert params.get("season") == 2025
        assert result == []

    def test_fetch_standings_calls_correct_endpoint(self, fetcher: MLBFetcher) -> None:
        with patch.object(fetcher, "_get", return_value={"records": []}) as mock_get:
            result = fetcher.fetch_standings(2025)
        mock_get.assert_called_once()
        call_args = mock_get.call_args
        assert "/standings" in call_args.args[0]
        assert result == []

    def test_fetch_standings_with_as_of(self, fetcher: MLBFetcher) -> None:
        with patch.object(fetcher, "_get", return_value={"records": []}) as mock_get:
            fetcher.fetch_standings(2025, as_of=date(2025, 6, 15))
        ca = mock_get.call_args
        params = ca.args[1] if len(ca.args) > 1 else ca.kwargs.get("params", {})
        assert "date" in params
        assert "06/15/2025" in params["date"]
