"""NFL database connection pool.

Wraps psycopg2 with a threaded connection pool shared across all
feature extractors and ingestion modules.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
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


def _load_dotenv() -> dict[str, str]:
    """Read key=value pairs from .env in project root.

    Also populates os.environ for keys not already set, so that
    non-DB modules (KalshiAuth, OddsIngest, etc.) can read them.

    In test mode (SIBYL_TEST_MODE=1), no keys are injected into
    os.environ to prevent contamination of default-config tests.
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
                if k not in os.environ and not test_mode:
                    os.environ[k] = v
    return vals


@dataclass
class NFLDatabaseConfig:
    host: str = "localhost"
    port: int = 5432
    dbname: str = "sibyl"
    user: str = "sibyl"
    password: str = ""
    min_connections: int = 1
    max_connections: int = 10
    # Bound individual queries so a slow/locked DB query can't hold a thread
    # for the full 30-minute systemd TimeoutStartSec (OPS #2878).  120 s is
    # generous for any real retrain query; raise if a legitimate query ever
    # exceeds it.  Units: milliseconds (PostgreSQL statement_timeout).
    statement_timeout_ms: int = 120_000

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
            port=int(_get("DB_PORT", "5432")),
            dbname=_get("DB_NAME", "sibyl"),
            user=_get("DB_USER", "sibyl"),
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
        """Return the libpq DSN string (excludes password for log safety)."""
        c = self.config
        return f"host={c.host} port={c.port} dbname={c.dbname} user={c.user} connect_timeout=10"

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
                        password=self.config.password,
                        options=f"-c statement_timeout={self.config.statement_timeout_ms}",
                    )
        return self._pool

    def _fresh_connection(self) -> Any:
        """Get a fresh connection from the pool, resetting stale pools if needed."""
        pool = self._get_pool()
        conn = pool.getconn()
        return conn

    def _return_connection(self, conn: Any, *, close: bool = False) -> None:
        """Return a connection to the pool, optionally closing it first."""
        pool = self._get_pool()
        pool.putconn(conn, close=close)

    @contextmanager
    def get_connection(self) -> Iterator[Any]:
        """Borrow a connection from the pool.

        The connection is returned to the pool when the context exits.
        For transient error retry, use the individual query methods
        (fetch_all, fetch_one, execute, fetch_dataframe) which have
        built-in retry logic with exponential backoff.
        """
        conn = self._fresh_connection()
        try:
            yield conn
        finally:
            self._return_connection(conn)

    def fetch_all(
        self,
        query: str,
        params: tuple[Any, ...] | None = None,
    ) -> list[tuple[Any, ...]]:
        for attempt in range(_MAX_RETRIES):
            conn = self._fresh_connection()
            try:
                with conn.cursor() as cur:
                    cur.execute(query, params)
                    result = list(cur.fetchall())
                self._return_connection(conn)
                return result
            except _TRANSIENT_ERRORS as exc:
                self._return_connection(conn, close=True)
                if attempt < _MAX_RETRIES - 1:
                    delay = _BACKOFF_DELAYS[attempt]
                    logger.warning(
                        "NFL fetch_all transient error (attempt %d/%d), retrying in %.1fs: %s",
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
        return []  # pragma: no cover

    def fetch_one(
        self,
        query: str,
        params: tuple[Any, ...] | None = None,
    ) -> tuple[Any, ...] | None:
        for attempt in range(_MAX_RETRIES):
            conn = self._fresh_connection()
            try:
                with conn.cursor() as cur:
                    cur.execute(query, params)
                    result = cur.fetchone()
                self._return_connection(conn)
                return tuple(result) if result is not None else None
            except _TRANSIENT_ERRORS as exc:
                self._return_connection(conn, close=True)
                if attempt < _MAX_RETRIES - 1:
                    delay = _BACKOFF_DELAYS[attempt]
                    logger.warning(
                        "NFL fetch_one transient error (attempt %d/%d), retrying in %.1fs: %s",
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
        return None  # pragma: no cover

    def fetch_dataframe(
        self,
        query: str,
        params: tuple[Any, ...] | None = None,
    ) -> Any:
        """Execute query and return pandas DataFrame.

        Uses a psycopg2 cursor directly instead of pd.read_sql_query so we
        avoid the pandas DBAPI2 deprecation warning (pandas 2.x only supports
        SQLAlchemy connectables).  The statement_timeout set on the pool
        connection bounds each query and prevents the thread from blocking for
        the full systemd TimeoutStartSec when the DB is slow or locked.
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
                    f"NFL fetch_dataframe exceeded the "
                    f"{self.config.statement_timeout_ms}ms statement_timeout "
                    f"(not retried -- a statement-timeout kill is deterministic): {exc}"
                ) from exc
            except _TRANSIENT_ERRORS as exc:
                self._return_connection(conn, close=True)
                if attempt < _MAX_RETRIES - 1:
                    delay = _BACKOFF_DELAYS[attempt]
                    logger.warning(
                        "NFL fetch_dataframe transient error (attempt %d/%d), "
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
                        "NFL execute transient error (attempt %d/%d), retrying in %.1fs: %s",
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

    def pool_stats(self) -> dict[str, int]:
        """Return connection pool statistics.

        Safely reads internal pool state to report min/max/used/available
        connections.  Returns zeroes if the pool has not been initialized.
        """
        pool = self._pool
        if pool is None:
            cfg = self.config
            return {
                "min_connections": cfg.min_connections,
                "max_connections": cfg.max_connections,
                "used_connections": 0,
                "available_connections": 0,
            }
        # ThreadedConnectionPool inherits _pool (list) and _used (dict)
        # from AbstractConnectionPool.  Access under the pool's lock.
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
        if self._pool is not None:
            self._pool.closeall()
            self._pool = None
