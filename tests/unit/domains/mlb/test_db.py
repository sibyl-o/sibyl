"""Unit tests for MLBDatabase.

All tests mock out the connection pool — no real DB connection is made.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pandas as pd

from sibyl.domains.mlb.db import MLBDatabase


class TestConstruction:
    def test_default_config(self) -> None:
        db = MLBDatabase()
        assert db._host == "localhost"
        assert db._port == 5544
        assert db._dbname == "devdb01"
        assert db._pool is None

    def test_custom_config(self) -> None:
        db = MLBDatabase({"host": "remotehost", "port": 5432, "dbname": "mlbdb"})
        assert db._host == "remotehost"
        assert db._port == 5432
        assert db._dbname == "mlbdb"

    def test_unknown_config_keys_ignored(self) -> None:
        db = MLBDatabase({"host": "localhost", "unknown_key": "value"})
        assert db._host == "localhost"
        assert not hasattr(db, "unknown_key")

    def test_pool_starts_none(self) -> None:
        db = MLBDatabase()
        assert db._pool is None

    def test_dsn_format(self) -> None:
        db = MLBDatabase({"host": "h", "port": 1234, "dbname": "db", "user": "u", "password": "p"})
        dsn = db.dsn
        assert "host=h" in dsn
        assert "port=1234" in dsn
        assert "dbname=db" in dsn
        assert "user=u" in dsn
        assert "password=p" in dsn


class TestSchemaFile:
    def test_schema_sql_exists(self) -> None:
        schema_path = Path(__file__).parents[4] / "src/sibyl/domains/mlb/schema.sql"
        assert schema_path.exists(), f"schema.sql not found at {schema_path}"

    def test_schema_has_all_tables(self) -> None:
        schema_path = Path(__file__).parents[4] / "src/sibyl/domains/mlb/schema.sql"
        content = schema_path.read_text()
        expected_tables = [
            "mlb_games",
            "mlb_standings",
            "mlb_rosters",
            "mlb_batting_stats",
            "mlb_pitching_stats",
            "mlb_statcast",
        ]
        for table in expected_tables:
            assert table in content, f"Table {table!r} not found in schema.sql"

    def test_schema_has_indexes(self) -> None:
        schema_path = Path(__file__).parents[4] / "src/sibyl/domains/mlb/schema.sql"
        content = schema_path.read_text()
        assert "CREATE INDEX" in content
        assert "idx_mlb_games_season" in content
        assert "idx_mlb_games_date" in content
        assert "idx_mlb_games_teams" in content


class TestFetchDataframe:
    """Tests for fetch_dataframe using a mocked connection pool."""

    def _make_db_with_mock_conn(
        self, return_df: pd.DataFrame
    ) -> tuple[MLBDatabase, MagicMock]:
        """Return an MLBDatabase whose _get_conn yields a mock connection."""
        db = MLBDatabase()
        mock_conn = MagicMock()

        @contextmanager
        def _fake_get_conn() -> Any:
            yield mock_conn

        db._get_conn = _fake_get_conn  # type: ignore[method-assign]
        with patch("pandas.read_sql_query", return_value=return_df):
            pass  # patch applied in test body
        return db, mock_conn

    def test_fetch_dataframe_returns_dataframe(self) -> None:
        db = MLBDatabase()
        expected_df = pd.DataFrame({"season": [2025], "home_team": ["NYY"]})
        mock_conn = MagicMock()

        @contextmanager
        def _fake_get_conn() -> Any:
            yield mock_conn

        db._get_conn = _fake_get_conn  # type: ignore[method-assign]

        with patch("sibyl.domains.mlb.db.pd.read_sql_query", return_value=expected_df) as mock_read:
            result = db.fetch_dataframe("SELECT * FROM mlb_games WHERE season = %s", (2025,))

        assert isinstance(result, pd.DataFrame)
        assert list(result.columns) == ["season", "home_team"]
        mock_read.assert_called_once()

    def test_fetch_dataframe_passes_params(self) -> None:
        db = MLBDatabase()
        mock_conn = MagicMock()

        @contextmanager
        def _fake_get_conn() -> Any:
            yield mock_conn

        db._get_conn = _fake_get_conn  # type: ignore[method-assign]

        patch_target = "sibyl.domains.mlb.db.pd.read_sql_query"
        with patch(patch_target, return_value=pd.DataFrame()) as mock_read:
            db.fetch_dataframe("SELECT 1 WHERE season = %s", (2024,))

        call_kwargs = mock_read.call_args
        assert call_kwargs is not None
        # params should be forwarded
        assert (2024,) in call_kwargs.args or call_kwargs.kwargs.get("params") == (2024,)

    def test_fetch_dataframe_no_params(self) -> None:
        db = MLBDatabase()
        mock_conn = MagicMock()

        @contextmanager
        def _fake_get_conn() -> Any:
            yield mock_conn

        db._get_conn = _fake_get_conn  # type: ignore[method-assign]

        patch_target = "sibyl.domains.mlb.db.pd.read_sql_query"
        with patch(patch_target, return_value=pd.DataFrame()) as mock_read:
            db.fetch_dataframe("SELECT 1")

        mock_read.assert_called_once()


class TestExecute:
    def test_execute_calls_commit(self) -> None:
        db = MLBDatabase()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value.__enter__ = MagicMock(return_value=mock_cursor)
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)

        @contextmanager
        def _fake_get_conn() -> Any:
            yield mock_conn

        db._get_conn = _fake_get_conn  # type: ignore[method-assign]
        db.execute("INSERT INTO mlb_games (game_id) VALUES (%s)", (12345,))
        mock_conn.commit.assert_called_once()

    def test_execute_passes_params_to_cursor(self) -> None:
        db = MLBDatabase()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value.__enter__ = MagicMock(return_value=mock_cursor)
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)

        @contextmanager
        def _fake_get_conn() -> Any:
            yield mock_conn

        db._get_conn = _fake_get_conn  # type: ignore[method-assign]
        db.execute("DELETE FROM mlb_games WHERE season = %s", (2020,))
        mock_cursor.execute.assert_called_once_with(
            "DELETE FROM mlb_games WHERE season = %s", (2020,)
        )


class TestExecuteMany:
    def test_execute_many_empty_list_is_noop(self) -> None:
        db = MLBDatabase()
        # Should not touch pool at all with empty list.
        with patch.object(db, "_get_pool") as mock_pool:
            db.execute_many("INSERT INTO mlb_games VALUES (%s)", [])
        mock_pool.assert_not_called()

    def test_execute_many_calls_executemany(self) -> None:
        db = MLBDatabase()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value.__enter__ = MagicMock(return_value=mock_cursor)
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)

        @contextmanager
        def _fake_get_conn() -> Any:
            yield mock_conn

        db._get_conn = _fake_get_conn  # type: ignore[method-assign]
        rows = [(1, 2025), (2, 2025)]
        db.execute_many("INSERT INTO mlb_games (game_id, season) VALUES (%s, %s)", rows)
        mock_cursor.executemany.assert_called_once()
        mock_conn.commit.assert_called_once()


class TestClose:
    def test_close_calls_closeall(self) -> None:
        db = MLBDatabase()
        mock_pool = MagicMock()
        db._pool = mock_pool
        db.close()
        mock_pool.closeall.assert_called_once()
        assert db._pool is None

    def test_close_noop_when_no_pool(self) -> None:
        db = MLBDatabase()
        assert db._pool is None
        db.close()  # should not raise
        assert db._pool is None
