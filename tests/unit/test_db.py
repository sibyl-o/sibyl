"""Tests for sibyl.db — shared PostgreSQL connection pool."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import psycopg2
import pytest

from sibyl.db import (
    SibylDatabase,
    SibylDatabaseConfig,
    _BACKOFF_DELAYS,
    _MAX_RETRIES,
    get_db,
    reset_db,
)


# ── Config ──────────────────────────────────────────────────────────


class TestSibylDatabaseConfig:
    def test_defaults(self):
        cfg = SibylDatabaseConfig()
        assert cfg.host == "localhost"
        assert cfg.port == 5544
        assert cfg.dbname == "devdb01"
        assert cfg.user == "dro"
        assert cfg.password == ""
        assert cfg.min_connections == 1
        assert cfg.max_connections == 5

    def test_from_dict(self):
        cfg = SibylDatabaseConfig.from_dict(
            {"host": "db.prod", "port": 5432, "extra_key": "ignored"}
        )
        assert cfg.host == "db.prod"
        assert cfg.port == 5432
        assert cfg.dbname == "devdb01"  # default

    def test_from_env(self):
        env = {
            "DB_HOST": "10.0.0.1",
            "DB_PORT": "5433",
            "DB_NAME": "testdb",
            "DB_USER": "tester",
            "DB_PASSWORD": "secret",
        }
        with patch.dict("os.environ", env, clear=False):
            cfg = SibylDatabaseConfig.from_env()
        assert cfg.host == "10.0.0.1"
        assert cfg.port == 5433
        assert cfg.dbname == "testdb"
        assert cfg.user == "tester"
        assert cfg.password == "secret"


# ── Database ────────────────────────────────────────────────────────


class TestSibylDatabase:
    def _make_db(self) -> SibylDatabase:
        return SibylDatabase(SibylDatabaseConfig(password="test"))

    def test_dsn_excludes_password(self):
        db = self._make_db()
        assert "password" not in db.dsn
        assert "connect_timeout=10" in db.dsn

    def test_pool_stats_before_init(self):
        db = self._make_db()
        stats = db.pool_stats()
        assert stats["used_connections"] == 0
        assert stats["available_connections"] == 0
        assert stats["max_connections"] == 5

    @patch("sibyl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_get_connection(self, mock_pool_cls):
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_pool.getconn.return_value = mock_conn
        mock_pool_cls.return_value = mock_pool

        db = self._make_db()
        with db.get_connection() as conn:
            assert conn is mock_conn
        mock_pool.putconn.assert_called_once_with(mock_conn, close=False)

    @patch("sibyl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_transaction_commits_on_success(self, mock_pool_cls):
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_pool.getconn.return_value = mock_conn
        mock_pool_cls.return_value = mock_pool

        db = self._make_db()
        with db.transaction() as conn:
            conn.cursor()
        mock_conn.commit.assert_called_once()
        mock_conn.rollback.assert_not_called()

    @patch("sibyl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_transaction_rolls_back_on_error(self, mock_pool_cls):
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_pool.getconn.return_value = mock_conn
        mock_pool_cls.return_value = mock_pool

        db = self._make_db()
        with pytest.raises(ValueError):
            with db.transaction() as conn:
                raise ValueError("boom")
        mock_conn.rollback.assert_called_once()
        mock_conn.commit.assert_not_called()

    @patch("sibyl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_fetch_all(self, mock_pool_cls):
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.fetchall.return_value = [("a", 1), ("b", 2)]
        mock_conn.cursor.return_value.__enter__ = lambda s: mock_cursor
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
        mock_pool.getconn.return_value = mock_conn
        mock_pool_cls.return_value = mock_pool

        db = self._make_db()
        result = db.fetch_all("SELECT 1")
        assert result == [("a", 1), ("b", 2)]

    @patch("sibyl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_fetch_one_returns_none(self, mock_pool_cls):
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = None
        mock_conn.cursor.return_value.__enter__ = lambda s: mock_cursor
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
        mock_pool.getconn.return_value = mock_conn
        mock_pool_cls.return_value = mock_pool

        db = self._make_db()
        result = db.fetch_one("SELECT 1 WHERE false")
        assert result is None

    @patch("sibyl.db.time.sleep")
    @patch("sibyl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_retry_on_transient_error(self, mock_pool_cls, mock_sleep):
        mock_pool = MagicMock()
        mock_conn_bad = MagicMock()
        mock_conn_good = MagicMock()
        mock_cursor_good = MagicMock()
        mock_cursor_good.fetchall.return_value = [("ok",)]
        mock_conn_good.cursor.return_value.__enter__ = lambda s: mock_cursor_good
        mock_conn_good.cursor.return_value.__exit__ = MagicMock(return_value=False)

        # First call raises transient error, second succeeds
        mock_conn_bad.cursor.return_value.__enter__ = MagicMock(
            side_effect=psycopg2.OperationalError("connection reset")
        )
        mock_conn_bad.cursor.return_value.__exit__ = MagicMock(return_value=False)
        mock_pool.getconn.side_effect = [mock_conn_bad, mock_conn_good]
        mock_pool_cls.return_value = mock_pool

        db = self._make_db()
        result = db.fetch_all("SELECT 1")
        assert result == [("ok",)]
        mock_sleep.assert_called_once_with(_BACKOFF_DELAYS[0])
        # Bad connection should be closed
        mock_pool.putconn.assert_any_call(mock_conn_bad, close=True)

    @patch("sibyl.db.time.sleep")
    @patch("sibyl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_raises_after_max_retries(self, mock_pool_cls, mock_sleep):
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_conn.cursor.return_value.__enter__ = MagicMock(
            side_effect=psycopg2.OperationalError("down")
        )
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
        mock_pool.getconn.return_value = mock_conn
        mock_pool_cls.return_value = mock_pool

        db = self._make_db()
        with pytest.raises(psycopg2.OperationalError):
            db.fetch_all("SELECT 1")
        assert mock_sleep.call_count == _MAX_RETRIES - 1

    @patch("sibyl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_execute(self, mock_pool_cls):
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value.__enter__ = lambda s: mock_cursor
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
        mock_pool.getconn.return_value = mock_conn
        mock_pool_cls.return_value = mock_pool

        db = self._make_db()
        db.execute("INSERT INTO t VALUES (%s)", (1,))
        mock_conn.commit.assert_called_once()

    @patch("sibyl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_execute_returning(self, mock_pool_cls):
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = (42,)
        mock_conn.cursor.return_value.__enter__ = lambda s: mock_cursor
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
        mock_pool.getconn.return_value = mock_conn
        mock_pool_cls.return_value = mock_pool

        db = self._make_db()
        result = db.execute_returning("INSERT INTO t VALUES (1) RETURNING id")
        assert result == (42,)

    @patch("sibyl.db.psycopg2.pool.ThreadedConnectionPool")
    def test_close(self, mock_pool_cls):
        mock_pool = MagicMock()
        mock_pool_cls.return_value = mock_pool

        db = self._make_db()
        # Force pool creation
        db._get_pool()
        db.close()
        mock_pool.closeall.assert_called_once()
        assert db._pool is None

    def test_close_noop_without_pool(self):
        db = self._make_db()
        db.close()  # should not raise


# ── Singleton ───────────────────────────────────────────────────────


class TestSingleton:
    def setup_method(self):
        reset_db()

    def teardown_method(self):
        reset_db()

    @patch("sibyl.db.SibylDatabase.from_env")
    def test_get_db_creates_singleton(self, mock_from_env):
        mock_db = MagicMock()
        mock_from_env.return_value = mock_db

        db1 = get_db()
        db2 = get_db()
        assert db1 is db2
        mock_from_env.assert_called_once()

    @patch("sibyl.db.SibylDatabase.from_env")
    def test_reset_db_clears_singleton(self, mock_from_env):
        mock_db = MagicMock()
        mock_from_env.return_value = mock_db

        db1 = get_db()
        reset_db()
        mock_db.close.assert_called_once()

        mock_db2 = MagicMock()
        mock_from_env.return_value = mock_db2
        db2 = get_db()
        assert db2 is not db1
