"""MLB database connection pool.

Wraps psycopg2 with a threaded connection pool for MLB game data,
standings, rosters, batting/pitching stats, and Statcast metrics.

Usage:
    from sibyl.domains.mlb.db import MLBDatabase

    db = MLBDatabase({"host": "localhost", "port": 5544, "dbname": "devdb01"})
    df = db.fetch_dataframe("SELECT * FROM mlb_games WHERE season = %s", (2025,))
    db.close()
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pandas as pd
import psycopg2
import psycopg2.errors
import psycopg2.pool

logger = logging.getLogger(__name__)

# Transient psycopg2 errors that warrant a retry with a fresh connection.
_TRANSIENT_ERRORS = (psycopg2.OperationalError, psycopg2.InterfaceError)

# Retry parameters: up to 3 attempts with exponential backoff (0.5s, 1s, 2s).
_MAX_RETRIES = 3
_BACKOFF_DELAYS = (0.5, 1.0, 2.0)

# Bound individual queries so a slow/locked DB query can't hold a thread
# indefinitely and trigger the systemd TimeoutStartSec SIGTERM (OPS #2878).
_STATEMENT_TIMEOUT_MS = 120_000

# Path to the SQL schema file relative to this module.
_SCHEMA_PATH = Path(__file__).parent / "schema.sql"


def _env_defaults() -> dict[str, Any]:
    """Default connection parameters read from the environment at CALL time.

    Reading here (not at module import) keeps env-read consistent with NFL's
    NFLDatabaseConfig.from_env() and avoids the import-time env-freeze: a process
    that sets DB_* after first importing this module still picks up the values.
    """
    return {
        "host": os.environ.get("DB_HOST", "localhost"),
        "port": int(os.environ.get("DB_PORT", "5432")),
        "dbname": os.environ.get("DB_NAME", "sibyl"),
        "user": os.environ.get("DB_USER", "sibyl"),
        "password": os.environ.get("DB_PASSWORD", ""),
    }


# Back-compat snapshot for external importers (read once at import). The class
# itself reads env fresh per-construction via _env_defaults().
_DEFAULTS: dict[str, Any] = _env_defaults()


class MLBDatabase:
    """Thread-safe PostgreSQL connection pool for MLB data.

    Args:
        config: Dict with optional keys: host, port, dbname, user, password.
            Any omitted keys fall back to the DB_* env vars (read at call time).
    """

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        cfg = _env_defaults()
        if config:
            cfg.update({k: v for k, v in config.items() if k in cfg})
        self._host: str = str(cfg["host"])
        self._port: int = int(cfg["port"])
        self._dbname: str = str(cfg["dbname"])
        self._user: str = str(cfg["user"])
        self._password: str = str(cfg["password"])
        self._pool: psycopg2.pool.ThreadedConnectionPool | None = None
        self._pool_lock = threading.Lock()

    @property
    def dsn(self) -> str:
        """Return the libpq DSN string (excludes password for log safety)."""
        return (
            f"host={self._host} port={self._port} dbname={self._dbname} "
            f"user={self._user} connect_timeout=10"
        )

    def _get_pool(self) -> psycopg2.pool.ThreadedConnectionPool:
        """Return the connection pool, creating it lazily on first call."""
        if self._pool is None:
            with self._pool_lock:
                # Double-check after acquiring lock
                if self._pool is None:
                    self._pool = psycopg2.pool.ThreadedConnectionPool(
                        1,
                        4,
                        self.dsn,
                        password=self._password,
                        options=f"-c statement_timeout={_STATEMENT_TIMEOUT_MS}",
                    )
                    logger.debug(
                        "MLB connection pool created: %s:%d/%s",
                        self._host,
                        self._port,
                        self._dbname,
                    )
        return self._pool

    def _fresh_connection(self) -> Any:
        """Get a fresh connection from the pool."""
        pool = self._get_pool()
        return pool.getconn()

    def _return_connection(self, conn: Any, *, close: bool = False) -> None:
        """Return a connection to the pool, optionally closing it first."""
        pool = self._get_pool()
        pool.putconn(conn, close=close)

    @contextmanager
    def _get_conn(self) -> Iterator[Any]:
        """Context manager that borrows a connection from the pool.

        The connection is returned to the pool when the context exits,
        regardless of whether an exception was raised.

        Note: For transient error retry, use the individual query methods
        (fetch_dataframe, execute, etc.) which have built-in retry logic.
        """
        conn = self._fresh_connection()
        try:
            yield conn
        finally:
            self._return_connection(conn)

    def fetch_dataframe(
        self,
        query: str,
        params: tuple[Any, ...] | list[Any] | None = None,
    ) -> pd.DataFrame:
        """Execute a SELECT query and return results as a DataFrame.

        Retries up to 3 times on transient connection errors with
        exponential backoff (0.5s, 1s, 2s).

        Uses a psycopg2 cursor directly instead of pd.read_sql_query to avoid
        the pandas 2.x DBAPI2 deprecation warning.  The statement_timeout set
        on the pool connection bounds each query against indefinite hangs.

        Args:
            query: SQL query string with %s placeholders.
            params: Query parameters passed to psycopg2.

        Returns:
            pandas DataFrame with column names from the query result.
        """
        for attempt in range(_MAX_RETRIES):
            conn = self._fresh_connection()
            try:
                with conn.cursor() as cur:
                    cur.execute(query, params)
                    cols = [desc[0] for desc in cur.description] if cur.description else []
                    rows = cur.fetchall()
                self._return_connection(conn)
                # pandas' own DBAPI2 fallback (which pd.read_sql_query used
                # before OPS #2878 replaced it) builds the frame exactly this
                # way. coerce_float is what turns NUMERIC -> Decimal objects
                # back into float64; a plain pd.DataFrame(rows) leaves them as
                # dtype=object, silently changing every downstream dtype.
                return pd.DataFrame.from_records(rows, columns=cols, coerce_float=True)
            except psycopg2.errors.QueryCanceled as exc:
                # MUST be caught BEFORE _TRANSIENT_ERRORS: QueryCanceled
                # subclasses OperationalError, so the transient handler below
                # would happily re-run a query the server already killed for
                # exceeding statement_timeout -- three attempts x 120s = six
                # wasted minutes, then the same failure. A statement-timeout
                # kill is deterministic, not transient: the fix is a faster
                # query or a larger budget, never a retry.
                self._return_connection(conn, close=True)
                raise RuntimeError(
                    f"MLB fetch_dataframe exceeded the "
                    f"{_STATEMENT_TIMEOUT_MS}ms statement_timeout "
                    f"(not retried -- a statement-timeout kill is deterministic): {exc}"
                ) from exc
            except _TRANSIENT_ERRORS as exc:
                self._return_connection(conn, close=True)
                if attempt < _MAX_RETRIES - 1:
                    delay = _BACKOFF_DELAYS[attempt]
                    logger.warning(
                        "MLB fetch_dataframe transient error (attempt %d/%d), "
                        "retrying in %.1fs: %s",
                        attempt + 1,
                        _MAX_RETRIES,
                        delay,
                        exc,
                    )
                    time.sleep(delay)
                else:
                    raise
            except BaseException:
                self._return_connection(conn)
                raise
        return pd.DataFrame()  # pragma: no cover

    def execute(
        self,
        query: str,
        params: tuple[Any, ...] | dict[str, Any] | None = None,
    ) -> None:
        """Execute a single DML/DDL statement and commit.

        Retries up to 3 times on transient connection errors.

        Args:
            query: SQL statement with %s or %(name)s placeholders.
            params: Query parameters.
        """
        for attempt in range(_MAX_RETRIES):
            conn = self._fresh_connection()
            try:
                with conn.cursor() as cur:
                    cur.execute(query, params)
                conn.commit()
                self._return_connection(conn)
                return
            except _TRANSIENT_ERRORS as exc:
                self._return_connection(conn, close=True)
                if attempt < _MAX_RETRIES - 1:
                    delay = _BACKOFF_DELAYS[attempt]
                    logger.warning(
                        "MLB execute transient error (attempt %d/%d), retrying in %.1fs: %s",
                        attempt + 1,
                        _MAX_RETRIES,
                        delay,
                        exc,
                    )
                    time.sleep(delay)
                else:
                    raise
            except BaseException:
                self._return_connection(conn)
                raise

    def execute_many(
        self,
        query: str,
        params_list: list[tuple[Any, ...]] | list[dict[str, Any]],
    ) -> None:
        """Execute a parameterised statement for each item in params_list.

        Uses a single connection and commits once after all rows are
        inserted, making this efficient for batch inserts.  Retries up
        to 3 times on transient connection errors.

        Args:
            query: SQL statement with %s or %(name)s placeholders.
            params_list: Sequence of parameter tuples/dicts.
        """
        if not params_list:
            return
        for attempt in range(_MAX_RETRIES):
            conn = self._fresh_connection()
            try:
                with conn.cursor() as cur:
                    cur.executemany(query, params_list)
                conn.commit()
                self._return_connection(conn)
                return
            except _TRANSIENT_ERRORS as exc:
                self._return_connection(conn, close=True)
                if attempt < _MAX_RETRIES - 1:
                    delay = _BACKOFF_DELAYS[attempt]
                    logger.warning(
                        "MLB execute_many transient error (attempt %d/%d), retrying in %.1fs: %s",
                        attempt + 1,
                        _MAX_RETRIES,
                        delay,
                        exc,
                    )
                    time.sleep(delay)
                else:
                    raise
            except BaseException:
                self._return_connection(conn)
                raise

    def execute_many_dicts(
        self,
        query: str,
        params_list: list[dict[str, Any]],
    ) -> None:
        """Execute a parameterised statement for each dict in params_list.

        Unlike :meth:`execute_many` (which delegates to ``executemany``),
        this method iterates with individual ``cur.execute`` calls so that
        ``%(key)s`` placeholders are resolved against dict params reliably
        across all supported psycopg2 versions.

        Uses a single connection and commits once after all rows are
        processed, making this efficient for batch inserts.  Retries up
        to 3 times on transient connection errors.

        Args:
            query: SQL statement with ``%(name)s`` placeholders.
            params_list: Sequence of parameter dicts; each dict must
                contain all keys referenced in *query*.
        """
        if not params_list:
            return
        for attempt in range(_MAX_RETRIES):
            conn = self._fresh_connection()
            try:
                with conn.cursor() as cur:
                    for params in params_list:
                        cur.execute(query, params)
                conn.commit()
                self._return_connection(conn)
                return
            except _TRANSIENT_ERRORS as exc:
                self._return_connection(conn, close=True)
                if attempt < _MAX_RETRIES - 1:
                    delay = _BACKOFF_DELAYS[attempt]
                    logger.warning(
                        "MLB execute_many_dicts transient error (attempt %d/%d), "
                        "retrying in %.1fs: %s",
                        attempt + 1,
                        _MAX_RETRIES,
                        delay,
                        exc,
                    )
                    time.sleep(delay)
                else:
                    raise
            except BaseException:
                self._return_connection(conn)
                raise

    def ensure_schema(self) -> None:
        """Create all MLB tables and indexes if they do not already exist.

        Reads ``schema.sql`` from the same directory as this module and
        executes the entire file as a single statement block.

        Raises:
            FileNotFoundError: If schema.sql is missing.
        """
        sql = _SCHEMA_PATH.read_text()
        # ensure_schema uses execute() which has retry built in
        self.execute(sql)
        logger.info("MLB schema ensured (tables + indexes)")

    def pool_stats(self) -> dict[str, int]:
        """Return connection pool statistics.

        Safely reads internal pool state to report min/max/used/available
        connections.  Returns zeroes if the pool has not been initialized.
        """
        pool = self._pool
        if pool is None:
            return {
                "min_connections": 1,
                "max_connections": 4,
                "used_connections": 0,
                "available_connections": 0,
            }
        with self._pool_lock:
            used = len(getattr(pool, "_used", {}))
            available = len(getattr(pool, "_pool", []))
        return {
            "min_connections": pool.minconn,
            "max_connections": pool.maxconn,
            "used_connections": used,
            "available_connections": available,
        }

    def close(self) -> None:
        """Close all connections in the pool and release resources."""
        if self._pool is not None:
            self._pool.closeall()
            self._pool = None
            logger.debug("MLB connection pool closed")
