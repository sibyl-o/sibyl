"""Unit tests for MLBIngestion.

All tests use mocked MLBDatabase and MLBFetcher — no real DB or HTTP
connections are made.
"""

from __future__ import annotations

from datetime import date
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from sibyl.domains.mlb.data.ingestion import MLBIngestion
from sibyl.domains.mlb.db import MLBDatabase

# ---------------------------------------------------------------------------
# Helpers / sample data
# ---------------------------------------------------------------------------


def _make_mock_db() -> MagicMock:
    """Return a MagicMock that quacks like MLBDatabase."""
    db = MagicMock(spec=MLBDatabase)
    return db


def _make_mock_fetcher() -> MagicMock:
    """Return a MagicMock with all MLBFetcher methods stubbed to empty lists."""
    fetcher = MagicMock()
    fetcher.fetch_schedule.return_value = []
    fetcher.fetch_standings.return_value = []
    fetcher.fetch_roster.return_value = []
    return fetcher


def _sample_games(n: int = 2, season: int = 2025) -> list[dict[str, Any]]:
    return [
        {
            "game_id": 700000 + i,
            "season": season,
            "game_date": date(season, 4, 1 + i),
            "home_team": "NYY",
            "away_team": "BOS",
            "home_score": 5,
            "away_score": 3,
            "venue": "Yankee Stadium",
            "day_night": "N",
            "home_starter_id": 592789,
            "away_starter_id": 605400,
            "doubleheader": "N",
            "game_number": 1,
            "status": "Final",
            "series_game_number": 1,
            "series_length": 3,
        }
        for i in range(n)
    ]


def _sample_standings(n: int = 2, season: int = 2025) -> list[dict[str, Any]]:
    teams = ["NYY", "BOS", "TOR", "TBR", "BAL"]
    return [
        {
            "season": season,
            "team": teams[i % len(teams)],
            "as_of_date": date(season, 10, 1),
            "wins": 90 - i * 3,
            "losses": 72 + i * 3,
            "run_diff": 50 - i * 10,
            "division": "ALEA",
            "league": "AL",
            "games_back": float(i * 3),
        }
        for i in range(n)
    ]


def _sample_roster(team_abbrev: str = "NYY", season: int = 2025) -> list[dict[str, Any]]:
    return [
        {
            "season": season,
            "team": team_abbrev,
            "player_id": 592789 + i,
            "full_name": f"Player {i}",
            "position": "P",
            "bats": "R",
            "throws": "R",
            "status": "Active",
        }
        for i in range(3)
    ]


# ---------------------------------------------------------------------------
# Construction
# ---------------------------------------------------------------------------


class TestConstruction:
    def test_uses_provided_fetcher(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        assert ingestion._fetcher is fetcher

    def test_creates_default_fetcher_when_none(self) -> None:
        db = _make_mock_db()
        ingestion = MLBIngestion(db=db)
        # A real MLBFetcher is created — just check it's not None.
        assert ingestion._fetcher is not None

    def test_stores_db_reference(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        assert ingestion._db is db


# ---------------------------------------------------------------------------
# _ingest_games
# ---------------------------------------------------------------------------


class TestIngestGames:
    def test_returns_count_of_inserted_rows(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        games = _sample_games(n=3)
        fetcher.fetch_schedule.return_value = games

        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        count = ingestion._ingest_games(2025)

        assert count == 3

    def test_calls_execute_many_dicts_with_game_rows(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        games = _sample_games(n=2)
        fetcher.fetch_schedule.return_value = games

        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_games(2025)

        db.execute_many_dicts.assert_called_once()
        call_args = db.execute_many_dicts.call_args
        _, inserted = call_args.args[0], call_args.args[1]
        assert inserted == games

    def test_delete_called_before_insert(self) -> None:
        """DELETE must be called before execute_many_dicts to ensure idempotency."""
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_schedule.return_value = _sample_games(n=1)

        call_order: list[str] = []
        db.execute.side_effect = lambda *a, **kw: call_order.append("delete")
        db.execute_many_dicts.side_effect = lambda *a, **kw: call_order.append("insert")

        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_games(2025)

        assert call_order == ["delete", "insert"], (
            f"Expected delete before insert, got: {call_order}"
        )

    def test_delete_passes_correct_season(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_schedule.return_value = _sample_games(n=1, season=2024)

        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_games(2024)

        delete_call = db.execute.call_args
        assert delete_call is not None
        query, params = delete_call.args
        assert "mlb_games" in query
        assert "DELETE" in query.upper()
        assert params == (2024,)

    def test_empty_schedule_returns_zero(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_schedule.return_value = []

        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        count = ingestion._ingest_games(2025)

        assert count == 0

    def test_empty_schedule_does_not_call_db(self) -> None:
        """No DB writes when fetcher returns empty list."""
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_schedule.return_value = []

        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_games(2025)

        db.execute.assert_not_called()
        db.execute_many_dicts.assert_not_called()

    def test_fetcher_called_with_correct_season(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_schedule.return_value = []

        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_games(2023)

        fetcher.fetch_schedule.assert_called_once_with(2023)


# ---------------------------------------------------------------------------
# _ingest_standings
# ---------------------------------------------------------------------------


class TestIngestStandings:
    def test_returns_count_of_inserted_rows(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        standings = _sample_standings(n=5)
        fetcher.fetch_standings.return_value = standings

        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        count = ingestion._ingest_standings(2025)

        assert count == 5

    def test_calls_execute_many_dicts(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        standings = _sample_standings(n=2)
        fetcher.fetch_standings.return_value = standings

        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_standings(2025)

        db.execute_many_dicts.assert_called_once()
        _, inserted = db.execute_many_dicts.call_args.args
        assert inserted == standings

    def test_delete_called_before_insert(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_standings.return_value = _sample_standings(n=1)

        call_order: list[str] = []
        db.execute.side_effect = lambda *a, **kw: call_order.append("delete")
        db.execute_many_dicts.side_effect = lambda *a, **kw: call_order.append("insert")

        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_standings(2025)

        assert call_order == ["delete", "insert"]

    def test_delete_passes_correct_table_and_season(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_standings.return_value = _sample_standings(n=1, season=2022)

        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_standings(2022)

        query, params = db.execute.call_args.args
        assert "mlb_standings" in query
        assert params == (2022,)

    def test_empty_standings_returns_zero(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_standings.return_value = []

        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        count = ingestion._ingest_standings(2025)

        assert count == 0

    def test_empty_standings_does_not_call_db(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_standings.return_value = []

        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_standings(2025)

        db.execute.assert_not_called()
        db.execute_many_dicts.assert_not_called()


# ---------------------------------------------------------------------------
# _ingest_rosters
# ---------------------------------------------------------------------------


class TestIngestRosters:
    def test_returns_total_roster_count(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        # Return 3 players for every team call.
        fetcher.fetch_roster.return_value = _sample_roster()

        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        count = ingestion._ingest_rosters(2025)

        # 30 teams × 3 players each.
        assert count == 30 * 3

    def test_calls_execute_many_dicts_with_all_players(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_roster.return_value = _sample_roster()

        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_rosters(2025)

        db.execute_many_dicts.assert_called_once()
        _, rows = db.execute_many_dicts.call_args.args
        assert len(rows) == 90  # 30 teams × 3

    def test_skips_failed_team_without_abort(self) -> None:
        """A single team roster failure should not stop other teams."""
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()

        # Raise for the first call, succeed for all subsequent ones.
        call_count = 0

        def fetch_roster_side_effect(team_id: int, season: int) -> list[dict[str, Any]]:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("Network error")
            return _sample_roster()

        fetcher.fetch_roster.side_effect = fetch_roster_side_effect

        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        count = ingestion._ingest_rosters(2025)

        # 29 teams succeeded × 3 players.
        assert count == 29 * 3

    def test_all_teams_fail_returns_zero(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_roster.side_effect = RuntimeError("error")

        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        count = ingestion._ingest_rosters(2025)

        assert count == 0

    def test_all_teams_fail_no_db_writes(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_roster.side_effect = RuntimeError("error")

        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_rosters(2025)

        db.execute.assert_not_called()
        db.execute_many_dicts.assert_not_called()

    def test_delete_called_once_for_season(self) -> None:
        """Only one DELETE should fire for the whole season (all teams share one table)."""
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_roster.return_value = _sample_roster()

        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_rosters(2025)

        # execute() is called for the single DELETE on mlb_rosters.
        assert db.execute.call_count == 1
        query, params = db.execute.call_args.args
        assert "mlb_rosters" in query
        assert params == (2025,)


# ---------------------------------------------------------------------------
# _ingest_batting_stats / _ingest_pitching_stats stubs
# ---------------------------------------------------------------------------


class TestBattingPitchingStubs:
    def test_batting_stub_returns_zero(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        assert ingestion._ingest_batting_stats(2025) == 0

    def test_pitching_stub_returns_zero(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        assert ingestion._ingest_pitching_stats(2025) == 0

    def test_batting_stub_no_db_calls(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_batting_stats(2025)
        db.execute.assert_not_called()
        db.execute_many_dicts.assert_not_called()

    def test_pitching_stub_no_db_calls(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        ingestion._ingest_pitching_stats(2025)
        db.execute.assert_not_called()
        db.execute_many_dicts.assert_not_called()


# ---------------------------------------------------------------------------
# ingest_season — end-to-end with mocks
# ---------------------------------------------------------------------------


class TestIngestSeason:
    def test_returns_dict_with_all_table_keys(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_schedule.return_value = _sample_games(n=2)
        fetcher.fetch_standings.return_value = _sample_standings(n=5)
        fetcher.fetch_roster.return_value = _sample_roster()

        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        counts = ingestion.ingest_season(2025)

        assert "mlb_games" in counts
        assert "mlb_standings" in counts
        assert "mlb_rosters" in counts
        assert "mlb_batting_stats" in counts
        assert "mlb_pitching_stats" in counts

    def test_correct_counts_in_return_dict(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        fetcher.fetch_schedule.return_value = _sample_games(n=4)
        fetcher.fetch_standings.return_value = _sample_standings(n=30)
        fetcher.fetch_roster.return_value = _sample_roster()

        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        counts = ingestion.ingest_season(2025)

        assert counts["mlb_games"] == 4
        assert counts["mlb_standings"] == 30
        assert counts["mlb_rosters"] == 30 * 3
        assert counts["mlb_batting_stats"] == 0
        assert counts["mlb_pitching_stats"] == 0

    def test_no_statcast_key_when_include_statcast_false(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        counts = ingestion.ingest_season(2025, include_statcast=False)
        assert "mlb_statcast" not in counts

    def test_statcast_key_present_when_include_statcast_true(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = MLBIngestion(db=db, fetcher=fetcher)

        with patch.object(ingestion, "_ingest_statcast", return_value=150):
            counts = ingestion.ingest_season(2025, include_statcast=True)

        assert "mlb_statcast" in counts
        assert counts["mlb_statcast"] == 150

    def test_statcast_import_error_returns_zero_no_crash(self) -> None:
        """ImportError from pybaseball must be caught; mlb_statcast = 0."""
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = MLBIngestion(db=db, fetcher=fetcher)

        with patch.object(
            ingestion,
            "_ingest_statcast",
            side_effect=ImportError("pybaseball not installed"),
        ):
            counts = ingestion.ingest_season(2025, include_statcast=True)

        assert counts["mlb_statcast"] == 0

    def test_statcast_not_called_when_flag_false(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = MLBIngestion(db=db, fetcher=fetcher)

        with patch.object(ingestion, "_ingest_statcast") as mock_sc:
            ingestion.ingest_season(2025, include_statcast=False)

        mock_sc.assert_not_called()

    def test_all_empty_fetcher_returns_zero_counts(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        counts = ingestion.ingest_season(2025)

        assert counts["mlb_games"] == 0
        assert counts["mlb_standings"] == 0
        assert counts["mlb_rosters"] == 0


# ---------------------------------------------------------------------------
# _ingest_statcast (mocked StatcastFetcher)
# ---------------------------------------------------------------------------


class TestIngestStatcast:
    def _make_batting_df(self) -> Any:
        import pandas as pd

        return pd.DataFrame(
            {
                "IDfg": [1234, 5678],
                "Team": ["NYY", "BOS"],
                "G": [150, 145],
                "PA": [600, 580],
                "AB": [540, 520],
                "H": [160, 145],
                "2B": [30, 25],
                "3B": [2, 3],
                "HR": [40, 30],
                "RBI": [100, 90],
                "BB": [60, 55],
                "SO": [120, 115],
                "SB": [10, 8],
                "AVG": [0.296, 0.279],
                "OBP": [0.380, 0.360],
                "SLG": [0.550, 0.490],
                "OPS": [0.930, 0.850],
            }
        )

    def _make_pitching_df(self) -> Any:
        import pandas as pd

        return pd.DataFrame(
            {
                "IDfg": [9001, 9002],
                "Team": ["NYY", "LAD"],
                "G": [32, 30],
                "GS": [32, 30],
                "IP": [200.1, 185.0],
                "W": [15, 12],
                "L": [5, 8],
                "ERA": [2.50, 3.10],
                "WHIP": [1.05, 1.15],
                "K/9": [10.5, 9.8],
                "BB/9": [2.1, 2.8],
                "HR/9": [0.9, 1.1],
                "FIP": [2.80, 3.20],
            }
        )

    def test_returns_batting_plus_pitching_count(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = MLBIngestion(db=db, fetcher=fetcher)

        mock_sc = MagicMock()
        mock_sc.fetch_batting_advanced.return_value = self._make_batting_df()
        mock_sc.fetch_pitching_advanced.return_value = self._make_pitching_df()

        # StatcastFetcher is a deferred import inside _ingest_statcast, so we
        # patch it at the source module rather than the ingestion module.
        with patch(
            "sibyl.domains.mlb.data.statcast.StatcastFetcher",
            return_value=mock_sc,
        ):
            count = ingestion._ingest_statcast(2025)

        assert count == 4  # 2 batting + 2 pitching

    def test_deletes_batting_and_pitching_tables(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = MLBIngestion(db=db, fetcher=fetcher)

        mock_sc = MagicMock()
        mock_sc.fetch_batting_advanced.return_value = self._make_batting_df()
        mock_sc.fetch_pitching_advanced.return_value = self._make_pitching_df()

        with patch(
            "sibyl.domains.mlb.data.statcast.StatcastFetcher",
            return_value=mock_sc,
        ):
            ingestion._ingest_statcast(2025)

        deleted_tables = [c.args[0] for c in db.execute.call_args_list]
        assert any("mlb_batting_stats" in q for q in deleted_tables)
        assert any("mlb_pitching_stats" in q for q in deleted_tables)

    def test_empty_batting_df_skips_batting_insert(self) -> None:
        import pandas as pd

        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = MLBIngestion(db=db, fetcher=fetcher)

        mock_sc = MagicMock()
        mock_sc.fetch_batting_advanced.return_value = pd.DataFrame()
        mock_sc.fetch_pitching_advanced.return_value = self._make_pitching_df()

        with patch(
            "sibyl.domains.mlb.data.statcast.StatcastFetcher",
            return_value=mock_sc,
        ):
            count = ingestion._ingest_statcast(2025)

        assert count == 2  # only pitching rows
        deleted_tables = [c.args[0] for c in db.execute.call_args_list]
        assert not any("mlb_batting_stats" in q for q in deleted_tables)

    def test_empty_pitching_df_skips_pitching_insert(self) -> None:
        import pandas as pd

        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = MLBIngestion(db=db, fetcher=fetcher)

        mock_sc = MagicMock()
        mock_sc.fetch_batting_advanced.return_value = self._make_batting_df()
        mock_sc.fetch_pitching_advanced.return_value = pd.DataFrame()

        with patch(
            "sibyl.domains.mlb.data.statcast.StatcastFetcher",
            return_value=mock_sc,
        ):
            count = ingestion._ingest_statcast(2025)

        assert count == 2  # only batting rows
        deleted_tables = [c.args[0] for c in db.execute.call_args_list]
        assert not any("mlb_pitching_stats" in q for q in deleted_tables)

    def test_both_empty_returns_zero(self) -> None:
        import pandas as pd

        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = MLBIngestion(db=db, fetcher=fetcher)

        mock_sc = MagicMock()
        mock_sc.fetch_batting_advanced.return_value = pd.DataFrame()
        mock_sc.fetch_pitching_advanced.return_value = pd.DataFrame()

        with patch(
            "sibyl.domains.mlb.data.statcast.StatcastFetcher",
            return_value=mock_sc,
        ):
            count = ingestion._ingest_statcast(2025)

        assert count == 0
        db.execute.assert_not_called()

    def test_missing_batting_column_raises_schema_drift_error(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = MLBIngestion(db=db, fetcher=fetcher)

        bad_batting = self._make_batting_df().drop(columns=["OPS"])
        mock_sc = MagicMock()
        mock_sc.fetch_batting_advanced.return_value = bad_batting
        mock_sc.fetch_pitching_advanced.return_value = self._make_pitching_df()

        with (
            patch(
                "sibyl.domains.mlb.data.statcast.StatcastFetcher",
                return_value=mock_sc,
            ),
            pytest.raises(ValueError, match="schema drift"),
        ):
            ingestion._ingest_statcast(2025)

    def test_missing_pitching_column_raises_schema_drift_error(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = MLBIngestion(db=db, fetcher=fetcher)

        bad_pitching = self._make_pitching_df().drop(columns=["FIP"])
        mock_sc = MagicMock()
        mock_sc.fetch_batting_advanced.return_value = self._make_batting_df()
        mock_sc.fetch_pitching_advanced.return_value = bad_pitching

        with (
            patch(
                "sibyl.domains.mlb.data.statcast.StatcastFetcher",
                return_value=mock_sc,
            ),
            pytest.raises(ValueError, match="schema drift"),
        ):
            ingestion._ingest_statcast(2025)


# ---------------------------------------------------------------------------
# execute_many_dicts on MLBDatabase
# ---------------------------------------------------------------------------


class TestExecuteManyDicts:
    """Verify the new execute_many_dicts method on MLBDatabase."""

    def _make_db_with_mock_conn(self) -> tuple[MLBDatabase, MagicMock, MagicMock]:
        db = MLBDatabase()
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value.__enter__ = MagicMock(return_value=mock_cursor)
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
        mock_pool.getconn.return_value = mock_conn
        db._pool = mock_pool
        return db, mock_conn, mock_cursor

    def test_empty_list_is_noop(self) -> None:
        db = MLBDatabase()
        with patch.object(db, "_get_pool") as mock_pool:
            db.execute_many_dicts("INSERT INTO t VALUES (%(x)s)", [])
        mock_pool.assert_not_called()

    def test_calls_execute_for_each_dict(self) -> None:
        db, mock_conn, mock_cursor = self._make_db_with_mock_conn()
        rows = [{"game_id": 1, "season": 2025}, {"game_id": 2, "season": 2025}]
        db.execute_many_dicts(
            "INSERT INTO mlb_games (game_id, season) VALUES (%(game_id)s, %(season)s)",
            rows,
        )
        assert mock_cursor.execute.call_count == 2
        mock_conn.commit.assert_called_once()

    def test_passes_dict_params_to_each_execute(self) -> None:
        db, mock_conn, mock_cursor = self._make_db_with_mock_conn()
        row = {"x": 42}
        db.execute_many_dicts("SELECT %(x)s", [row])
        mock_cursor.execute.assert_called_once_with("SELECT %(x)s", row)

    def test_commits_once_after_all_rows(self) -> None:
        db, mock_conn, mock_cursor = self._make_db_with_mock_conn()
        rows = [{"v": i} for i in range(5)]
        db.execute_many_dicts("SELECT %(v)s", rows)
        mock_conn.commit.assert_called_once()
