"""NFL database connection pool.

Wraps psycopg2 with a threaded connection pool shared across all
feature extractors and ingestion modules.
"""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator

import pandas as pd
import psycopg2
import psycopg2.pool

logger = logging.getLogger(__name__)


@dataclass
class NFLDatabaseConfig:
    host: str = "localhost"
    port: int = 5544
    dbname: str = "devdb01"
    user: str = "dro"
    password: str = "sicillionbillions"
    min_connections: int = 1
    max_connections: int = 10

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> NFLDatabaseConfig:
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})

    @classmethod
    def from_env(cls) -> NFLDatabaseConfig:
        return cls(
            host=os.getenv("DB_HOST", "localhost"),
            port=int(os.getenv("DB_PORT", "5544")),
            dbname=os.getenv("DB_NAME", "devdb01"),
            user=os.getenv("DB_USER", "dro"),
            password=os.getenv("DB_PASSWORD", "sicillionbillions"),
        )


class NFLDatabase:
    """Thread-safe PostgreSQL connection pool for NFL data."""

    def __init__(self, config: NFLDatabaseConfig | None = None) -> None:
        self.config = config or NFLDatabaseConfig()
        self._pool: psycopg2.pool.ThreadedConnectionPool | None = None

    @property
    def dsn(self) -> str:
        c = self.config
        return f"host={c.host} port={c.port} dbname={c.dbname} user={c.user} password={c.password}"

    def _ensure_pool(self) -> None:
        if self._pool is None:
            self._pool = psycopg2.pool.ThreadedConnectionPool(
                self.config.min_connections,
                self.config.max_connections,
                self.dsn,
            )

    @contextmanager
    def get_connection(self) -> Iterator[Any]:
        self._ensure_pool()
        conn = self._pool.getconn()
        try:
            yield conn
        finally:
            self._pool.putconn(conn)

    def fetch_all(self, query: str, params: tuple[Any, ...] | None = None) -> list[tuple[Any, ...]]:
        self._ensure_pool()
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(query, params)
                return cur.fetchall()
        finally:
            self._pool.putconn(conn)

    def fetch_one(self, query: str, params: tuple[Any, ...] | None = None) -> tuple[Any, ...] | None:
        self._ensure_pool()
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(query, params)
                return cur.fetchone()
        finally:
            self._pool.putconn(conn)

    def fetch_dataframe(self, query: str, params: tuple[Any, ...] | None = None) -> Any:
        """Execute query and return pandas DataFrame."""
        self._ensure_pool()
        conn = self._pool.getconn()
        try:
            return pd.read_sql_query(query, conn, params=params)
        finally:
            self._pool.putconn(conn)

    def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        self._ensure_pool()
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(query, params)
            conn.commit()
        finally:
            self._pool.putconn(conn)

    def close(self) -> None:
        if self._pool is not None:
            self._pool.closeall()
            self._pool = None
