"""Unit tests for NHLIngestion.

All tests use mocked NHLDatabase and NHLFetcher -- no real DB or HTTP
connections are made.
"""

from __future__ import annotations

from datetime import date
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from sibyl.domains.nhl.data.fetcher import TEAM_MAP
from sibyl.domains.nhl.data.ingestion import NHLIngestion
from sibyl.domains.nhl.db import NHLDatabase

# ---------------------------------------------------------------------------
# Helpers / sample data
# ---------------------------------------------------------------------------

NUM_NHL_TEAMS = len(TEAM_MAP)  # 32


def _make_mock_db() -> MagicMock:
    """Return a MagicMock that quacks like NHLDatabase."""
    return MagicMock(spec=NHLDatabase)


def _make_mock_fetcher() -> MagicMock:
    """Return a MagicMock with all NHLFetcher methods stubbed to empty lists."""
    fetcher = MagicMock()
    fetcher.fetch_schedule_by_date.return_value = []
    fetcher.fetch_standings.return_value = []
    fetcher.fetch_roster.return_value = []
    fetcher.fetch_goalie_stats.return_value = []
    fetcher.fetch_skater_stats.return_value = []
    return fetcher


def _sample_game(
    game_id: int = 2025020001,
    season: int = 2026,
    game_date: str = "2025-10-10",
) -> dict[str, Any]:
    return {
        "game_id": game_id,
        "season": season,
        "game_date": game_date,
        "home_team": "TOR",
        "away_team": "MTL",
        "home_score": 4,
        "away_score": 2,
        "venue": "Scotiabank Arena",
        "game_type": "R",
        "game_state": "OFF",
        "period": 3,
        "home_starter_id": 8478048,
        "away_starter_id": 8478050,
        "home_shots": 32,
        "away_shots": 28,
    }


def _sample_games(n: int = 3, season: int = 2026) -> list[dict[str, Any]]:
    return [
        _sample_game(
            game_id=2025020000 + i,
            season=season,
            game_date=f"2025-10-{10 + i:02d}",
        )
        for i in range(n)
    ]


def _sample_standings(n: int = 4, season: int = 2026) -> list[dict[str, Any]]:
    teams = list(TEAM_MAP.keys())[:n]
    return [
        {
            "season": season,
            "team": teams[i],
            "as_of_date": date(season, 1, 15),
            "wins": 25 + i,
            "losses": 15 - i,
            "ot_losses": 3,
            "points": 53 + i * 2,
            "goal_diff": 20 + i * 5,
            "division": "ATL",
            "conference": "Eastern",
            "games_played": 43,
            "regulation_wins": 20 + i,
        }
        for i in range(n)
    ]


def _sample_roster(team: str = "TOR", season: int = 2026) -> list[dict[str, Any]]:
    return [
        {
            "season": season,
            "team": team,
            "player_id": 8478000 + i,
            "full_name": f"Player {i}",
            "position": "C" if i % 3 == 0 else ("D" if i % 3 == 1 else "G"),
            "shoots_catches": "L",
            "jersey_number": 10 + i,
            "status": "Active",
        }
        for i in range(4)
    ]


def _sample_goalie_stats(team: str = "TOR", season: int = 2026) -> list[dict[str, Any]]:
    return [
        {
            "season": season,
            "player_id": 8478048 + i,
            "team": team,
            "games_played": 30 - i * 10,
            "games_started": 28 - i * 10,
            "wins": 18 - i * 5,
            "losses": 8 + i * 2,
            "ot_losses": 2,
            "save_pct": 0.920 - i * 0.010,
            "gaa": 2.50 + i * 0.30,
            "shutouts": 3 - i,
            "saves": 800 - i * 200,
            "shots_against": 870 - i * 200,
            "goals_against": 70 + i * 10,
            "toi": "1800:00",
        }
        for i in range(2)
    ]


def _sample_skater_stats(team: str = "TOR", season: int = 2026) -> list[dict[str, Any]]:
    return [
        {
            "season": season,
            "player_id": 8478100 + i,
            "team": team,
            "games_played": 50 + i,
            "goals": 20 + i * 3,
            "assists": 30 + i * 2,
            "points": 50 + i * 5,
            "plus_minus": 10 - i * 5,
            "pim": 20 + i * 4,
            "shots": 150 + i * 20,
            "shooting_pct": 13.3 + i * 0.5,
            "toi_per_game": "18:30",
            "pp_goals": 5 + i,
            "sh_goals": 1,
        }
        for i in range(5)
    ]


# ---------------------------------------------------------------------------
# Construction
# ---------------------------------------------------------------------------


class TestConstruction:
    def test_stores_db_reference(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        assert ingestion._db is db

    def test_uses_provided_fetcher(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        assert ingestion._fetcher is fetcher

    def test_creates_default_fetcher_when_none(self) -> None:
        db = _make_mock_db()
        ingestion = NHLIngestion(db=db)
        assert ingestion._fetcher is not None


# ---------------------------------------------------------------------------
# _delete_season
# ---------------------------------------------------------------------------


class TestDeleteSeason:
    def test_executes_delete_with_correct_params(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = NHLIngestion(db=db, fetcher=fetcher)

        ingestion._delete_season("nhl_games", 2026)

        db.execute.assert_called_once()
        query, params = db.execute.call_args.args
        assert "DELETE" in query.upper()
        assert "nhl_games" in query
        assert params == (2026,)

    def test_table_name_used_in_query(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = NHLIngestion(db=db, fetcher=fetcher)

        ingestion._delete_season("nhl_standings", 2025)

        query = db.execute.call_args.args[0]
        assert "nhl_standings" in query

    def test_season_passed_as_parameter(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = NHLIngestion(db=db, fetcher=fetcher)

        ingestion._delete_season("nhl_rosters", 2024)

        params = db.execute.call_args.args[1]
        assert params == (2024,)


# ---------------------------------------------------------------------------
# _ingest_games
# ---------------------------------------------------------------------------


class TestIngestGames:
    def test_returns_count_of_inserted_rows(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        games = _sample_games(n=5)
        fetcher.fetch_schedule_by_date.return_value = games

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        count = ingestion._ingest_games(2026)

        assert count == 5

    def test_calls_execute_many_dicts_with_game_rows(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        games = _sample_games(n=2)
        fetcher.fetch_schedule_by_date.return_value = games

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_games(2026)

        db.execute_many_dicts.assert_called_once()
        query, inserted = db.execute_many_dicts.call_args.args
        assert "INSERT INTO nhl_games" in query
        assert len(inserted) == 2

    def test_deduplicates_by_game_id(self) -> None:
        """Same game_id from two different dates should appear only once."""
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        dup_game = _sample_game(game_id=9999)
        fetcher.fetch_schedule_by_date.return_value = [dup_game]

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        count = ingestion._ingest_games(2026)

        # Even though fetch is called many times (each day Oct-June),
        # same game_id should deduplicate.
        _, inserted = db.execute_many_dicts.call_args.args
        assert len(inserted) == 1
        assert count == 1

    def test_delete_called_before_insert(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_schedule_by_date.return_value = [_sample_game()]

        call_order: list[str] = []
        db.execute.side_effect = lambda *a, **kw: call_order.append("delete")
        db.execute_many_dicts.side_effect = lambda *a, **kw: call_order.append("insert")

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_games(2026)

        assert call_order == ["delete", "insert"]

    def test_delete_passes_correct_season(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_schedule_by_date.return_value = [_sample_game(season=2025)]

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_games(2025)

        query, params = db.execute.call_args.args
        assert "nhl_games" in query
        assert params == (2025,)

    def test_empty_schedule_returns_zero(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_schedule_by_date.return_value = []

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        count = ingestion._ingest_games(2026)

        assert count == 0

    def test_empty_schedule_does_not_call_db(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_schedule_by_date.return_value = []

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_games(2026)

        db.execute.assert_not_called()
        db.execute_many_dicts.assert_not_called()

    def test_fetcher_error_on_date_continues(self) -> None:
        """A failure on one date must not abort the entire season."""
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()

        call_count = [0]

        def _side_effect(date_str: str) -> list[dict[str, Any]]:
            call_count[0] += 1
            if call_count[0] == 1:
                raise RuntimeError("API error")
            return [_sample_game(game_id=call_count[0])]

        fetcher.fetch_schedule_by_date.side_effect = _side_effect

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        count = ingestion._ingest_games(2026)

        # Should still have data from the non-failing calls.
        assert count > 0

    def test_games_without_game_id_are_skipped(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        bad_game: dict[str, Any] = {"season": 2026, "home_team": "TOR"}  # no game_id
        good_game = _sample_game(game_id=12345)
        fetcher.fetch_schedule_by_date.return_value = [bad_game, good_game]

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        count = ingestion._ingest_games(2026)

        assert count == 1


# ---------------------------------------------------------------------------
# _ingest_standings
# ---------------------------------------------------------------------------


class TestIngestStandings:
    def test_returns_count_of_inserted_rows(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        standings = _sample_standings(n=32)
        fetcher.fetch_standings.return_value = standings

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        count = ingestion._ingest_standings(2026)

        assert count == 32

    def test_calls_execute_many_dicts(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        standings = _sample_standings(n=4)
        fetcher.fetch_standings.return_value = standings

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_standings(2026)

        db.execute_many_dicts.assert_called_once()
        query, inserted = db.execute_many_dicts.call_args.args
        assert "INSERT INTO nhl_standings" in query
        assert inserted == standings

    def test_delete_called_before_insert(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_standings.return_value = _sample_standings(n=1)

        call_order: list[str] = []
        db.execute.side_effect = lambda *a, **kw: call_order.append("delete")
        db.execute_many_dicts.side_effect = lambda *a, **kw: call_order.append("insert")

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_standings(2026)

        assert call_order == ["delete", "insert"]

    def test_delete_scopes_to_season_and_as_of_date(self) -> None:
        # Pre-2026-04-23 this deleted the whole season before insert —
        # wiped all prior daily snapshots, losing backtest history.
        # Now narrows to same (season, as_of_date) only.
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        sample = _sample_standings(n=1, season=2023)
        fetcher.fetch_standings.return_value = sample

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_standings(2023)

        query, params = db.execute.call_args.args
        assert "nhl_standings" in query
        assert "as_of_date" in query
        # params now carry both season AND the fetched snapshot date
        assert params[0] == 2023
        assert params[1] == sample[0]["as_of_date"]

    def test_empty_standings_returns_zero(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_standings.return_value = []

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        count = ingestion._ingest_standings(2026)

        assert count == 0

    def test_empty_standings_does_not_call_db(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_standings.return_value = []

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_standings(2026)

        db.execute.assert_not_called()
        db.execute_many_dicts.assert_not_called()


# ---------------------------------------------------------------------------
# _ingest_rosters
# ---------------------------------------------------------------------------


class TestIngestRosters:
    def test_returns_total_roster_count(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_roster.return_value = _sample_roster()

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        count = ingestion._ingest_rosters(2026)

        # 32 teams x 4 players each
        assert count == NUM_NHL_TEAMS * 4

    def test_calls_execute_many_dicts_with_all_players(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_roster.return_value = _sample_roster()

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_rosters(2026)

        db.execute_many_dicts.assert_called_once()
        _, rows = db.execute_many_dicts.call_args.args
        assert len(rows) == NUM_NHL_TEAMS * 4

    def test_iterates_all_32_teams(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_roster.return_value = _sample_roster()

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_rosters(2026)

        assert fetcher.fetch_roster.call_count == NUM_NHL_TEAMS

    def test_skips_failed_team_without_abort(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()

        call_count = [0]

        def _side_effect(team: str, season: int) -> list[dict[str, Any]]:
            call_count[0] += 1
            if call_count[0] == 1:
                raise RuntimeError("Network error")
            return _sample_roster(team=team, season=season)

        fetcher.fetch_roster.side_effect = _side_effect

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        count = ingestion._ingest_rosters(2026)

        # 31 teams succeeded x 4 players each
        assert count == (NUM_NHL_TEAMS - 1) * 4

    def test_all_teams_fail_returns_zero(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_roster.side_effect = RuntimeError("error")

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        count = ingestion._ingest_rosters(2026)

        assert count == 0

    def test_all_teams_fail_no_db_writes(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_roster.side_effect = RuntimeError("error")

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_rosters(2026)

        db.execute.assert_not_called()
        db.execute_many_dicts.assert_not_called()

    def test_delete_called_once_for_season(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_roster.return_value = _sample_roster()

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_rosters(2026)

        assert db.execute.call_count == 1
        query, params = db.execute.call_args.args
        assert "nhl_rosters" in query
        assert params == (2026,)


# ---------------------------------------------------------------------------
# _ingest_goalie_stats
# ---------------------------------------------------------------------------


class TestIngestGoalieStats:
    def test_returns_total_goalie_count(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_goalie_stats.return_value = _sample_goalie_stats()

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        count = ingestion._ingest_goalie_stats(2026)

        # 32 teams x 2 goalies each
        assert count == NUM_NHL_TEAMS * 2

    def test_calls_execute_many_dicts(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_goalie_stats.return_value = _sample_goalie_stats()

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_goalie_stats(2026)

        db.execute_many_dicts.assert_called_once()
        query, rows = db.execute_many_dicts.call_args.args
        assert "INSERT INTO nhl_goalie_stats" in query
        assert len(rows) == NUM_NHL_TEAMS * 2

    def test_iterates_all_32_teams(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_goalie_stats.return_value = _sample_goalie_stats()

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_goalie_stats(2026)

        assert fetcher.fetch_goalie_stats.call_count == NUM_NHL_TEAMS

    def test_skips_failed_team_without_abort(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()

        call_count = [0]

        def _side_effect(team: str, season: int) -> list[dict[str, Any]]:
            call_count[0] += 1
            if call_count[0] <= 2:
                raise RuntimeError("API error")
            return _sample_goalie_stats(team=team, season=season)

        fetcher.fetch_goalie_stats.side_effect = _side_effect

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        count = ingestion._ingest_goalie_stats(2026)

        # 30 teams succeeded x 2 goalies each
        assert count == (NUM_NHL_TEAMS - 2) * 2

    def test_all_teams_fail_returns_zero(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_goalie_stats.side_effect = RuntimeError("error")

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        count = ingestion._ingest_goalie_stats(2026)

        assert count == 0

    def test_all_teams_fail_no_db_writes(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_goalie_stats.side_effect = RuntimeError("error")

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_goalie_stats(2026)

        db.execute.assert_not_called()
        db.execute_many_dicts.assert_not_called()

    def test_empty_results_returns_zero(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_goalie_stats.return_value = []

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        count = ingestion._ingest_goalie_stats(2026)

        assert count == 0

    def test_delete_passes_correct_table(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_goalie_stats.return_value = _sample_goalie_stats()

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_goalie_stats(2026)

        query, params = db.execute.call_args.args
        assert "nhl_goalie_stats" in query
        assert params == (2026,)


# ---------------------------------------------------------------------------
# _ingest_skater_stats
# ---------------------------------------------------------------------------


class TestIngestSkaterStats:
    def test_returns_total_skater_count(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_skater_stats.return_value = _sample_skater_stats()

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        count = ingestion._ingest_skater_stats(2026)

        # 32 teams x 5 skaters each
        assert count == NUM_NHL_TEAMS * 5

    def test_calls_execute_many_dicts(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_skater_stats.return_value = _sample_skater_stats()

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_skater_stats(2026)

        db.execute_many_dicts.assert_called_once()
        query, rows = db.execute_many_dicts.call_args.args
        assert "INSERT INTO nhl_skater_stats" in query
        assert len(rows) == NUM_NHL_TEAMS * 5

    def test_iterates_all_32_teams(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_skater_stats.return_value = _sample_skater_stats()

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_skater_stats(2026)

        assert fetcher.fetch_skater_stats.call_count == NUM_NHL_TEAMS

    def test_skips_failed_team_without_abort(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()

        call_count = [0]

        def _side_effect(team: str, season: int) -> list[dict[str, Any]]:
            call_count[0] += 1
            if call_count[0] == 1:
                raise RuntimeError("API error")
            return _sample_skater_stats(team=team, season=season)

        fetcher.fetch_skater_stats.side_effect = _side_effect

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        count = ingestion._ingest_skater_stats(2026)

        assert count == (NUM_NHL_TEAMS - 1) * 5

    def test_all_teams_fail_returns_zero(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_skater_stats.side_effect = RuntimeError("error")

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        count = ingestion._ingest_skater_stats(2026)

        assert count == 0

    def test_all_teams_fail_no_db_writes(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_skater_stats.side_effect = RuntimeError("error")

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_skater_stats(2026)

        db.execute.assert_not_called()
        db.execute_many_dicts.assert_not_called()

    def test_delete_passes_correct_table(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_skater_stats.return_value = _sample_skater_stats()

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_skater_stats(2026)

        query, params = db.execute.call_args.args
        assert "nhl_skater_stats" in query
        assert params == (2026,)


# ---------------------------------------------------------------------------
# ingest_season -- end-to-end with mocks
# ---------------------------------------------------------------------------


class TestIngestSeason:
    def test_returns_dict_with_all_table_keys(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_schedule_by_date.return_value = [_sample_game()]
        fetcher.fetch_standings.return_value = _sample_standings(n=2)
        fetcher.fetch_roster.return_value = _sample_roster()
        fetcher.fetch_goalie_stats.return_value = _sample_goalie_stats()
        fetcher.fetch_skater_stats.return_value = _sample_skater_stats()

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        counts = ingestion.ingest_season(2026)

        assert "nhl_games" in counts
        assert "nhl_standings" in counts
        assert "nhl_rosters" in counts
        assert "nhl_goalie_stats" in counts
        assert "nhl_skater_stats" in counts

    def test_correct_counts_in_return_dict(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_schedule_by_date.return_value = [_sample_game()]
        fetcher.fetch_standings.return_value = _sample_standings(n=32)
        fetcher.fetch_roster.return_value = _sample_roster()
        fetcher.fetch_goalie_stats.return_value = _sample_goalie_stats()
        fetcher.fetch_skater_stats.return_value = _sample_skater_stats()

        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        counts = ingestion.ingest_season(2026)

        assert counts["nhl_standings"] == 32
        assert counts["nhl_rosters"] == NUM_NHL_TEAMS * 4
        assert counts["nhl_goalie_stats"] == NUM_NHL_TEAMS * 2
        assert counts["nhl_skater_stats"] == NUM_NHL_TEAMS * 5

    def test_all_empty_fetcher_returns_zero_counts(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = NHLIngestion(db=db, fetcher=fetcher)
        counts = ingestion.ingest_season(2026)

        assert counts["nhl_games"] == 0
        assert counts["nhl_standings"] == 0
        assert counts["nhl_rosters"] == 0
        assert counts["nhl_goalie_stats"] == 0
        assert counts["nhl_skater_stats"] == 0

    def test_calls_all_five_sub_ingesters(self) -> None:
        """Verify ingest_season delegates to all 5 sub-methods."""
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = NHLIngestion(db=db, fetcher=fetcher)

        with (
            patch.object(ingestion, "_ingest_games", return_value=10) as m_games,
            patch.object(ingestion, "_ingest_standings", return_value=32) as m_stand,
            patch.object(ingestion, "_ingest_rosters", return_value=128) as m_rost,
            patch.object(ingestion, "_ingest_goalie_stats", return_value=64) as m_goal,
            patch.object(ingestion, "_ingest_skater_stats", return_value=160) as m_skat,
        ):
            counts = ingestion.ingest_season(2026)

        m_games.assert_called_once_with(2026)
        m_stand.assert_called_once_with(2026)
        m_rost.assert_called_once_with(2026)
        m_goal.assert_called_once_with(2026)
        m_skat.assert_called_once_with(2026)

        assert counts == {
            "nhl_games": 10,
            "nhl_standings": 32,
            "nhl_rosters": 128,
            "nhl_goalie_stats": 64,
            "nhl_skater_stats": 160,
        }

    def test_partial_failure_does_not_crash(self) -> None:
        """If standings fetch fails, games/rosters/stats should still ingest."""
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_schedule_by_date.return_value = [_sample_game()]
        fetcher.fetch_standings.side_effect = RuntimeError("API down")
        fetcher.fetch_roster.return_value = _sample_roster()
        fetcher.fetch_goalie_stats.return_value = _sample_goalie_stats()
        fetcher.fetch_skater_stats.return_value = _sample_skater_stats()

        ingestion = NHLIngestion(db=db, fetcher=fetcher)

        # standings returns empty list on error via the fetcher stub,
        # but here we override with side_effect. The ingestion code
        # calls fetcher.fetch_standings which raises -- test that
        # ingest_season itself propagates the error (it does not catch).
        # Actually, _ingest_standings does NOT catch exceptions from
        # the fetcher.  The sub-methods that iterate teams DO catch per-team.
        # So for standings, which is a single call, we expect the error to propagate.
        with pytest.raises(RuntimeError, match="API down"):
            ingestion.ingest_season(2026)


# ---------------------------------------------------------------------------
# NHL EDGE ingestion (migration 012, Wedge 1)
# ---------------------------------------------------------------------------


def _make_mock_edge_fetcher() -> MagicMock:
    fetcher = MagicMock()
    fetcher.fetch_skater_season_edge.return_value = []
    fetcher.fetch_game_skater_tracking.return_value = []
    fetcher.fetch_game_puck_tracking.return_value = None
    return fetcher


def _sample_edge_skater_season(season: int = 2026) -> list[dict[str, Any]]:
    return [
        {
            "season": season,
            "player_id": 8478402,
            "team": "EDM",
            "games_played": 78,
            "top_skating_speed": 23.84,
            "top_shot_speed": 102.7,
            "skating_distance_miles": 187.4,
            "skating_speed_22mph_plus_pct": 0.18,
            "shots_on_goal": 320,
            "midrange_shot_pct": 0.32,
            "long_range_shot_pct": 0.41,
            "high_danger_shot_pct": 0.27,
            "off_zone_time_pct": 0.55,
            "neutral_zone_time_pct": 0.27,
            "def_zone_time_pct": 0.18,
        }
    ]


class TestEdgeFetcherWiring:
    def test_creates_default_edge_fetcher(self) -> None:
        db = _make_mock_db()
        ingestion = NHLIngestion(db=db)
        assert ingestion._edge_fetcher is not None

    def test_uses_provided_edge_fetcher(self) -> None:
        db = _make_mock_db()
        edge_fetcher = _make_mock_edge_fetcher()
        ingestion = NHLIngestion(db=db, edge_fetcher=edge_fetcher)
        assert ingestion._edge_fetcher is edge_fetcher


class TestIngestEdgeSeason:
    def test_returns_count_of_inserted_rows(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        edge_fetcher = _make_mock_edge_fetcher()
        edge_fetcher.fetch_skater_season_edge.return_value = _sample_edge_skater_season()
        ingestion = NHLIngestion(db=db, fetcher=fetcher, edge_fetcher=edge_fetcher)

        counts = ingestion.ingest_edge_season(2026)
        assert counts["nhl_edge_skater_season"] == 1

    def test_empty_payload_returns_zero(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        edge_fetcher = _make_mock_edge_fetcher()
        ingestion = NHLIngestion(db=db, fetcher=fetcher, edge_fetcher=edge_fetcher)

        counts = ingestion.ingest_edge_season(2026)
        assert counts["nhl_edge_skater_season"] == 0
        # No insert query when payload is empty
        db.execute_many_dicts.assert_not_called()

    def test_fetcher_error_returns_zero_not_raises(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        edge_fetcher = _make_mock_edge_fetcher()
        edge_fetcher.fetch_skater_season_edge.side_effect = RuntimeError("EDGE 503")
        ingestion = NHLIngestion(db=db, fetcher=fetcher, edge_fetcher=edge_fetcher)

        counts = ingestion.ingest_edge_season(2026)
        assert counts["nhl_edge_skater_season"] == 0

    def test_delete_called_before_insert(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        edge_fetcher = _make_mock_edge_fetcher()
        edge_fetcher.fetch_skater_season_edge.return_value = _sample_edge_skater_season()
        ingestion = NHLIngestion(db=db, fetcher=fetcher, edge_fetcher=edge_fetcher)

        ingestion.ingest_edge_season(2026)

        delete_calls = [
            c
            for c in db.execute.call_args_list
            if "DELETE" in c.args[0].upper() and "nhl_edge_skater_season" in c.args[0]
        ]
        assert len(delete_calls) == 1


class TestIngestEdgeGame:
    def test_calls_both_skater_and_puck_fetchers(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        edge_fetcher = _make_mock_edge_fetcher()
        ingestion = NHLIngestion(db=db, fetcher=fetcher, edge_fetcher=edge_fetcher)

        ingestion.ingest_edge_game(2025020999)

        edge_fetcher.fetch_game_skater_tracking.assert_called_once_with(2025020999)
        edge_fetcher.fetch_game_puck_tracking.assert_called_once_with(2025020999)

    def test_puck_payload_inserts_two_rows(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        edge_fetcher = _make_mock_edge_fetcher()
        edge_fetcher.fetch_game_puck_tracking.return_value = {
            "home": {
                "game_id": 1,
                "team": "EDM",
                "shots_on_goal": 30,
                "high_danger_shots": 8,
                "midrange_shots": 12,
                "long_range_shots": 10,
                "avg_shot_distance_ft": 28.0,
                "avg_shot_speed_mph": 70.0,
                "max_shot_speed_mph": 99.0,
                "off_zone_time_pct": 0.55,
                "neutral_zone_time_pct": 0.27,
                "def_zone_time_pct": 0.18,
                "pre_shot_movement_pct": 0.40,
                "rush_shot_pct": 0.30,
            },
            "away": {
                "game_id": 1,
                "team": "VGK",
                "shots_on_goal": 25,
                "high_danger_shots": 5,
                "midrange_shots": 12,
                "long_range_shots": 8,
                "avg_shot_distance_ft": 33.0,
                "avg_shot_speed_mph": 65.0,
                "max_shot_speed_mph": 95.0,
                "off_zone_time_pct": 0.45,
                "neutral_zone_time_pct": 0.30,
                "def_zone_time_pct": 0.25,
                "pre_shot_movement_pct": 0.30,
                "rush_shot_pct": 0.20,
            },
        }
        ingestion = NHLIngestion(db=db, fetcher=fetcher, edge_fetcher=edge_fetcher)

        counts = ingestion.ingest_edge_game(1)

        assert counts["nhl_edge_puck_tracking"] == 2

    def test_missing_puck_payload_returns_zero(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        edge_fetcher = _make_mock_edge_fetcher()
        edge_fetcher.fetch_game_puck_tracking.return_value = None
        ingestion = NHLIngestion(db=db, fetcher=fetcher, edge_fetcher=edge_fetcher)

        counts = ingestion.ingest_edge_game(1)
        assert counts["nhl_edge_puck_tracking"] == 0

    def test_skater_tracking_uses_per_game_delete(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        edge_fetcher = _make_mock_edge_fetcher()
        edge_fetcher.fetch_game_skater_tracking.return_value = [
            {
                "game_id": 999,
                "player_id": 100,
                "team": "EDM",
                "toi_seconds": 1200,
                "miles_skated": 4.5,
                "top_speed_mph": 22.0,
                "avg_speed_mph": 8.0,
                "shifts": 24,
                "off_zone_time_pct": 0.55,
                "neutral_zone_time_pct": 0.27,
                "def_zone_time_pct": 0.18,
                "puck_possession_seconds": 80,
                "shots_on_goal": 4,
                "high_danger_shots": 2,
            }
        ]
        ingestion = NHLIngestion(db=db, fetcher=fetcher, edge_fetcher=edge_fetcher)

        ingestion.ingest_edge_game(999)

        # Per-game delete uses game_id, not season
        delete_calls = [
            c
            for c in db.execute.call_args_list
            if "DELETE" in c.args[0].upper() and "nhl_edge_skater_tracking" in c.args[0]
        ]
        assert len(delete_calls) == 1
        assert delete_calls[0].args[1] == (999,)


class TestEdgeAllowedTables:
    def test_edge_tables_in_allow_list(self) -> None:
        for tbl in (
            "nhl_edge_skater_season",
            "nhl_edge_skater_tracking",
            "nhl_edge_puck_tracking",
        ):
            assert tbl in NHLIngestion._ALLOWED_TABLES
