"""NFL database connection pool.

Wraps psycopg2 with a threaded connection pool shared across all
feature extractors and ingestion modules.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd
import psycopg2
import psycopg2.pool

logger = logging.getLogger(__name__)


def _load_dotenv() -> dict[str, str]:
    """Read key=value pairs from .env in project root.

    Also populates os.environ for keys not already set, so that
    non-DB modules (KalshiAuth, OddsIngest, etc.) can read them.

    In test mode (SIBYL_TEST_MODE=1), only DB_* keys are injected
    into os.environ to prevent contamination of tests that rely on
    specific env vars being absent (e.g. ANTHROPIC_API_KEY).
    """
    env_file = Path(__file__).resolve().parents[4] / ".env"
    vals: dict[str, str] = {}
    test_mode = os.environ.get("SIBYL_TEST_MODE") == "1"
    if env_file.is_file():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                k, v = k.strip(), v.strip()
                vals[k] = v
                if k not in os.environ:
                    if test_mode and not k.startswith("DB_"):
                        continue
                    os.environ[k] = v
    return vals


@dataclass
class NFLDatabaseConfig:
    host: str = "localhost"
    port: int = 5544
    dbname: str = "devdb01"
    user: str = "dro"
    password: str = ""
    min_connections: int = 1
    max_connections: int = 10

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> NFLDatabaseConfig:
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})

    @classmethod
    def from_env(cls) -> NFLDatabaseConfig:
        dotenv = _load_dotenv()

        def _get(key: str, default: str) -> str:
            return os.getenv(key) or dotenv.get(key) or default

        return cls(
            host=_get("DB_HOST", "localhost"),
            port=int(_get("DB_PORT", "5544")),
            dbname=_get("DB_NAME", "devdb01"),
            user=_get("DB_USER", "dro"),
            password=_get("DB_PASSWORD", ""),
        )


class NFLDatabase:
    """Thread-safe PostgreSQL connection pool for NFL data."""

    def __init__(self, config: NFLDatabaseConfig | None = None) -> None:
        self.config = config or NFLDatabaseConfig()
        self._pool: psycopg2.pool.ThreadedConnectionPool | None = None
        self._pool_lock = threading.Lock()

    @property
    def dsn(self) -> str:
        c = self.config
        return f"host={c.host} port={c.port} dbname={c.dbname} user={c.user} password={c.password}"

    def _get_pool(self) -> psycopg2.pool.ThreadedConnectionPool:
        """Return the connection pool, creating it if needed.

        Uses double-check locking to avoid creating multiple pools
        when called concurrently from multiple threads.
        """
        if self._pool is None:
            with self._pool_lock:
                if self._pool is None:
                    self._pool = psycopg2.pool.ThreadedConnectionPool(
                        self.config.min_connections,
                        self.config.max_connections,
                        self.dsn,
                    )
        return self._pool

    @contextmanager
    def get_connection(self) -> Iterator[Any]:
        pool = self._get_pool()
        conn = pool.getconn()
        try:
            yield conn
        finally:
            pool.putconn(conn)

    def fetch_all(
        self,
        query: str,
        params: tuple[Any, ...] | None = None,
    ) -> list[tuple[Any, ...]]:
        pool = self._get_pool()
        conn = pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(query, params)
                return list(cur.fetchall())
        finally:
            pool.putconn(conn)

    def fetch_one(
        self,
        query: str,
        params: tuple[Any, ...] | None = None,
    ) -> tuple[Any, ...] | None:
        pool = self._get_pool()
        conn = pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(query, params)
                result = cur.fetchone()
                return tuple(result) if result is not None else None
        finally:
            pool.putconn(conn)

    def fetch_dataframe(
        self,
        query: str,
        params: tuple[Any, ...] | None = None,
    ) -> Any:
        """Execute query and return pandas DataFrame."""
        pool = self._get_pool()
        conn = pool.getconn()
        try:
            return pd.read_sql_query(query, conn, params=params)
        finally:
            pool.putconn(conn)

    def execute(
        self,
        query: str,
        params: tuple[Any, ...] | dict[str, Any] | None = None,
    ) -> None:
        pool = self._get_pool()
        conn = pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(query, params)
            conn.commit()
        finally:
            pool.putconn(conn)

    def close(self) -> None:
        if self._pool is not None:
            self._pool.closeall()
            self._pool = None
