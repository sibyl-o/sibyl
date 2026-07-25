"""Shared PostgreSQL connection pool for Sibyl system tables.

Provides a thread-safe connection pool with retry logic for the model
registry, research registry, paper trading state, allocation state,
and event bus tables.  Follows the same pattern as
``sibyl.domains.nfl.db.NFLDatabase`` but with a smaller pool (max 5)
since system-level operations are less concurrent than domain queries.

Connection Pool Architecture
----------------------------
Sibyl uses 4 independent PostgreSQL connection pools, all connecting to
the SAME database instance. This is intentional: each pool serves a
different table group with different concurrency patterns.

::

    Pool       | Module                      | max | Tables
    -----------+-----------------------------+-----+---------------------------
    system     | sibyl.db (this file)        |   5 | model_registry, research_*,
               |                             |     | paper_trading_*, sibyl_events
    nfl        | sibyl.domains.nfl.db        |  10 | games, plays, nextgen_*
    mlb        | sibyl.domains.mlb.db        |   4 | mlb_games, mlb_*_stats
    nhl        | sibyl.domains.nhl.db        |   4 | nhl_games, nhl_*_stats
    -----------+-----------------------------+-----+---------------------------
    TOTAL                                       23

No table overlap. No cross-pool queries. Zero risk of pool-level deadlock.
Ensure PostgreSQL max_connections >= 23 + headroom for CLI/migrations.
Health check: ``GET /api/db-health`` (ops_dashboard.py).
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

import psycopg2
import psycopg2.extras
import psycopg2.pool

logger = logging.getLogger(__name__)

_TRANSIENT_ERRORS = (psycopg2.OperationalError, psycopg2.InterfaceError)
_MAX_RETRIES = 3
_BACKOFF_DELAYS = (0.5, 1.0, 2.0)


def _load_dotenv() -> dict[str, str]:
    """Read key=value pairs from .env in project root.

    Populates ``os.environ`` for keys not already set.  In test mode
    (``SIBYL_TEST_MODE=1``), no keys are injected to prevent
    contamination of default-config tests.
    """
    env_file = Path(__file__).resolve().parents[2] / ".env"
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


def connect_host(host: str) -> str:
    """Resolve a connection host, IPv4-first, for the libpq ``host`` keyword.

    Plain ``localhost`` is dual-stack and libpq picks the order from
    ``getaddrinfo`` — IPv6 ``::1`` first on macOS. When the dev Postgres (or its
    Docker port-forward) is IPv4-only, that dead ``::1`` attempt eats up to
    ``connect_timeout`` seconds before falling back: ~33ms vs ~5ms in isolation,
    but under ``pytest -n 4`` it cascaded into the ``localhost (::1) ... timeout
    expired`` failures that flaked pre-push for months. We can't just pin
    ``127.0.0.1`` — the gmk self-hosted CI runners' Postgres service is
    IPv6-bound and refuses ``127.0.0.1``. So emit BOTH, IPv4 first: libpq tries
    ``127.0.0.1`` (connects fast on dev, refuses fast on CI) then ``::1`` — quick
    in either environment. Applied only in the connection DSN, so ``config.host``
    (and ``to_url``, used by alembic) keep the plain value.
    """
    return "127.0.0.1,::1" if host in ("localhost", "::1") else host


_connect_host = connect_host  # back-compat alias for existing internal callers


@dataclass
class SibylDatabaseConfig:
    host: str = "localhost"
    port: int = 5432
    dbname: str = "sibyl"
    user: str = "sibyl"
    password: str = ""
    min_connections: int = 1
    # Audit 2026-05-02 W4 §3.4 / M11: dashboard alone needs ~9
    # connections (5-pool + ChatActionsListener + PgEventBus +
    # festina/scrapers). Default of 5 caused intermittent pool
    # exhaustion under burst polling. 16 gives the dashboard
    # comfortable headroom; per-process callers (CLI, paper traders,
    # ingestion jobs) override via DB_MAX_CONNECTIONS env var.
    max_connections: int = 16

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> SibylDatabaseConfig:
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})

    @classmethod
    def from_env(cls) -> SibylDatabaseConfig:
        dotenv = _load_dotenv()

        def _get(key: str, default: str) -> str:
            return os.getenv(key) or dotenv.get(key) or default

        return cls(
            host=_get("DB_HOST", "localhost"),
            port=int(_get("DB_PORT", "5432")),
            dbname=_get("DB_NAME", "sibyl"),
            user=_get("DB_USER", "sibyl"),
            password=_get("DB_PASSWORD", ""),
            min_connections=int(_get("DB_MIN_CONNECTIONS", "1")),
            max_connections=int(_get("DB_MAX_CONNECTIONS", "16")),
        )

    def to_url(self) -> str:
        """Build a libpq-style postgresql:// URL.

        Used by alembic env.py + the `sibyl db` CLI so alembic and the
        application read the same connection from the same source.
        Password is URL-encoded to handle special chars (@, /, ?).
        """
        from urllib.parse import quote_plus

        if self.password:
            auth = f"{self.user}:{quote_plus(self.password)}@"
        else:
            auth = f"{self.user}@"
        return f"postgresql://{auth}{self.host}:{self.port}/{self.dbname}"


class SibylDatabase:
    """Thread-safe PostgreSQL connection pool for Sibyl system tables."""

    def __init__(self, config: SibylDatabaseConfig | None = None) -> None:
        self.config = config or SibylDatabaseConfig()
        self._pool: psycopg2.pool.ThreadedConnectionPool | None = None
        self._pool_lock = threading.Lock()

    @classmethod
    def from_env(cls) -> SibylDatabase:
        return cls(config=SibylDatabaseConfig.from_env())

    @property
    def dsn(self) -> str:
        c = self.config
        host = _connect_host(c.host)  # IPv4-first for localhost; see _connect_host
        return f"host={host} port={c.port} dbname={c.dbname} user={c.user} connect_timeout=10"

    def _get_pool(self) -> psycopg2.pool.ThreadedConnectionPool:
        if self._pool is None:
            with self._pool_lock:
                if self._pool is None:
                    self._pool = psycopg2.pool.ThreadedConnectionPool(
                        self.config.min_connections,
                        self.config.max_connections,
                        self.dsn,
                        password=self.config.password,
                    )
        return self._pool

    def _fresh_connection(self) -> Any:
        pool = self._get_pool()
        return pool.getconn()

    def _return_connection(self, conn: Any, *, close: bool = False) -> None:
        pool = self._get_pool()
        pool.putconn(conn, close=close)

    @contextmanager
    def get_connection(self) -> Iterator[Any]:
        """Borrow a connection from the pool (auto-returned on exit).

        Rolls back any uncommitted transaction on exit to prevent
        dirty connections from leaking into the pool.
        """
        conn = self._fresh_connection()
        try:
            yield conn
        finally:
            try:
                conn.rollback()
            except Exception:
                pass
            self._return_connection(conn)

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        """Borrow a connection, auto-commit on success, rollback on error."""
        conn = self._fresh_connection()
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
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
                # Close the physical connection so partial state is discarded,
                # and swallow any pool errors to avoid masking the original.
                try:
                    self._return_connection(conn, close=True)
                except Exception:
                    logger.warning("pool putconn failed on transient path", exc_info=True)
                if attempt < _MAX_RETRIES - 1:
                    delay = _BACKOFF_DELAYS[attempt]
                    logger.warning(
                        "db fetch_all transient error (attempt %d/%d), retrying in %.1fs: %s",
                        attempt + 1,
                        _MAX_RETRIES,
                        delay,
                        exc,
                    )
                    time.sleep(delay)
                else:
                    raise
            except BaseException:
                conn.rollback()
                self._return_connection(conn)
                raise
        return []  # pragma: no cover

    def fetch_all_dicts(
        self,
        query: str,
        params: tuple[Any, ...] | None = None,
    ) -> list[dict[str, Any]]:
        """Execute query and return rows as dicts (via RealDictCursor)."""
        for attempt in range(_MAX_RETRIES):
            conn = self._fresh_connection()
            try:
                with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                    cur.execute(query, params)
                    result = [dict(row) for row in cur.fetchall()]
                self._return_connection(conn)
                return result
            except _TRANSIENT_ERRORS as exc:
                # Close the physical connection so partial state is discarded,
                # and swallow any pool errors to avoid masking the original.
                try:
                    self._return_connection(conn, close=True)
                except Exception:
                    logger.warning("pool putconn failed on transient path", exc_info=True)
                if attempt < _MAX_RETRIES - 1:
                    delay = _BACKOFF_DELAYS[attempt]
                    logger.warning(
                        "db fetch_all_dicts transient error (attempt %d/%d), retrying in %.1fs: %s",
                        attempt + 1,
                        _MAX_RETRIES,
                        delay,
                        exc,
                    )
                    time.sleep(delay)
                else:
                    raise
            except BaseException:
                conn.rollback()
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
                # Close the physical connection so partial state is discarded,
                # and swallow any pool errors to avoid masking the original.
                try:
                    self._return_connection(conn, close=True)
                except Exception:
                    logger.warning("pool putconn failed on transient path", exc_info=True)
                if attempt < _MAX_RETRIES - 1:
                    delay = _BACKOFF_DELAYS[attempt]
                    logger.warning(
                        "db fetch_one transient error (attempt %d/%d), retrying in %.1fs: %s",
                        attempt + 1,
                        _MAX_RETRIES,
                        delay,
                        exc,
                    )
                    time.sleep(delay)
                else:
                    raise
            except BaseException:
                conn.rollback()
                self._return_connection(conn)
                raise
        return None  # pragma: no cover

    def fetch_one_dict(
        self,
        query: str,
        params: tuple[Any, ...] | None = None,
    ) -> dict[str, Any] | None:
        """Execute query and return a single row as a dict."""
        for attempt in range(_MAX_RETRIES):
            conn = self._fresh_connection()
            try:
                with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                    cur.execute(query, params)
                    result = cur.fetchone()
                self._return_connection(conn)
                return dict(result) if result is not None else None
            except _TRANSIENT_ERRORS as exc:
                # Close the physical connection so partial state is discarded,
                # and swallow any pool errors to avoid masking the original.
                try:
                    self._return_connection(conn, close=True)
                except Exception:
                    logger.warning("pool putconn failed on transient path", exc_info=True)
                if attempt < _MAX_RETRIES - 1:
                    delay = _BACKOFF_DELAYS[attempt]
                    logger.warning(
                        "db fetch_one_dict transient error (attempt %d/%d), retrying in %.1fs: %s",
                        attempt + 1,
                        _MAX_RETRIES,
                        delay,
                        exc,
                    )
                    time.sleep(delay)
                else:
                    raise
            except BaseException:
                conn.rollback()
                self._return_connection(conn)
                raise
        return None  # pragma: no cover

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
                # Close the physical connection so partial state is discarded,
                # and swallow any pool errors to avoid masking the original.
                try:
                    self._return_connection(conn, close=True)
                except Exception:
                    logger.warning("pool putconn failed on transient path", exc_info=True)
                if attempt < _MAX_RETRIES - 1:
                    delay = _BACKOFF_DELAYS[attempt]
                    logger.warning(
                        "db execute transient error (attempt %d/%d), retrying in %.1fs: %s",
                        attempt + 1,
                        _MAX_RETRIES,
                        delay,
                        exc,
                    )
                    time.sleep(delay)
                else:
                    raise
            except BaseException:
                conn.rollback()
                self._return_connection(conn)
                raise

    def execute_returning(
        self,
        query: str,
        params: tuple[Any, ...] | dict[str, Any] | None = None,
    ) -> tuple[Any, ...] | None:
        """Execute a query with RETURNING clause and return the row."""
        for attempt in range(_MAX_RETRIES):
            conn = self._fresh_connection()
            try:
                with conn.cursor() as cur:
                    cur.execute(query, params)
                    result = cur.fetchone()
                conn.commit()
                self._return_connection(conn)
                return tuple(result) if result is not None else None
            except _TRANSIENT_ERRORS as exc:
                # Close the physical connection so partial state is discarded,
                # and swallow any pool errors to avoid masking the original.
                try:
                    self._return_connection(conn, close=True)
                except Exception:
                    logger.warning("pool putconn failed on transient path", exc_info=True)
                if attempt < _MAX_RETRIES - 1:
                    delay = _BACKOFF_DELAYS[attempt]
                    logger.warning(
                        "db execute_returning transient error "
                        "(attempt %d/%d), retrying in %.1fs: %s",
                        attempt + 1,
                        _MAX_RETRIES,
                        delay,
                        exc,
                    )
                    time.sleep(delay)
                else:
                    raise
            except BaseException:
                conn.rollback()
                self._return_connection(conn)
                raise
        return None  # pragma: no cover

    def pool_stats(self) -> dict[str, int]:
        pool = self._pool
        if pool is None:
            cfg = self.config
            return {
                "min_connections": cfg.min_connections,
                "max_connections": cfg.max_connections,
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
        if self._pool is not None:
            self._pool.closeall()
            self._pool = None


# ── Module-level singleton ──────────────────────────────────────────

_db: SibylDatabase | None = None
_db_lock = threading.Lock()


def get_db() -> SibylDatabase:
    """Return the shared SibylDatabase singleton (created on first call)."""
    global _db
    if _db is None:
        with _db_lock:
            if _db is None:
                _db = SibylDatabase.from_env()
    return _db


def reset_db() -> None:
    """Close and discard the singleton (useful for tests)."""
    global _db
    with _db_lock:
        if _db is not None:
            _db.close()
            _db = None
