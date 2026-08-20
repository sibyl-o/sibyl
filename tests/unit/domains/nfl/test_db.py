"""Tests for NFL database connection pool."""

from __future__ import annotations

import os
from unittest.mock import MagicMock, patch

import psycopg2
import pytest

from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig


class TestNFLDatabaseConfig:
    """Tests for NFLDatabaseConfig."""

    def test_defaults(self) -> None:
        """Test default configuration values."""
        config = NFLDatabaseConfig()
        assert config.host == "localhost"
        assert config.port == 5432
        assert config.dbname == "sibyl"
        assert config.user == "sibyl"
        assert config.password == ""
        assert config.min_connections == 1
        assert config.max_connections == 10

    def test_from_dict(self) -> None:
        """Test creating config from dictionary."""
        config_dict = {
            "host": "db.example.com",
            "port": 5432,
            "dbname": "testdb",
            "user": "testuser",
            "password": "testpass",
            "min_connections": 2,
            "max_connections": 20,
        }
        config = NFLDatabaseConfig.from_dict(config_dict)
        assert config.host == "db.example.com"
        assert config.port == 5432
        assert config.dbname == "testdb"
        assert config.user == "testuser"
        assert config.password == "testpass"
        assert config.min_connections == 2
        assert config.max_connections == 20

    def test_from_dict_ignores_unknown_keys(self) -> None:
        """Test that from_dict ignores unknown keys."""
        config_dict = {
            "host": "db.example.com",
            "unknown_key": "should_be_ignored",
        }
        config = NFLDatabaseConfig.from_dict(config_dict)
        assert config.host == "db.example.com"
        assert config.port == 5432  # default

    def test_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Test creating config from environment variables."""
        monkeypatch.setenv("DB_HOST", "env.example.com")
        monkeypatch.setenv("DB_PORT", "3306")
        monkeypatch.setenv("DB_NAME", "envdb")
        monkeypatch.setenv("DB_USER", "envuser")
        monkeypatch.setenv("DB_PASSWORD", "envpass")

        config = NFLDatabaseConfig.from_env()
        assert config.host == "env.example.com"
        assert config.port == 3306
        assert config.dbname == "envdb"
        assert config.user == "envuser"
        assert config.password == "envpass"

    @patch("sibyl.domains.nfl.db._load_dotenv", return_value={})
    def test_from_env_uses_defaults(self, _mock_dotenv: MagicMock) -> None:
        """Test that from_env uses defaults when env vars not set."""
        # Clear any existing env vars
        for key in ["DB_HOST", "DB_PORT", "DB_NAME", "DB_USER", "DB_PASSWORD"]:
            os.environ.pop(key, None)

        config = NFLDatabaseConfig.from_env()
        assert config.host == "localhost"
        assert config.port == 5432
        assert config.dbname == "sibyl"
        assert config.user == "sibyl"
        assert config.password == ""


class TestNFLDatabase:
    """Tests for NFLDatabase."""

    def test_dsn_string(self) -> None:
        """Test DSN string excludes password for log safety."""
        config = NFLDatabaseConfig(
            host="testhost",
            port=5432,
            dbname="testdb",
            user="testuser",
            password="testpass",
        )
        db = NFLDatabase(config)
        expected = "host=testhost port=5432 dbname=testdb user=testuser connect_timeout=10"
        assert db.dsn == expected
        assert "password" not in db.dsn

    def test_default_config(self) -> None:
        """Test that NFLDatabase uses default config when none provided."""
        db = NFLDatabase()
        assert db.config.host == "localhost"
        assert db.config.port == 5432

    @patch("sibyl.domains.nfl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_get_connection(self, mock_pool_class: MagicMock) -> None:
        """Test get_connection context manager."""
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_pool.getconn.return_value = mock_conn
        mock_pool_class.return_value = mock_pool

        db = NFLDatabase()
        with db.get_connection() as conn:
            assert conn == mock_conn

        # Verify connection was returned to pool (no close on success)
        mock_pool.putconn.assert_called_once_with(mock_conn, close=False)

    @patch("sibyl.domains.nfl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_get_connection_returns_on_exception(self, mock_pool_class: MagicMock) -> None:
        """Test that get_connection returns connection even on exception."""
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_pool.getconn.return_value = mock_conn
        mock_pool_class.return_value = mock_pool

        db = NFLDatabase()
        with pytest.raises(ValueError):
            with db.get_connection():
                raise ValueError("Test error")

        # Non-transient errors return connection without closing
        mock_pool.putconn.assert_called_once_with(mock_conn, close=False)

    @patch("sibyl.domains.nfl.db.time.sleep")
    @patch("sibyl.domains.nfl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_get_connection_retries_on_transient_error(
        self,
        mock_pool_class: MagicMock,
        mock_sleep: MagicMock,
    ) -> None:
        """Test that get_connection retries on OperationalError."""
        mock_pool = MagicMock()
        mock_conn_bad = MagicMock()
        mock_conn_good = MagicMock()
        mock_pool.getconn.side_effect = [mock_conn_bad, mock_conn_good]
        mock_pool_class.return_value = mock_pool

        db = NFLDatabase()
        # Generator-based retry: first yield raises, second yield succeeds

        class _FakeError(psycopg2.OperationalError):
            pass

        # We need to simulate the transient error happening during use

        # Instead, test via fetch_all which has inline retry
        mock_cursor_good = MagicMock()
        mock_cursor_good.fetchall.return_value = [(1,)]
        mock_conn_good.cursor.return_value.__enter__.return_value = mock_cursor_good

        mock_conn_bad.cursor.side_effect = psycopg2.OperationalError("connection reset")

        result = db.fetch_all("SELECT 1")
        assert result == [(1,)]
        # Bad conn was closed, good conn was returned
        assert mock_pool.putconn.call_count == 2
        mock_pool.putconn.assert_any_call(mock_conn_bad, close=True)
        mock_pool.putconn.assert_any_call(mock_conn_good, close=False)
        mock_sleep.assert_called_once_with(0.5)

    @patch("sibyl.domains.nfl.db.time.sleep")
    @patch("sibyl.domains.nfl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_fetch_all_raises_after_max_retries(
        self,
        mock_pool_class: MagicMock,
        mock_sleep: MagicMock,
    ) -> None:
        """Test that fetch_all raises after 3 transient failures."""
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_conn.cursor.side_effect = psycopg2.OperationalError("down")
        mock_pool.getconn.return_value = mock_conn
        mock_pool_class.return_value = mock_pool

        db = NFLDatabase()
        with pytest.raises(psycopg2.OperationalError, match="down"):
            db.fetch_all("SELECT 1")

        # 3 attempts, 2 sleeps (no sleep after final failure)
        assert mock_sleep.call_count == 2
        assert mock_pool.putconn.call_count == 3

    @patch("sibyl.domains.nfl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_fetch_all(self, mock_pool_class: MagicMock) -> None:
        """Test fetch_all method."""
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.fetchall.return_value = [(1, "test"), (2, "data")]
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
        mock_pool.getconn.return_value = mock_conn
        mock_pool_class.return_value = mock_pool

        db = NFLDatabase()
        result = db.fetch_all("SELECT * FROM test", ("param",))

        assert result == [(1, "test"), (2, "data")]
        mock_cursor.execute.assert_called_once_with("SELECT * FROM test", ("param",))
        mock_pool.putconn.assert_called_once_with(mock_conn, close=False)

    @patch("sibyl.domains.nfl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_fetch_all_without_params(self, mock_pool_class: MagicMock) -> None:
        """Test fetch_all without parameters."""
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.fetchall.return_value = [(1,)]
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
        mock_pool.getconn.return_value = mock_conn
        mock_pool_class.return_value = mock_pool

        db = NFLDatabase()
        result = db.fetch_all("SELECT 1")

        assert result == [(1,)]
        mock_cursor.execute.assert_called_once_with("SELECT 1", None)

    @patch("sibyl.domains.nfl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_fetch_one(self, mock_pool_class: MagicMock) -> None:
        """Test fetch_one method."""
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = (42, "answer")
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
        mock_pool.getconn.return_value = mock_conn
        mock_pool_class.return_value = mock_pool

        db = NFLDatabase()
        result = db.fetch_one("SELECT * FROM test WHERE id = %s", (1,))

        assert result == (42, "answer")
        mock_cursor.execute.assert_called_once_with("SELECT * FROM test WHERE id = %s", (1,))
        mock_pool.putconn.assert_called_once_with(mock_conn, close=False)

    @patch("sibyl.domains.nfl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_fetch_one_returns_none(self, mock_pool_class: MagicMock) -> None:
        """Test fetch_one when no results."""
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = None
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
        mock_pool.getconn.return_value = mock_conn
        mock_pool_class.return_value = mock_pool

        db = NFLDatabase()
        result = db.fetch_one("SELECT * FROM test WHERE id = %s", (999,))

        assert result is None

    @patch("sibyl.domains.nfl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_execute(self, mock_pool_class: MagicMock) -> None:
        """Test execute method."""
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
        mock_pool.getconn.return_value = mock_conn
        mock_pool_class.return_value = mock_pool

        db = NFLDatabase()
        db.execute("INSERT INTO test VALUES (%s, %s)", (1, "test"))

        mock_cursor.execute.assert_called_once_with("INSERT INTO test VALUES (%s, %s)", (1, "test"))
        mock_conn.commit.assert_called_once()
        mock_pool.putconn.assert_called_once_with(mock_conn, close=False)

    @patch("sibyl.domains.nfl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_fetch_dataframe(self, mock_pool_class: MagicMock) -> None:
        """Test fetch_dataframe returns a DataFrame built from cursor results."""
        import pandas as pd

        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.fetchall.return_value = [(1, "KC"), (2, "BAL")]
        mock_cursor.description = [("game_id",), ("home_team",)]
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
        mock_pool.getconn.return_value = mock_conn
        mock_pool_class.return_value = mock_pool

        db = NFLDatabase()
        result = db.fetch_dataframe("SELECT game_id, home_team FROM games", ("param",))

        assert isinstance(result, pd.DataFrame)
        assert list(result.columns) == ["game_id", "home_team"]
        assert len(result) == 2
        assert result.iloc[0]["game_id"] == 1
        assert result.iloc[1]["home_team"] == "BAL"
        mock_cursor.execute.assert_called_once_with(
            "SELECT game_id, home_team FROM games", ("param",)
        )
        mock_pool.putconn.assert_called_once_with(mock_conn, close=False)

    @patch("sibyl.domains.nfl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_fetch_dataframe_list_param(self, mock_pool_class: MagicMock) -> None:
        """fetch_dataframe passes list params directly to cursor — no pandas unwrapping.

        Regression test for OPS_TICKET #2927: pd.read_sql_query's DBAPI2 fallback
        in pandas 2.x calls _convert_params which unwraps tuple-of-list to list,
        then passes [2021,2022,...] (5 ints) to cursor.execute for a query with one
        %s — breaking the ANY(%s) array-binding pattern. The cursor-direct path
        passes params as-is so psycopg2 receives ([2021,2022,...],) and adapts the
        inner list as a PostgreSQL ARRAY.
        """
        import pandas as pd

        seasons = [2021, 2022, 2023, 2024, 2025]
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.fetchall.return_value = [(1001, 2021, 1, "KC", "BAL", 27, 24)]
        mock_cursor.description = [
            ("game_id",),
            ("season",),
            ("week",),
            ("home_team",),
            ("away_team",),
            ("home_score",),
            ("away_score",),
        ]
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
        mock_pool.getconn.return_value = mock_conn
        mock_pool_class.return_value = mock_pool

        db = NFLDatabase()
        query = "SELECT game_id, season FROM games WHERE season = ANY(%s)"
        result = db.fetch_dataframe(query, (seasons,))

        assert isinstance(result, pd.DataFrame)
        assert len(result) == 1
        # params must be forwarded as-is — the outer tuple must NOT be unwrapped
        mock_cursor.execute.assert_called_once_with(query, (seasons,))

    @patch("sibyl.domains.nfl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_fetch_dataframe_empty_result(self, mock_pool_class: MagicMock) -> None:
        """fetch_dataframe returns empty DataFrame when cursor returns no rows."""
        import pandas as pd

        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.fetchall.return_value = []
        mock_cursor.description = [("game_id",), ("season",)]
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
        mock_pool.getconn.return_value = mock_conn
        mock_pool_class.return_value = mock_pool

        db = NFLDatabase()
        result = db.fetch_dataframe("SELECT game_id, season FROM games WHERE 1=0")

        assert isinstance(result, pd.DataFrame)
        assert len(result) == 0
        assert list(result.columns) == ["game_id", "season"]

    @patch("sibyl.domains.nfl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_pool_lazy_initialization(self, mock_pool_class: MagicMock) -> None:
        """Test that pool is not created until first use."""
        db = NFLDatabase()
        assert db._pool is None
        mock_pool_class.assert_not_called()

        # First call should create pool
        mock_pool = MagicMock()
        mock_pool_class.return_value = mock_pool
        db._get_pool()
        assert db._pool == mock_pool
        mock_pool_class.assert_called_once()

        # Second call should reuse existing pool
        db._get_pool()
        mock_pool_class.assert_called_once()  # Still only called once

    @patch("sibyl.domains.nfl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_pool_created_with_correct_params(self, mock_pool_class: MagicMock) -> None:
        """Test that pool is created with DSN and password passed separately."""
        config = NFLDatabaseConfig(
            host="testhost",
            port=5432,
            dbname="testdb",
            user="testuser",
            password="testpass",
            min_connections=2,
            max_connections=20,
        )
        db = NFLDatabase(config)
        db._get_pool()

        expected_dsn = "host=testhost port=5432 dbname=testdb user=testuser connect_timeout=10"
        mock_pool_class.assert_called_once_with(
            2,
            20,
            expected_dsn,
            password="testpass",
        )

    @patch("sibyl.domains.nfl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_close(self, mock_pool_class: MagicMock) -> None:
        """Test close method."""
        mock_pool = MagicMock()
        mock_pool_class.return_value = mock_pool

        db = NFLDatabase()
        db._get_pool()
        db.close()

        mock_pool.closeall.assert_called_once()
        assert db._pool is None

    def test_close_without_pool(self) -> None:
        """Test that close works when pool was never created."""
        db = NFLDatabase()
        db.close()  # Should not raise
        assert db._pool is None


class TestPoolStats:
    """Tests for pool_stats() method."""

    def test_pool_stats_no_pool(self) -> None:
        """pool_stats returns config defaults when pool not initialized."""
        config = NFLDatabaseConfig(min_connections=2, max_connections=15)
        db = NFLDatabase(config)
        stats = db.pool_stats()
        assert stats == {
            "min_connections": 2,
            "max_connections": 15,
            "used_connections": 0,
            "available_connections": 0,
        }

    @patch("sibyl.domains.nfl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_pool_stats_with_pool(self, mock_pool_class: MagicMock) -> None:
        """pool_stats reads internal pool state when pool exists."""
        mock_pool = MagicMock()
        mock_pool.minconn = 1
        mock_pool.maxconn = 10
        mock_pool._used = {"key1": MagicMock(), "key2": MagicMock()}
        mock_pool._pool = [MagicMock()]
        mock_pool_class.return_value = mock_pool

        db = NFLDatabase()
        db._get_pool()
        stats = db.pool_stats()
        assert stats["min_connections"] == 1
        assert stats["max_connections"] == 10
        assert stats["used_connections"] == 2
        assert stats["available_connections"] == 1

    @patch("sibyl.domains.nfl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_pool_stats_empty_pool(self, mock_pool_class: MagicMock) -> None:
        """pool_stats works when pool has no used or available connections."""
        mock_pool = MagicMock()
        mock_pool.minconn = 1
        mock_pool.maxconn = 10
        mock_pool._used = {}
        mock_pool._pool = []
        mock_pool_class.return_value = mock_pool

        db = NFLDatabase()
        db._get_pool()
        stats = db.pool_stats()
        assert stats["used_connections"] == 0
        assert stats["available_connections"] == 0

    @patch("sibyl.domains.nfl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_pool_stats_missing_attrs(self, mock_pool_class: MagicMock) -> None:
        """pool_stats handles missing _used/_pool attributes gracefully."""
        mock_pool = MagicMock(spec=[])  # no attributes
        mock_pool.minconn = 1
        mock_pool.maxconn = 10
        mock_pool_class.return_value = mock_pool

        db = NFLDatabase()
        db._pool = mock_pool
        stats = db.pool_stats()
        assert stats["used_connections"] == 0
        assert stats["available_connections"] == 0
