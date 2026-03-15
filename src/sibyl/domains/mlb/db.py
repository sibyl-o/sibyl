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
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pandas as pd
import psycopg2
import psycopg2.pool

logger = logging.getLogger(__name__)

# Path to the SQL schema file relative to this module.
_SCHEMA_PATH = Path(__file__).parent / "schema.sql"

# Default connection parameters (read from environment with fallbacks).
_DEFAULTS: dict[str, Any] = {
    "host": os.environ.get("DB_HOST", "localhost"),
    "port": int(os.environ.get("DB_PORT", "5544")),
    "dbname": os.environ.get("DB_NAME", "devdb01"),
    "user": os.environ.get("DB_USER", "dro"),
    "password": os.environ.get("DB_PASSWORD", ""),
}


class MLBDatabase:
    """Thread-safe PostgreSQL connection pool for MLB data.

    Args:
        config: Dict with optional keys: host, port, dbname, user, password.
            Any omitted keys fall back to the defaults (localhost:5544/devdb01).
    """

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        cfg = dict(_DEFAULTS)
        if config:
            cfg.update({k: v for k, v in config.items() if k in _DEFAULTS})
        self._host: str = str(cfg["host"])
        self._port: int = int(cfg["port"])
        self._dbname: str = str(cfg["dbname"])
        self._user: str = str(cfg["user"])
        self._password: str = str(cfg["password"])
        self._pool: psycopg2.pool.ThreadedConnectionPool | None = None
        self._pool_lock = threading.Lock()

    @property
    def dsn(self) -> str:
        """Return the libpq DSN string."""
        return (
            f"host={self._host} port={self._port} dbname={self._dbname} "
            f"user={self._user} password={self._password}"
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
                    )
                    logger.debug(
                        "MLB connection pool created: %s:%d/%s",
                        self._host,
                        self._port,
                        self._dbname,
                    )
        return self._pool

    @contextmanager
    def _get_conn(self) -> Iterator[Any]:
        """Context manager that borrows a connection from the pool.

        The connection is returned to the pool when the context exits,
        regardless of whether an exception was raised.
        """
        pool = self._get_pool()
        conn = pool.getconn()
        try:
            yield conn
        finally:
            pool.putconn(conn)

    def fetch_dataframe(
        self,
        query: str,
        params: tuple[Any, ...] | list[Any] | None = None,
    ) -> pd.DataFrame:
        """Execute a SELECT query and return results as a DataFrame.

        Args:
            query: SQL query string with %s placeholders.
            params: Query parameters passed to psycopg2.

        Returns:
            pandas DataFrame with column names from the query result.
        """
        with self._get_conn() as conn:
            return pd.read_sql_query(query, conn, params=params)

    def execute(
        self,
        query: str,
        params: tuple[Any, ...] | dict[str, Any] | None = None,
    ) -> None:
        """Execute a single DML/DDL statement and commit.

        Args:
            query: SQL statement with %s or %(name)s placeholders.
            params: Query parameters.
        """
        with self._get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(query, params)
            conn.commit()

    def execute_many(
        self,
        query: str,
        params_list: list[tuple[Any, ...]] | list[dict[str, Any]],
    ) -> None:
        """Execute a parameterised statement for each item in params_list.

        Uses a single connection and commits once after all rows are
        inserted, making this efficient for batch inserts.

        Args:
            query: SQL statement with %s or %(name)s placeholders.
            params_list: Sequence of parameter tuples/dicts.
        """
        if not params_list:
            return
        with self._get_conn() as conn:
            with conn.cursor() as cur:
                cur.executemany(query, params_list)
            conn.commit()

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
        processed, making this efficient for batch inserts.

        Args:
            query: SQL statement with ``%(name)s`` placeholders.
            params_list: Sequence of parameter dicts; each dict must
                contain all keys referenced in *query*.
        """
        if not params_list:
            return
        with self._get_conn() as conn:
            with conn.cursor() as cur:
                for params in params_list:
                    cur.execute(query, params)
            conn.commit()

    def ensure_schema(self) -> None:
        """Create all MLB tables and indexes if they do not already exist.

        Reads ``schema.sql`` from the same directory as this module and
        executes the entire file as a single statement block.

        Raises:
            FileNotFoundError: If schema.sql is missing.
        """
        sql = _SCHEMA_PATH.read_text()
        with self._get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
            conn.commit()
        logger.info("MLB schema ensured (tables + indexes)")

    def close(self) -> None:
        """Close all connections in the pool and release resources."""
        if self._pool is not None:
            self._pool.closeall()
            self._pool = None
            logger.debug("MLB connection pool closed")
