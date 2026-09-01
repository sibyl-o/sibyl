"""Unit tests for NHLDatabase.

All tests mock out the connection pool -- no real DB connection is made.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import psycopg2
import psycopg2.errors
import pytest

from sibyl.domains.nhl.db import NHLDatabase


@pytest.mark.serial
class TestConstruction:
    """Reads `_DEFAULTS` baked at import from env vars; vulnerable to env
    mutation under xdist worksteal. See docs/plans/test-ordering-flakiness.md."""

    def test_default_config(self) -> None:
        db = NHLDatabase()
        # Module-level _DEFAULTS are baked at import time from env vars.
        # Don't hardcode expected values — just verify construction
        # succeeds, types are correct, and per-instance fields match
        # the module defaults (which is what the constructor uses).
        # Comparing against env at test time would diverge from
        # _DEFAULTS if some other test mutated env between import
        # and now.
        from sibyl.domains.nhl import db as nhl_db_mod

        # Compare against the module's env defaults RECOMPUTED NOW, never the
        # import-time `_DEFAULTS` snapshot. The constructor reads DB_* at CALL time
        # (that is the behaviour `test_reads_env_at_call_time` pins), so comparing a
        # call-time read against an import-time freeze is only valid while nothing
        # has touched DB_* between the two — and this suite contains tests that do.
        # That made this test fail non-deterministically in full-suite runs (nhl or
        # mlb, whichever the xdist shard happened to schedule) while passing in
        # isolation every time. Recomputing removes the coupling instead of hiding it.
        defaults = nhl_db_mod._env_defaults()
        assert db._host == defaults["host"]
        assert db._port == int(defaults["port"])
        assert db._dbname == defaults["dbname"]
        assert isinstance(db._host, str)
        assert isinstance(db._port, int)
        assert isinstance(db._dbname, str)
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

    @pytest.mark.serial
    def test_reads_env_at_call_time(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A no-arg NHLDatabase() reads DB_* from env at construction, not at
        module import — so env set after import is honored (consistency with
        NFLDatabaseConfig.from_env(); fixes the import-time env-freeze)."""
        monkeypatch.setenv("DB_HOST", "set-after-import.example")
        monkeypatch.setenv("DB_PORT", "6543")
        db = NHLDatabase()
        assert db._host == "set-after-import.example"
        assert db._port == 6543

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
        assert "password" not in dsn  # password excluded from DSN for log safety
        assert "connect_timeout=10" in dsn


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
        assert "idx_nhl_skater_team_season" in content
        assert "idx_nhl_rosters_position" in content


class TestEnsureSchema:
    def test_ensure_schema_reads_and_executes_sql(self) -> None:
        db = NHLDatabase()
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value.__enter__ = MagicMock(return_value=mock_cursor)
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
        mock_pool.getconn.return_value = mock_conn
        db._pool = mock_pool

        fake_sql = "CREATE TABLE nhl_games (game_id BIGINT);"
        with patch("sibyl.domains.nhl.db._SCHEMA_PATH") as mock_path:
            mock_path.read_text.return_value = fake_sql
            db.ensure_schema()

        # ensure_schema delegates to execute(), which uses cursor
        mock_cursor.execute.assert_called_once_with(fake_sql, None)
        mock_conn.commit.assert_called_once()


class TestFetchDataframe:
    """Tests for fetch_dataframe using a mocked connection pool."""

    def _make_cursor_mock(
        self, mock_conn: MagicMock, cols: list[str], rows: list[tuple]
    ) -> MagicMock:
        """Wire a mock connection so conn.cursor().__enter__ returns a cursor with data."""
        mock_cursor = MagicMock()
        mock_cursor.description = [(c,) for c in cols]
        mock_cursor.fetchall.return_value = rows
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
        mock_conn.cursor.return_value.__exit__.return_value = False
        return mock_cursor

    def test_fetch_dataframe_returns_dataframe(self) -> None:
        db = NHLDatabase()
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_pool.getconn.return_value = mock_conn
        db._pool = mock_pool
        self._make_cursor_mock(mock_conn, ["season", "home_team"], [(2026, "BOS")])

        result = db.fetch_dataframe("SELECT * FROM nhl_games WHERE season = %s", (2026,))

        assert isinstance(result, pd.DataFrame)
        assert list(result.columns) == ["season", "home_team"]
        assert len(result) == 1
        mock_pool.putconn.assert_called_once_with(mock_conn, close=False)

    def test_fetch_dataframe_passes_params(self) -> None:
        db = NHLDatabase()
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_pool.getconn.return_value = mock_conn
        db._pool = mock_pool
        mock_cursor = self._make_cursor_mock(mock_conn, ["c"], [])

        db.fetch_dataframe("SELECT 1 WHERE season = %s", (2025,))

        mock_cursor.execute.assert_called_once_with("SELECT 1 WHERE season = %s", (2025,))

    def test_fetch_dataframe_no_params(self) -> None:
        db = NHLDatabase()
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_pool.getconn.return_value = mock_conn
        db._pool = mock_pool
        mock_cursor = self._make_cursor_mock(mock_conn, [], [])
        mock_cursor.description = None

        db.fetch_dataframe("SELECT 1")

        mock_cursor.execute.assert_called_once_with("SELECT 1", None)


class TestExecute:
    def test_execute_calls_commit(self) -> None:
        db = NHLDatabase()
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value.__enter__ = MagicMock(return_value=mock_cursor)
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
        mock_pool.getconn.return_value = mock_conn
        db._pool = mock_pool

        db.execute("INSERT INTO nhl_games (game_id) VALUES (%s)", (2024020001,))
        mock_conn.commit.assert_called_once()

    def test_execute_passes_params_to_cursor(self) -> None:
        db = NHLDatabase()
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value.__enter__ = MagicMock(return_value=mock_cursor)
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
        mock_pool.getconn.return_value = mock_conn
        db._pool = mock_pool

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
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value.__enter__ = MagicMock(return_value=mock_cursor)
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
        mock_pool.getconn.return_value = mock_conn
        db._pool = mock_pool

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
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value.__enter__ = MagicMock(return_value=mock_cursor)
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
        mock_pool.getconn.return_value = mock_conn
        db._pool = mock_pool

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
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value.__enter__ = MagicMock(return_value=mock_cursor)
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
        mock_pool.getconn.return_value = mock_conn
        db._pool = mock_pool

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


class TestPoolStats:
    """Tests for pool_stats() method."""

    def test_pool_stats_no_pool(self) -> None:
        """pool_stats returns defaults when pool not initialized."""
        db = NHLDatabase()
        stats = db.pool_stats()
        assert stats == {
            "min_connections": 1,
            "max_connections": 4,
            "used_connections": 0,
            "available_connections": 0,
        }

    def test_pool_stats_with_pool(self) -> None:
        """pool_stats reads internal pool state when pool exists."""
        db = NHLDatabase()
        mock_pool = MagicMock()
        mock_pool.minconn = 1
        mock_pool.maxconn = 4
        mock_pool._used = {"k1": MagicMock(), "k2": MagicMock()}
        mock_pool._pool = [MagicMock()]
        db._pool = mock_pool

        stats = db.pool_stats()
        assert stats["min_connections"] == 1
        assert stats["max_connections"] == 4
        assert stats["used_connections"] == 2
        assert stats["available_connections"] == 1

    def test_pool_stats_missing_attrs(self) -> None:
        """pool_stats handles missing _used/_pool attributes gracefully."""
        db = NHLDatabase()
        mock_pool = MagicMock(spec=[])
        mock_pool.minconn = 1
        mock_pool.maxconn = 4
        db._pool = mock_pool

        stats = db.pool_stats()
        assert stats["used_connections"] == 0
        assert stats["available_connections"] == 0


class TestRetryOnTransientError:
    """Tests for transient error retry logic in _get_conn."""

    @patch("sibyl.domains.nhl.db.time.sleep")
    def test_retry_succeeds_on_second_attempt(self, mock_sleep: MagicMock) -> None:
        """Test that _get_conn retries after OperationalError and succeeds."""
        db = NHLDatabase()
        mock_pool = MagicMock()
        mock_conn_bad = MagicMock()
        mock_conn_good = MagicMock()
        mock_pool.getconn.side_effect = [mock_conn_bad, mock_conn_good]
        db._pool = mock_pool

        mock_cursor_good = MagicMock()
        mock_conn_good.cursor.return_value.__enter__ = MagicMock(return_value=mock_cursor_good)
        mock_conn_good.cursor.return_value.__exit__ = MagicMock(return_value=False)

        # First connection raises transient error on use
        mock_conn_bad.cursor.side_effect = psycopg2.OperationalError("conn reset")

        db.execute("SELECT 1")

        # Bad conn closed, good conn returned normally
        mock_pool.putconn.assert_any_call(mock_conn_bad, close=True)
        mock_sleep.assert_called_once_with(0.5)

    @patch("sibyl.domains.nhl.db.time.sleep")
    def test_raises_after_max_retries(self, mock_sleep: MagicMock) -> None:
        """Test that _get_conn raises after 3 transient failures."""
        db = NHLDatabase()
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_conn.cursor.side_effect = psycopg2.InterfaceError("closed")
        mock_pool.getconn.return_value = mock_conn
        db._pool = mock_pool

        with pytest.raises(psycopg2.InterfaceError, match="closed"):
            db.execute("SELECT 1")

        # 3 attempts, 2 sleeps (no sleep after final failure)
        assert mock_sleep.call_count == 2
        assert mock_pool.putconn.call_count == 3

    def test_non_transient_error_not_retried(self) -> None:
        """Test that non-transient errors (e.g. ProgrammingError) are not retried."""
        db = NHLDatabase()
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_conn.cursor.side_effect = psycopg2.ProgrammingError("syntax error")
        mock_pool.getconn.return_value = mock_conn
        db._pool = mock_pool

        with pytest.raises(psycopg2.ProgrammingError, match="syntax error"):
            db.execute("INVALID SQL")

        # Only 1 attempt, connection returned without close
        mock_pool.putconn.assert_called_once_with(mock_conn, close=False)

    def test_connect_timeout_in_dsn(self) -> None:
        """Test that DSN includes connect_timeout=10."""
        db = NHLDatabase()
        assert "connect_timeout=10" in db.dsn


class TestNHLQueryCanceledNotRetried:
    """A statement_timeout kill must fail fast, never burn the retry budget.

    ``psycopg2.errors.QueryCanceled`` subclasses ``OperationalError``, which is
    in ``_TRANSIENT_ERRORS`` -- so without an explicit earlier handler the
    120s-statement_timeout kill would be retried 3x (six wasted minutes) before
    surfacing the same deterministic failure.
    """

    @patch("sibyl.domains.nhl.db.time.sleep")
    def test_query_canceled_raises_after_exactly_one_attempt(self, mock_sleep: MagicMock) -> None:
        db = NHLDatabase()
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_conn.cursor.side_effect = psycopg2.errors.QueryCanceled(
            "canceling statement due to statement timeout"
        )
        mock_pool.getconn.return_value = mock_conn
        db._pool = mock_pool

        with pytest.raises(RuntimeError, match="statement_timeout"):
            db.fetch_dataframe("SELECT pg_sleep(600)")

        # Exactly one attempt: one borrow, one return, zero backoff sleeps.
        assert mock_pool.getconn.call_count == 1
        mock_pool.putconn.assert_called_once_with(mock_conn, close=True)
        mock_sleep.assert_not_called()

    def test_query_canceled_message_names_the_timeout_and_chains_cause(self) -> None:
        db = NHLDatabase()
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        original = psycopg2.errors.QueryCanceled("canceling statement due to statement timeout")
        mock_conn.cursor.side_effect = original
        mock_pool.getconn.return_value = mock_conn
        db._pool = mock_pool

        with pytest.raises(RuntimeError) as excinfo:
            db.fetch_dataframe("SELECT pg_sleep(600)")

        assert "120000ms statement_timeout" in str(excinfo.value)
        assert excinfo.value.__cause__ is original

    def test_plain_operational_error_is_still_retried(self) -> None:
        """Null test: the sibling OperationalError must keep its 3 attempts."""
        db = NHLDatabase()
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_conn.cursor.side_effect = psycopg2.OperationalError("conn reset")
        mock_pool.getconn.return_value = mock_conn
        db._pool = mock_pool

        with patch("sibyl.domains.nhl.db.time.sleep"), pytest.raises(psycopg2.OperationalError):
            db.fetch_dataframe("SELECT 1")

        assert mock_pool.getconn.call_count == 3


class TestNHLFetchDataframeDtypes:
    """fetch_dataframe must reproduce pd.read_sql_query's dtype coercion."""

    def test_decimal_columns_become_float64_not_object(self) -> None:
        db = NHLDatabase()
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.description = [("game_id",), ("epa",)]
        mock_cursor.fetchall.return_value = [(1, Decimal("1.5")), (2, Decimal("2.25"))]
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
        mock_conn.cursor.return_value.__exit__.return_value = False
        mock_pool.getconn.return_value = mock_conn
        db._pool = mock_pool

        df = db.fetch_dataframe("SELECT game_id, epa FROM x")

        # A plain pd.DataFrame(rows, columns=cols) leaves NUMERIC as dtype=object,
        # which silently breaks every downstream .mean()/comparison.
        assert str(df["epa"].dtype) == "float64", df.dtypes.to_dict()
        assert df["epa"].tolist() == [1.5, 2.25]

    def test_empty_result_keeps_column_names(self) -> None:
        db = NHLDatabase()
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.description = [("game_id",), ("epa",)]
        mock_cursor.fetchall.return_value = []
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
        mock_conn.cursor.return_value.__exit__.return_value = False
        mock_pool.getconn.return_value = mock_conn
        db._pool = mock_pool

        df = db.fetch_dataframe("SELECT game_id, epa FROM x WHERE false")
        assert list(df.columns) == ["game_id", "epa"]
        assert len(df) == 0
