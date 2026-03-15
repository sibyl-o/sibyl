"""NHL database connection pool.

Wraps psycopg2 with a threaded connection pool for NHL game data,
standings, rosters, skater stats, and goalie stats.

Usage:
    from sibyl.domains.nhl.db import NHLDatabase

    db = NHLDatabase({"host": "localhost", "port": 5544, "dbname": "devdb01"})
    df = db.fetch_dataframe("SELECT * FROM nhl_games WHERE season = %s", (2026,))
    db.close()
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pandas as pd
import psycopg2
import psycopg2.pool

logger = logging.getLogger(__name__)

_SCHEMA_PATH = Path(__file__).parent / "schema.sql"

# Default connection parameters (read from environment with fallbacks).
_DEFAULTS: dict[str, Any] = {
    "host": os.environ.get("DB_HOST", "localhost"),
    "port": int(os.environ.get("DB_PORT", "5544")),
    "dbname": os.environ.get("DB_NAME", "devdb01"),
    "user": os.environ.get("DB_USER", "dro"),
    "password": os.environ.get("DB_PASSWORD", ""),
}


class NHLDatabase:
    """Thread-safe PostgreSQL connection pool for NHL data.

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
            self._pool = psycopg2.pool.ThreadedConnectionPool(1, 4, self.dsn)
            logger.debug(
                "NHL connection pool created: %s:%d/%s",
                self._host,
                self._port,
                self._dbname,
            )
        return self._pool

    @contextmanager
    def _get_conn(self) -> Iterator[Any]:
        """Context manager that borrows a connection from the pool."""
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
        """Execute a SELECT query and return results as a DataFrame."""
        with self._get_conn() as conn:
            return pd.read_sql_query(query, conn, params=params)

    def execute(
        self,
        query: str,
        params: tuple[Any, ...] | dict[str, Any] | None = None,
    ) -> None:
        """Execute a single DML/DDL statement and commit."""
        with self._get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(query, params)
            conn.commit()

    def execute_many(
        self,
        query: str,
        params_list: list[tuple[Any, ...]] | list[dict[str, Any]],
    ) -> None:
        """Execute a parameterised statement for each item in params_list."""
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
        """Execute with individual cur.execute() calls per dict.

        Iterates with individual ``cur.execute`` calls so that
        ``%(key)s`` placeholders are resolved against dict params
        reliably across all supported psycopg2 versions.

        Per-row error handling: bad rows are logged and skipped rather
        than rolling back the entire batch.
        """
        if not params_list:
            return
        errors = 0
        with self._get_conn() as conn:
            with conn.cursor() as cur:
                for params in params_list:
                    try:
                        cur.execute(query, params)
                    except Exception:
                        conn.rollback()
                        errors += 1
                        logger.warning(
                            "NHL execute_many_dicts: skipped bad row (%d errors so far): %s",
                            errors,
                            {k: v for k, v in params.items() if k in ("game_id", "player_id", "season")},
                            exc_info=True,
                        )
            conn.commit()
        if errors:
            logger.warning(
                "NHL execute_many_dicts completed with %d/%d errors",
                errors,
                len(params_list),
            )

    def ensure_schema(self) -> None:
        """Create all NHL tables and indexes if they do not already exist."""
        sql = _SCHEMA_PATH.read_text()
        with self._get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
            conn.commit()
        logger.info("NHL schema ensured (tables + indexes)")

    def close(self) -> None:
        """Close all connections in the pool and release resources."""
        if self._pool is not None:
            self._pool.closeall()
            self._pool = None
            logger.debug("NHL connection pool closed")
