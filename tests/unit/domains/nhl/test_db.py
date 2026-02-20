"""Unit tests for NHLDatabase.

All tests mock out the connection pool -- no real DB connection is made.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pandas as pd

from sibyl.domains.nhl.db import NHLDatabase


class TestConstruction:
    def test_default_config(self) -> None:
        db = NHLDatabase()
        assert db._host == "localhost"
        assert db._port == 5544
        assert db._dbname == "devdb01"
        assert db._pool is None

    def test_custom_config(self) -> None:
        db = NHLDatabase({"host": "remotehost", "port": 5432, "dbname": "nhldb"})
        assert db._host == "remotehost"
        assert db._port == 5432
        assert db._dbname == "nhldb"

    def test_unknown_config_keys_ignored(self) -> None:
        db = NHLDatabase({"host": "localhost", "unknown_key": "value"})
        assert db._host == "localhost"
        assert not hasattr(db, "unknown_key")

    def test_pool_starts_none(self) -> None:
        db = NHLDatabase()
        assert db._pool is None

    def test_dsn_format(self) -> None:
        db = NHLDatabase({"host": "h", "port": 1234, "dbname": "db", "user": "u", "password": "p"})
        dsn = db.dsn
        assert "host=h" in dsn
        assert "port=1234" in dsn
        assert "dbname=db" in dsn
        assert "user=u" in dsn
        assert "password=p" in dsn


class TestSchemaFile:
    def test_schema_sql_exists(self) -> None:
        schema_path = Path(__file__).parents[4] / "src/sibyl/domains/nhl/schema.sql"
        assert schema_path.exists(), f"schema.sql not found at {schema_path}"

    def test_schema_has_all_tables(self) -> None:
        schema_path = Path(__file__).parents[4] / "src/sibyl/domains/nhl/schema.sql"
        content = schema_path.read_text()
        expected_tables = [
            "nhl_games",
            "nhl_standings",
            "nhl_rosters",
            "nhl_skater_stats",
            "nhl_goalie_stats",
        ]
        for table in expected_tables:
            assert table in content, f"Table {table!r} not found in schema.sql"

    def test_schema_has_indexes(self) -> None:
        schema_path = Path(__file__).parents[4] / "src/sibyl/domains/nhl/schema.sql"
        content = schema_path.read_text()
        assert "CREATE INDEX" in content
        assert "idx_nhl_games_season" in content
        assert "idx_nhl_games_date" in content
        assert "idx_nhl_games_teams" in content


class TestEnsureSchema:
    def test_ensure_schema_reads_and_executes_sql(self) -> None:
        db = NHLDatabase()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value.__enter__ = MagicMock(return_value=mock_cursor)
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)

        @contextmanager
        def _fake_get_conn() -> Any:
            yield mock_conn

        db._get_conn = _fake_get_conn  # type: ignore[method-assign]

        fake_sql = "CREATE TABLE nhl_games (game_id BIGINT);"
        with patch("sibyl.domains.nhl.db._SCHEMA_PATH") as mock_path:
            mock_path.read_text.return_value = fake_sql
            db.ensure_schema()

        mock_cursor.execute.assert_called_once_with(fake_sql)
        mock_conn.commit.assert_called_once()


class TestFetchDataframe:
    """Tests for fetch_dataframe using a mocked connection pool."""

    def test_fetch_dataframe_returns_dataframe(self) -> None:
        db = NHLDatabase()
        expected_df = pd.DataFrame({"season": [2026], "home_team": ["BOS"]})
        mock_conn = MagicMock()

        @contextmanager
        def _fake_get_conn() -> Any:
            yield mock_conn

        db._get_conn = _fake_get_conn  # type: ignore[method-assign]

        with patch("sibyl.domains.nhl.db.pd.read_sql_query", return_value=expected_df) as mock_read:
            result = db.fetch_dataframe("SELECT * FROM nhl_games WHERE season = %s", (2026,))

        assert isinstance(result, pd.DataFrame)
        assert list(result.columns) == ["season", "home_team"]
        mock_read.assert_called_once()

    def test_fetch_dataframe_passes_params(self) -> None:
        db = NHLDatabase()
        mock_conn = MagicMock()

        @contextmanager
        def _fake_get_conn() -> Any:
            yield mock_conn

        db._get_conn = _fake_get_conn  # type: ignore[method-assign]

        patch_target = "sibyl.domains.nhl.db.pd.read_sql_query"
        with patch(patch_target, return_value=pd.DataFrame()) as mock_read:
            db.fetch_dataframe("SELECT 1 WHERE season = %s", (2025,))

        call_kwargs = mock_read.call_args
        assert call_kwargs is not None
        # params should be forwarded
        assert (2025,) in call_kwargs.args or call_kwargs.kwargs.get("params") == (2025,)

    def test_fetch_dataframe_no_params(self) -> None:
        db = NHLDatabase()
        mock_conn = MagicMock()

        @contextmanager
        def _fake_get_conn() -> Any:
            yield mock_conn

        db._get_conn = _fake_get_conn  # type: ignore[method-assign]

        patch_target = "sibyl.domains.nhl.db.pd.read_sql_query"
        with patch(patch_target, return_value=pd.DataFrame()) as mock_read:
            db.fetch_dataframe("SELECT 1")

        mock_read.assert_called_once()


class TestExecute:
    def test_execute_calls_commit(self) -> None:
        db = NHLDatabase()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value.__enter__ = MagicMock(return_value=mock_cursor)
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)

        @contextmanager
        def _fake_get_conn() -> Any:
            yield mock_conn

        db._get_conn = _fake_get_conn  # type: ignore[method-assign]
        db.execute("INSERT INTO nhl_games (game_id) VALUES (%s)", (2024020001,))
        mock_conn.commit.assert_called_once()

    def test_execute_passes_params_to_cursor(self) -> None:
        db = NHLDatabase()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value.__enter__ = MagicMock(return_value=mock_cursor)
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)

        @contextmanager
        def _fake_get_conn() -> Any:
            yield mock_conn

        db._get_conn = _fake_get_conn  # type: ignore[method-assign]
        db.execute("DELETE FROM nhl_games WHERE season = %s", (2020,))
        mock_cursor.execute.assert_called_once_with(
            "DELETE FROM nhl_games WHERE season = %s", (2020,)
        )


class TestExecuteMany:
    def test_execute_many_empty_list_is_noop(self) -> None:
        db = NHLDatabase()
        # Should not touch pool at all with empty list.
        with patch.object(db, "_get_pool") as mock_pool:
            db.execute_many("INSERT INTO nhl_games VALUES (%s)", [])
        mock_pool.assert_not_called()

    def test_execute_many_calls_executemany(self) -> None:
        db = NHLDatabase()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value.__enter__ = MagicMock(return_value=mock_cursor)
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)

        @contextmanager
        def _fake_get_conn() -> Any:
            yield mock_conn

        db._get_conn = _fake_get_conn  # type: ignore[method-assign]
        rows = [(2024020001, 2025), (2024020002, 2025)]
        db.execute_many("INSERT INTO nhl_games (game_id, season) VALUES (%s, %s)", rows)
        mock_cursor.executemany.assert_called_once()
        mock_conn.commit.assert_called_once()


class TestExecuteManyDicts:
    def test_execute_many_dicts_empty_list_is_noop(self) -> None:
        db = NHLDatabase()
        with patch.object(db, "_get_pool") as mock_pool:
            db.execute_many_dicts("INSERT INTO nhl_games VALUES (%(game_id)s)", [])
        mock_pool.assert_not_called()

    def test_execute_many_dicts_calls_per_dict(self) -> None:
        db = NHLDatabase()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value.__enter__ = MagicMock(return_value=mock_cursor)
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)

        @contextmanager
        def _fake_get_conn() -> Any:
            yield mock_conn

        db._get_conn = _fake_get_conn  # type: ignore[method-assign]
        query = "INSERT INTO nhl_games (game_id, season) VALUES (%(game_id)s, %(season)s)"
        dicts = [
            {"game_id": 2024020001, "season": 2025},
            {"game_id": 2024020002, "season": 2025},
            {"game_id": 2024020003, "season": 2025},
        ]
        db.execute_many_dicts(query, dicts)

        # Should call cur.execute() once per dict, NOT executemany
        assert mock_cursor.execute.call_count == 3
        mock_cursor.executemany.assert_not_called()
        mock_conn.commit.assert_called_once()

    def test_execute_many_dicts_passes_correct_params(self) -> None:
        db = NHLDatabase()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value.__enter__ = MagicMock(return_value=mock_cursor)
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)

        @contextmanager
        def _fake_get_conn() -> Any:
            yield mock_conn

        db._get_conn = _fake_get_conn  # type: ignore[method-assign]
        query = "INSERT INTO nhl_games (game_id) VALUES (%(game_id)s)"
        dicts = [{"game_id": 2024020001}, {"game_id": 2024020002}]
        db.execute_many_dicts(query, dicts)

        calls = mock_cursor.execute.call_args_list
        assert calls[0].args == (query, {"game_id": 2024020001})
        assert calls[1].args == (query, {"game_id": 2024020002})


class TestClose:
    def test_close_calls_closeall(self) -> None:
        db = NHLDatabase()
        mock_pool = MagicMock()
        db._pool = mock_pool
        db.close()
        mock_pool.closeall.assert_called_once()
        assert db._pool is None

    def test_close_noop_when_no_pool(self) -> None:
        db = NHLDatabase()
        assert db._pool is None
        db.close()  # should not raise
        assert db._pool is None
