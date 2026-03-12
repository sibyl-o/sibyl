"""Tests for NFL database connection pool."""

from __future__ import annotations

import os
from unittest.mock import MagicMock, patch

import pytest

from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig


class TestNFLDatabaseConfig:
    """Tests for NFLDatabaseConfig."""

    def test_defaults(self) -> None:
        """Test default configuration values."""
        config = NFLDatabaseConfig()
        assert config.host == "localhost"
        assert config.port == 5544
        assert config.dbname == "devdb01"
        assert config.user == "dro"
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
        assert config.port == 5544  # default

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
        assert config.port == 5544
        assert config.dbname == "devdb01"
        assert config.user == "dro"
        assert config.password == ""


class TestNFLDatabase:
    """Tests for NFLDatabase."""

    def test_dsn_string(self) -> None:
        """Test DSN string generation."""
        config = NFLDatabaseConfig(
            host="testhost",
            port=5432,
            dbname="testdb",
            user="testuser",
            password="testpass",
        )
        db = NFLDatabase(config)
        expected = "host=testhost port=5432 dbname=testdb user=testuser password=testpass"
        assert db.dsn == expected

    def test_default_config(self) -> None:
        """Test that NFLDatabase uses default config when none provided."""
        db = NFLDatabase()
        assert db.config.host == "localhost"
        assert db.config.port == 5544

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

        # Verify connection was returned to pool
        mock_pool.putconn.assert_called_once_with(mock_conn)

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

        # Verify connection was still returned to pool
        mock_pool.putconn.assert_called_once_with(mock_conn)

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
        mock_pool.putconn.assert_called_once_with(mock_conn)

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
        mock_pool.putconn.assert_called_once_with(mock_conn)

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
        mock_pool.putconn.assert_called_once_with(mock_conn)

    @patch("sibyl.domains.nfl.db.psycopg2.pool.ThreadedConnectionPool")
    @patch("sibyl.domains.nfl.db.pd")
    def test_fetch_dataframe(self, mock_pd: MagicMock, mock_pool_class: MagicMock) -> None:
        """Test fetch_dataframe method."""
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_df = MagicMock()
        mock_pd.read_sql_query.return_value = mock_df
        mock_pool.getconn.return_value = mock_conn
        mock_pool_class.return_value = mock_pool

        db = NFLDatabase()
        result = db.fetch_dataframe("SELECT * FROM test", ("param",))

        assert result == mock_df
        mock_pd.read_sql_query.assert_called_once_with(
            "SELECT * FROM test",
            mock_conn,
            params=("param",),
        )
        mock_pool.putconn.assert_called_once_with(mock_conn)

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
        """Test that pool is created with correct connection parameters."""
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

        expected_dsn = "host=testhost port=5432 dbname=testdb user=testuser password=testpass"
        mock_pool_class.assert_called_once_with(2, 20, expected_dsn)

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
