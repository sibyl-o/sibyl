"""Unit tests for NHLFetcher.

Tests focus on the _parse_* methods which transform raw API JSON into
flat dicts, plus mocked HTTP integration. No live HTTP calls are made.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from unittest.mock import MagicMock, patch

import httpx
import pytest

from sibyl.domains.nhl.data.fetcher import (
    TEAM_CONFERENCE,
    TEAM_DIVISION,
    TEAM_MAP,
    NHLFetcher,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def fetcher() -> NHLFetcher:
    return NHLFetcher()


# ---------------------------------------------------------------------------
# TEAM_MAP / TEAM_DIVISION / TEAM_CONFERENCE
# ---------------------------------------------------------------------------


class TestTeamMap:
    def test_has_32_teams(self) -> None:
        assert len(TEAM_MAP) == 32

    def test_all_keys_are_3_char_strings(self) -> None:
        for abbr in TEAM_MAP:
            assert isinstance(abbr, str), f"Non-string key: {abbr!r}"
            assert len(abbr) == 3, f"Bad abbr length: {abbr!r}"

    def test_all_values_are_nonempty_strings(self) -> None:
        for abbr, name in TEAM_MAP.items():
            assert isinstance(name, str) and len(name) > 0, f"Bad name for {abbr}: {name!r}"

    def test_includes_utah_hockey_club(self) -> None:
        assert "UTA" in TEAM_MAP
        assert TEAM_MAP["UTA"] == "Utah Hockey Club"

    def test_no_arizona_coyotes(self) -> None:
        assert "ARI" not in TEAM_MAP

    def test_contains_major_teams(self) -> None:
        for expected in ("TOR", "BOS", "NYR", "CHI", "EDM", "VGK"):
            assert expected in TEAM_MAP, f"{expected} missing from TEAM_MAP"

    def test_no_duplicate_team_names(self) -> None:
        names = list(TEAM_MAP.values())
        assert len(names) == len(set(names)), "Duplicate team names in TEAM_MAP"


class TestTeamDivision:
    def test_all_32_teams_have_division(self) -> None:
        assert set(TEAM_DIVISION.keys()) == set(TEAM_MAP.keys())

    def test_four_divisions(self) -> None:
        divs = set(TEAM_DIVISION.values())
        assert divs == {"ATL", "MET", "CEN", "PAC"}

    def test_eight_teams_per_division(self) -> None:
        from collections import Counter

        counts = Counter(TEAM_DIVISION.values())
        for div, count in counts.items():
            assert count == 8, f"Division {div} has {count} teams, expected 8"

    def test_uta_in_central(self) -> None:
        assert TEAM_DIVISION["UTA"] == "CEN"


class TestTeamConference:
    def test_all_32_teams_have_conference(self) -> None:
        assert set(TEAM_CONFERENCE.keys()) == set(TEAM_MAP.keys())

    def test_two_conferences(self) -> None:
        assert set(TEAM_CONFERENCE.values()) == {"E", "W"}

    def test_sixteen_per_conference(self) -> None:
        from collections import Counter

        counts = Counter(TEAM_CONFERENCE.values())
        assert counts["E"] == 16
        assert counts["W"] == 16


# ---------------------------------------------------------------------------
# _season_str
# ---------------------------------------------------------------------------


class TestSeasonStr:
    def test_2026(self) -> None:
        assert NHLFetcher._season_str(2026) == "20252026"

    def test_2025(self) -> None:
        assert NHLFetcher._season_str(2025) == "20242025"

    def test_2000(self) -> None:
        assert NHLFetcher._season_str(2000) == "19992000"


# ---------------------------------------------------------------------------
# Sample response builders
# ---------------------------------------------------------------------------


def _make_score_response(
    game_id: int = 2025020001,
    home_abbrev: str = "TOR",
    away_abbrev: str = "MTL",
    home_score: int | None = 4,
    away_score: int | None = 2,
    game_type: int = 2,
    game_state: str = "OFF",
    period: int | None = 3,
    home_sog: int | None = 35,
    away_sog: int | None = 28,
    venue: str | None = "Scotiabank Arena",
    season: int | None = 20252026,
    start_time_utc: str | None = "2026-01-16T00:00:00Z",
) -> dict:
    home_node: dict = {"abbrev": home_abbrev}
    away_node: dict = {"abbrev": away_abbrev}
    if home_score is not None:
        home_node["score"] = home_score
    if away_score is not None:
        away_node["score"] = away_score
    if home_sog is not None:
        home_node["sog"] = home_sog
    if away_sog is not None:
        away_node["sog"] = away_sog

    game: dict = {
        "id": game_id,
        "homeTeam": home_node,
        "awayTeam": away_node,
        "gameType": game_type,
        "gameState": game_state,
    }
    if period is not None:
        game["period"] = period
    if venue is not None:
        game["venue"] = {"default": venue}
    if season is not None:
        game["season"] = season
    if start_time_utc is not None:
        game["startTimeUTC"] = start_time_utc
    return {"games": [game]}


def _make_standings_response(
    team_abbrev: str = "TOR",
    wins: int = 40,
    losses: int = 20,
    ot_losses: int = 5,
    points: int = 85,
    goal_diff: int = 30,
    division_abbrev: str = "ATL",
    conference_abbrev: str = "E",
    games_played: int = 65,
    regulation_wins: int = 32,
) -> dict:
    return {
        "standings": [
            {
                "teamAbbrev": {"default": team_abbrev},
                "wins": wins,
                "losses": losses,
                "otLosses": ot_losses,
                "points": points,
                "goalDifferential": goal_diff,
                "divisionAbbrev": division_abbrev,
                "conferenceAbbrev": conference_abbrev,
                "gamesPlayed": games_played,
                "regulationWins": regulation_wins,
            }
        ]
    }


def _make_roster_response(
    player_id: int = 8478483,
    first_name: str = "Auston",
    last_name: str = "Matthews",
    position: str = "C",
    shoots: str = "L",
    jersey: int | None = 34,
    group: str = "forwards",
) -> dict:
    entry: dict = {
        "id": player_id,
        "firstName": {"default": first_name},
        "lastName": {"default": last_name},
        "positionCode": position,
        "shootsCatches": shoots,
    }
    if jersey is not None:
        entry["sweaterNumber"] = jersey
    result: dict = {"forwards": [], "defensemen": [], "goalies": []}
    result[group] = [entry]
    return result


def _make_skater_stats_response(
    player_id: int = 8478483,
    games_played: int = 60,
    goals: int = 35,
    assists: int = 30,
    points: int = 65,
    plus_minus: int = 15,
    pim: int = 20,
    shots: int = 250,
    shooting_pct: float = 0.14,
    avg_toi: float = 20.5,
    pp_goals: int = 12,
    sh_goals: int = 1,
) -> dict:
    return {
        "skaters": [
            {
                "playerId": player_id,
                "gamesPlayed": games_played,
                "goals": goals,
                "assists": assists,
                "points": points,
                "plusMinus": plus_minus,
                "penaltyMinutes": pim,
                "shots": shots,
                "shootingPctg": shooting_pct,
                "avgToi": avg_toi,
                "powerPlayGoals": pp_goals,
                "shorthandedGoals": sh_goals,
            }
        ],
        "goalies": [],
    }


def _make_goalie_stats_response(
    player_id: int = 8477361,
    games_played: int = 50,
    games_started: int = 48,
    wins: int = 30,
    losses: int = 15,
    ot_losses: int = 5,
    save_pct: float = 0.915,
    gaa: float = 2.55,
    shutouts: int = 4,
    saves: int = 1400,
    shots_against: int = 1530,
    goals_against: int = 130,
    toi: str = "2890:30",
) -> dict:
    return {
        "skaters": [],
        "goalies": [
            {
                "playerId": player_id,
                "gamesPlayed": games_played,
                "gamesStarted": games_started,
                "wins": wins,
                "losses": losses,
                "otLosses": ot_losses,
                "savePctg": save_pct,
                "goalsAgainstAvg": gaa,
                "shutouts": shutouts,
                "saves": saves,
                "shotsAgainst": shots_against,
                "goalsAgainst": goals_against,
                "timeOnIce": toi,
            }
        ],
    }


# ---------------------------------------------------------------------------
# Schedule / Score parsing
# ---------------------------------------------------------------------------


class TestParseScoreResponse:
    def test_basic_fields(self, fetcher: NHLFetcher) -> None:
        raw = _make_score_response()
        games = fetcher._parse_score_response(raw, "2026-01-15")
        assert len(games) == 1
        g = games[0]
        assert g["game_id"] == 2025020001
        assert g["season"] == 2026
        assert g["game_date"] == date(2026, 1, 15)
        assert g["home_team"] == "TOR"
        assert g["away_team"] == "MTL"
        assert g["home_score"] == 4
        assert g["away_score"] == 2
        assert g["venue"] == "Scotiabank Arena"
        assert g["game_type"] == "R"
        assert g["game_state"] == "OFF"
        assert g["period"] == 3
        assert g["home_shots"] == 35
        assert g["away_shots"] == 28

    def test_start_time_utc_parsed(self, fetcher: NHLFetcher) -> None:
        # The API's startTimeUTC (a full UTC instant, here the day AFTER the ET
        # game_date) is extracted tz-aware for the game-start guard.
        g = fetcher._parse_score_response(_make_score_response(), "2026-01-15")[0]
        assert g["game_start_utc"] == datetime(2026, 1, 16, 0, 0, tzinfo=UTC)

    def test_missing_start_time_utc_is_none(self, fetcher: NHLFetcher) -> None:
        raw = _make_score_response(start_time_utc=None)
        assert fetcher._parse_score_response(raw, "2026-01-15")[0]["game_start_utc"] is None

    def test_game_type_playoff(self, fetcher: NHLFetcher) -> None:
        raw = _make_score_response(game_type=3)
        g = fetcher._parse_score_response(raw, "2026-04-20")[0]
        assert g["game_type"] == "P"

    def test_game_type_preseason(self, fetcher: NHLFetcher) -> None:
        raw = _make_score_response(game_type=1)
        g = fetcher._parse_score_response(raw, "2025-10-01")[0]
        assert g["game_type"] == "PR"

    def test_unknown_game_type_defaults_to_regular(self, fetcher: NHLFetcher) -> None:
        raw = _make_score_response(game_type=99)
        g = fetcher._parse_score_response(raw, "2026-01-15")[0]
        assert g["game_type"] == "R"

    def test_missing_scores_for_future_game(self, fetcher: NHLFetcher) -> None:
        raw = _make_score_response(home_score=None, away_score=None)
        g = fetcher._parse_score_response(raw, "2026-02-15")[0]
        assert g["home_score"] is None
        assert g["away_score"] is None

    def test_missing_sog_for_future_game(self, fetcher: NHLFetcher) -> None:
        raw = _make_score_response(home_sog=None, away_sog=None)
        g = fetcher._parse_score_response(raw, "2026-02-15")[0]
        assert g["home_shots"] is None
        assert g["away_shots"] is None

    def test_missing_period_for_future_game(self, fetcher: NHLFetcher) -> None:
        raw = _make_score_response(period=None, game_state="FUT")
        g = fetcher._parse_score_response(raw, "2026-02-15")[0]
        assert g["period"] is None
        assert g["game_state"] == "FUT"

    def test_missing_venue(self, fetcher: NHLFetcher) -> None:
        raw = _make_score_response(venue=None)
        # venue key not added when None; verify no crash and result is None
        assert "venue" not in raw["games"][0]
        g = fetcher._parse_score_response(raw, "2026-01-15")[0]
        assert g["venue"] is None

    def test_season_extracted_from_api_field(self, fetcher: NHLFetcher) -> None:
        raw = _make_score_response(season=20242025)
        g = fetcher._parse_score_response(raw, "2025-03-10")[0]
        assert g["season"] == 2025

    def test_season_fallback_when_absent(self, fetcher: NHLFetcher) -> None:
        raw = _make_score_response(season=None)
        g = fetcher._parse_score_response(raw, "2026-01-15")[0]
        # Jan => same year
        assert g["season"] == 2026

    def test_empty_games_returns_empty_list(self, fetcher: NHLFetcher) -> None:
        games = fetcher._parse_score_response({"games": []}, "2026-01-15")
        assert games == []

    def test_skips_game_with_zero_id(self, fetcher: NHLFetcher) -> None:
        raw = _make_score_response(game_id=0)
        games = fetcher._parse_score_response(raw, "2026-01-15")
        assert games == []

    def test_invalid_date_uses_today(self, fetcher: NHLFetcher) -> None:
        raw = _make_score_response()
        games = fetcher._parse_score_response(raw, "not-a-date")
        assert len(games) == 1
        assert games[0]["game_date"] == date.today()

    def test_starter_ids_always_none(self, fetcher: NHLFetcher) -> None:
        """Score endpoint doesn't provide starter IDs; they are always None."""
        raw = _make_score_response()
        g = fetcher._parse_score_response(raw, "2026-01-15")[0]
        assert g["home_starter_id"] is None
        assert g["away_starter_id"] is None

    def test_multiple_games(self, fetcher: NHLFetcher) -> None:
        raw = _make_score_response()
        raw["games"].append(
            {
                "id": 2025020002,
                "homeTeam": {"abbrev": "BOS", "score": 3, "sog": 30},
                "awayTeam": {"abbrev": "NYR", "score": 1, "sog": 22},
                "gameType": 2,
                "gameState": "OFF",
                "season": 20252026,
                "period": 3,
                "venue": {"default": "TD Garden"},
            }
        )
        games = fetcher._parse_score_response(raw, "2026-01-15")
        assert len(games) == 2
        teams = {g["home_team"] for g in games}
        assert teams == {"TOR", "BOS"}


# ---------------------------------------------------------------------------
# Standings parsing
# ---------------------------------------------------------------------------


class TestParseStandings:
    def test_basic_fields(self, fetcher: NHLFetcher) -> None:
        raw = _make_standings_response()
        rows = fetcher._parse_standings(raw, 2026, date(2026, 1, 15))
        assert len(rows) == 1
        r = rows[0]
        assert r["season"] == 2026
        assert r["team"] == "TOR"
        assert r["as_of_date"] == date(2026, 1, 15)
        assert r["wins"] == 40
        assert r["losses"] == 20
        assert r["ot_losses"] == 5
        assert r["points"] == 85
        assert r["goal_diff"] == 30
        assert r["division"] == "ATL"
        assert r["conference"] == "E"
        assert r["games_played"] == 65
        assert r["regulation_wins"] == 32

    def test_negative_goal_diff(self, fetcher: NHLFetcher) -> None:
        raw = _make_standings_response(goal_diff=-15)
        rows = fetcher._parse_standings(raw, 2026, date(2026, 1, 15))
        assert rows[0]["goal_diff"] == -15

    def test_empty_standings_returns_empty_list(self, fetcher: NHLFetcher) -> None:
        rows = fetcher._parse_standings({"standings": []}, 2026, date(2026, 1, 15))
        assert rows == []

    def test_unknown_team_is_skipped(self, fetcher: NHLFetcher) -> None:
        """Teams not in TEAM_MAP (e.g. relocated teams) are skipped."""
        raw = _make_standings_response(team_abbrev="ARI")
        rows = fetcher._parse_standings(raw, 2026, date(2026, 1, 15))
        assert rows == []

    def test_multiple_teams(self, fetcher: NHLFetcher) -> None:
        raw = _make_standings_response()
        raw["standings"].append(
            {
                "teamAbbrev": {"default": "MTL"},
                "wins": 30,
                "losses": 30,
                "otLosses": 5,
                "points": 65,
                "goalDifferential": -10,
                "divisionAbbrev": "ATL",
                "conferenceAbbrev": "E",
                "gamesPlayed": 65,
                "regulationWins": 22,
            }
        )
        rows = fetcher._parse_standings(raw, 2026, date(2026, 1, 15))
        assert len(rows) == 2
        teams = {r["team"] for r in rows}
        assert teams == {"TOR", "MTL"}

    def test_defaults_for_missing_fields(self, fetcher: NHLFetcher) -> None:
        """Missing numeric fields default to 0."""
        raw = {
            "standings": [
                {
                    "teamAbbrev": {"default": "TOR"},
                }
            ]
        }
        rows = fetcher._parse_standings(raw, 2026, date(2026, 1, 15))
        assert len(rows) == 1
        r = rows[0]
        assert r["wins"] == 0
        assert r["losses"] == 0
        assert r["ot_losses"] == 0
        assert r["points"] == 0
        assert r["goal_diff"] == 0
        assert r["games_played"] == 0
        assert r["regulation_wins"] == 0


# ---------------------------------------------------------------------------
# Roster parsing
# ---------------------------------------------------------------------------


class TestParseRoster:
    def test_forward(self, fetcher: NHLFetcher) -> None:
        raw = _make_roster_response()
        players = fetcher._parse_roster(raw, "TOR", 2026)
        assert len(players) == 1
        p = players[0]
        assert p["season"] == 2026
        assert p["team"] == "TOR"
        assert p["player_id"] == 8478483
        assert p["full_name"] == "Auston Matthews"
        assert p["position"] == "C"
        assert p["shoots_catches"] == "L"
        assert p["jersey_number"] == 34
        assert p["status"] == "Active"

    def test_defenseman(self, fetcher: NHLFetcher) -> None:
        raw = _make_roster_response(
            player_id=8479318,
            first_name="Morgan",
            last_name="Rielly",
            position="D",
            shoots="L",
            jersey=44,
            group="defensemen",
        )
        players = fetcher._parse_roster(raw, "TOR", 2026)
        assert len(players) == 1
        assert players[0]["position"] == "D"

    def test_goalie(self, fetcher: NHLFetcher) -> None:
        raw = _make_roster_response(
            player_id=8477361,
            first_name="Joseph",
            last_name="Woll",
            position="G",
            shoots="L",
            jersey=60,
            group="goalies",
        )
        players = fetcher._parse_roster(raw, "TOR", 2026)
        assert len(players) == 1
        assert players[0]["position"] == "G"

    def test_missing_jersey_number(self, fetcher: NHLFetcher) -> None:
        raw = _make_roster_response(jersey=None)
        p = fetcher._parse_roster(raw, "TOR", 2026)[0]
        assert p["jersey_number"] is None

    def test_skips_player_with_zero_id(self, fetcher: NHLFetcher) -> None:
        raw = _make_roster_response(player_id=0)
        players = fetcher._parse_roster(raw, "TOR", 2026)
        assert players == []

    def test_empty_roster(self, fetcher: NHLFetcher) -> None:
        raw = {"forwards": [], "defensemen": [], "goalies": []}
        players = fetcher._parse_roster(raw, "TOR", 2026)
        assert players == []

    def test_multiple_groups_combined(self, fetcher: NHLFetcher) -> None:
        raw = {
            "forwards": [
                {
                    "id": 8478483,
                    "firstName": {"default": "Auston"},
                    "lastName": {"default": "Matthews"},
                    "positionCode": "C",
                    "shootsCatches": "L",
                    "sweaterNumber": 34,
                }
            ],
            "defensemen": [
                {
                    "id": 8479318,
                    "firstName": {"default": "Morgan"},
                    "lastName": {"default": "Rielly"},
                    "positionCode": "D",
                    "shootsCatches": "L",
                    "sweaterNumber": 44,
                }
            ],
            "goalies": [
                {
                    "id": 8477361,
                    "firstName": {"default": "Joseph"},
                    "lastName": {"default": "Woll"},
                    "positionCode": "G",
                    "shootsCatches": "L",
                    "sweaterNumber": 60,
                }
            ],
        }
        players = fetcher._parse_roster(raw, "TOR", 2026)
        assert len(players) == 3
        positions = {p["position"] for p in players}
        assert positions == {"C", "D", "G"}

    def test_name_with_missing_parts(self, fetcher: NHLFetcher) -> None:
        """firstName or lastName missing should still produce a name."""
        raw = _make_roster_response(first_name="", last_name="Matthews")
        p = fetcher._parse_roster(raw, "TOR", 2026)[0]
        assert p["full_name"] == "Matthews"


# ---------------------------------------------------------------------------
# Skater stats parsing
# ---------------------------------------------------------------------------


class TestParseSkaterStats:
    def test_basic_fields(self, fetcher: NHLFetcher) -> None:
        raw = _make_skater_stats_response()
        rows = fetcher._parse_skater_stats(raw, "TOR", 2026)
        assert len(rows) == 1
        s = rows[0]
        assert s["season"] == 2026
        assert s["player_id"] == 8478483
        assert s["team"] == "TOR"
        assert s["games_played"] == 60
        assert s["goals"] == 35
        assert s["assists"] == 30
        assert s["points"] == 65
        assert s["plus_minus"] == 15
        assert s["pim"] == 20
        assert s["shots"] == 250
        assert s["shooting_pct"] == pytest.approx(0.14)
        assert s["toi_per_game"] == pytest.approx(20.5)
        assert s["pp_goals"] == 12
        assert s["sh_goals"] == 1

    def test_skips_player_with_zero_id(self, fetcher: NHLFetcher) -> None:
        raw = _make_skater_stats_response(player_id=0)
        rows = fetcher._parse_skater_stats(raw, "TOR", 2026)
        assert rows == []

    def test_empty_skaters(self, fetcher: NHLFetcher) -> None:
        raw = {"skaters": [], "goalies": []}
        rows = fetcher._parse_skater_stats(raw, "TOR", 2026)
        assert rows == []

    def test_toi_none_when_missing(self, fetcher: NHLFetcher) -> None:
        raw = _make_skater_stats_response()
        raw["skaters"][0]["avgToi"] = None
        s = fetcher._parse_skater_stats(raw, "TOR", 2026)[0]
        assert s["toi_per_game"] is None

    def test_toi_non_numeric_becomes_none(self, fetcher: NHLFetcher) -> None:
        raw = _make_skater_stats_response()
        raw["skaters"][0]["avgToi"] = "20:30"
        s = fetcher._parse_skater_stats(raw, "TOR", 2026)[0]
        assert s["toi_per_game"] is None

    def test_multiple_skaters(self, fetcher: NHLFetcher) -> None:
        raw = _make_skater_stats_response()
        raw["skaters"].append(
            {
                "playerId": 8479318,
                "gamesPlayed": 70,
                "goals": 5,
                "assists": 40,
                "points": 45,
                "plusMinus": 10,
                "penaltyMinutes": 30,
                "shots": 100,
                "shootingPctg": 0.05,
                "avgToi": 22.0,
                "powerPlayGoals": 2,
                "shorthandedGoals": 0,
            }
        )
        rows = fetcher._parse_skater_stats(raw, "TOR", 2026)
        assert len(rows) == 2


# ---------------------------------------------------------------------------
# Goalie stats parsing
# ---------------------------------------------------------------------------


class TestParseGoalieStats:
    def test_basic_fields(self, fetcher: NHLFetcher) -> None:
        raw = _make_goalie_stats_response()
        rows = fetcher._parse_goalie_stats(raw, "TOR", 2026)
        assert len(rows) == 1
        g = rows[0]
        assert g["season"] == 2026
        assert g["player_id"] == 8477361
        assert g["team"] == "TOR"
        assert g["games_played"] == 50
        assert g["games_started"] == 48
        assert g["wins"] == 30
        assert g["losses"] == 15
        assert g["ot_losses"] == 5
        assert g["save_pct"] == pytest.approx(0.915)
        assert g["gaa"] == pytest.approx(2.55)
        assert g["shutouts"] == 4
        assert g["saves"] == 1400
        assert g["shots_against"] == 1530
        assert g["goals_against"] == 130
        assert g["toi"] == "2890:30"

    def test_skips_goalie_with_zero_id(self, fetcher: NHLFetcher) -> None:
        raw = _make_goalie_stats_response(player_id=0)
        rows = fetcher._parse_goalie_stats(raw, "TOR", 2026)
        assert rows == []

    def test_empty_goalies(self, fetcher: NHLFetcher) -> None:
        raw = {"skaters": [], "goalies": []}
        rows = fetcher._parse_goalie_stats(raw, "TOR", 2026)
        assert rows == []

    def test_multiple_goalies(self, fetcher: NHLFetcher) -> None:
        raw = _make_goalie_stats_response()
        raw["goalies"].append(
            {
                "playerId": 8479394,
                "gamesPlayed": 20,
                "gamesStarted": 18,
                "wins": 10,
                "losses": 8,
                "otLosses": 2,
                "savePctg": 0.900,
                "goalsAgainstAvg": 3.10,
                "shutouts": 1,
                "saves": 500,
                "shotsAgainst": 555,
                "goalsAgainst": 55,
                "timeOnIce": "1100:15",
            }
        )
        rows = fetcher._parse_goalie_stats(raw, "TOR", 2026)
        assert len(rows) == 2


# ---------------------------------------------------------------------------
# HTTP integration (mocked _get)
# ---------------------------------------------------------------------------


class TestFetchScheduleByDateHTTP:
    def test_calls_correct_endpoint(self, fetcher: NHLFetcher) -> None:
        with patch.object(fetcher, "_get", return_value={"games": []}) as mock_get:
            result = fetcher.fetch_schedule_by_date("2026-01-15")
        mock_get.assert_called_once_with("/v1/score/2026-01-15")
        assert result == []


class TestFetchStandingsHTTP:
    def test_calls_now_endpoint(self, fetcher: NHLFetcher) -> None:
        with patch.object(fetcher, "_get", return_value={"standings": []}) as mock_get:
            result = fetcher.fetch_standings(2026)
        mock_get.assert_called_once_with("/v1/standings/now")
        assert result == []

    def test_calls_date_endpoint_with_as_of(self, fetcher: NHLFetcher) -> None:
        with patch.object(fetcher, "_get", return_value={"standings": []}) as mock_get:
            fetcher.fetch_standings(2026, as_of=date(2026, 1, 15))
        mock_get.assert_called_once_with("/v1/standings/2026-01-15")


class TestFetchRosterHTTP:
    def test_calls_correct_endpoint(self, fetcher: NHLFetcher) -> None:
        with patch.object(
            fetcher, "_get", return_value={"forwards": [], "defensemen": [], "goalies": []}
        ) as mock_get:
            result = fetcher.fetch_roster("TOR", 2026)
        mock_get.assert_called_once_with("/v1/roster/TOR/20252026")
        assert result == []


class TestFetchSkaterStatsHTTP:
    def test_calls_correct_endpoint(self, fetcher: NHLFetcher) -> None:
        with patch.object(fetcher, "_get", return_value={"skaters": [], "goalies": []}) as mock_get:
            result = fetcher.fetch_skater_stats("TOR", 2026)
        mock_get.assert_called_once_with("/v1/club-stats/TOR/20252026/2")
        assert result == []


class TestFetchGoalieStatsHTTP:
    def test_calls_correct_endpoint(self, fetcher: NHLFetcher) -> None:
        with patch.object(fetcher, "_get", return_value={"skaters": [], "goalies": []}) as mock_get:
            result = fetcher.fetch_goalie_stats("TOR", 2026)
        mock_get.assert_called_once_with("/v1/club-stats/TOR/20252026/2")
        assert result == []


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


class TestErrorHandling:
    def test_http_error_propagates(self, fetcher: NHLFetcher) -> None:
        """_get raises httpx.HTTPStatusError on non-2xx; it should propagate."""
        mock_response = MagicMock()
        mock_response.status_code = 404
        mock_response.request = MagicMock()
        with patch.object(
            fetcher,
            "_get",
            side_effect=httpx.HTTPStatusError(
                "Not Found", request=mock_response.request, response=mock_response
            ),
        ):
            with pytest.raises(httpx.HTTPStatusError):
                fetcher.fetch_schedule_by_date("2099-01-01")

    def test_http_500_error_propagates(self, fetcher: NHLFetcher) -> None:
        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_response.request = MagicMock()
        with patch.object(
            fetcher,
            "_get",
            side_effect=httpx.HTTPStatusError(
                "Internal Server Error",
                request=mock_response.request,
                response=mock_response,
            ),
        ):
            with pytest.raises(httpx.HTTPStatusError):
                fetcher.fetch_standings(2026)

    def test_timeout_error_propagates(self, fetcher: NHLFetcher) -> None:
        with patch.object(
            fetcher,
            "_get",
            side_effect=httpx.TimeoutException("timed out"),
        ):
            with pytest.raises(httpx.TimeoutException):
                fetcher.fetch_roster("TOR", 2026)

    def test_connection_error_propagates(self, fetcher: NHLFetcher) -> None:
        with patch.object(
            fetcher,
            "_get",
            side_effect=httpx.ConnectError("connection refused"),
        ):
            with pytest.raises(httpx.ConnectError):
                fetcher.fetch_skater_stats("TOR", 2026)

    def test_empty_response_body(self, fetcher: NHLFetcher) -> None:
        """An empty dict response should return empty lists, not crash."""
        with patch.object(fetcher, "_get", return_value={}):
            assert fetcher.fetch_schedule_by_date("2026-01-15") == []

        with patch.object(fetcher, "_get", return_value={}):
            assert fetcher.fetch_standings(2026) == []

    def test_missing_games_key(self, fetcher: NHLFetcher) -> None:
        games = fetcher._parse_score_response({"other": "data"}, "2026-01-15")
        assert games == []

    def test_missing_standings_key(self, fetcher: NHLFetcher) -> None:
        rows = fetcher._parse_standings({"other": "data"}, 2026, date(2026, 1, 15))
        assert rows == []

    def test_missing_roster_groups(self, fetcher: NHLFetcher) -> None:
        players = fetcher._parse_roster({"other": "data"}, "TOR", 2026)
        assert players == []


# ---------------------------------------------------------------------------
# Context manager
# ---------------------------------------------------------------------------


class TestContextManager:
    def test_context_manager_closes_client(self) -> None:
        with patch("sibyl.domains.nhl.data.fetcher.httpx.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client_cls.return_value = mock_client
            with NHLFetcher() as f:
                assert f is not None
            mock_client.close.assert_called_once()

    def test_close_calls_client_close(self) -> None:
        with patch("sibyl.domains.nhl.data.fetcher.httpx.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client_cls.return_value = mock_client
            f = NHLFetcher()
            f.close()
            mock_client.close.assert_called_once()


# ---------------------------------------------------------------------------
# _get method (mocked httpx.Client)
# ---------------------------------------------------------------------------


class TestGetMethod:
    def test_get_returns_json(self) -> None:
        with patch("sibyl.domains.nhl.data.fetcher.httpx.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_resp = MagicMock()
            mock_resp.json.return_value = {"key": "value"}
            mock_client.get.return_value = mock_resp
            mock_client_cls.return_value = mock_client

            f = NHLFetcher()
            result = f._get("/v1/test")
            assert result == {"key": "value"}
            mock_resp.raise_for_status.assert_called_once()

    def test_get_raises_on_non_2xx(self) -> None:
        with patch("sibyl.domains.nhl.data.fetcher.httpx.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_resp = MagicMock()
            mock_resp.raise_for_status.side_effect = httpx.HTTPStatusError(
                "Bad", request=MagicMock(), response=mock_resp
            )
            mock_client.get.return_value = mock_resp
            mock_client_cls.return_value = mock_client

            f = NHLFetcher()
            with pytest.raises(httpx.HTTPStatusError):
                f._get("/v1/bad")

    def test_get_passes_params(self) -> None:
        with patch("sibyl.domains.nhl.data.fetcher.httpx.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_resp = MagicMock()
            mock_resp.json.return_value = {}
            mock_client.get.return_value = mock_resp
            mock_client_cls.return_value = mock_client

            f = NHLFetcher()
            f._get("/v1/test", params={"foo": "bar"})
            mock_client.get.assert_called_once_with("/v1/test", params={"foo": "bar"})


class TestScoreResponseSeasonFallback:
    """P0 regression: the api_season-missing fallback was a no-op ternary
    (both branches returned .year) — every Sep-Dec game that hit it got
    mislabeled with the calendar year instead of the season END year."""

    @staticmethod
    def _raw(date_str: str) -> dict:
        return {
            "games": [
                {
                    "id": 2026020001,
                    # NO "season" key → exercises the fallback branch
                    "homeTeam": {"abbrev": "TOR", "score": 3},
                    "awayTeam": {"abbrev": "BOS", "score": 2},
                    "gameType": 2,
                    "gameState": "OFF",
                }
            ]
        }

    def test_october_fallback_is_end_year(self) -> None:
        fetcher = NHLFetcher()
        games = fetcher._parse_score_response(self._raw("2026-10-15"), "2026-10-15")
        assert games[0]["season"] == 2027

    def test_september_preseason_fallback_is_end_year(self) -> None:
        fetcher = NHLFetcher()
        games = fetcher._parse_score_response(self._raw("2026-09-28"), "2026-09-28")
        assert games[0]["season"] == 2027

    def test_january_fallback_is_same_year(self) -> None:
        fetcher = NHLFetcher()
        games = fetcher._parse_score_response(self._raw("2027-01-15"), "2027-01-15")
        assert games[0]["season"] == 2027

    def test_api_season_field_still_wins(self) -> None:
        fetcher = NHLFetcher()
        raw = self._raw("2026-10-15")
        raw["games"][0]["season"] = 20262027
        games = fetcher._parse_score_response(raw, "2026-10-15")
        assert games[0]["season"] == 2027
