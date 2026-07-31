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
import re
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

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
                    # RealDictRow already IS a dict subclass; dict(row) made a
                    # second full copy of every row. On a 15k-row read that is
                    # 15k redundant dicts of short-lived small objects — half the
                    # allocation churn behind the 2026-07-31 heap fragmentation.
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


# --- Test-pollution chokepoint (2026-07-30) --------------------------------
#
# Two separate incidents in one day had TESTS writing real production data:
# 31 fabricated rows in `paper_ledger_events`, and 23 fabricated `strategy_trials`
# rows that inflated the `rstrat` DSR multiple-testing floor 40 -> 63, corrupting
# a PRE-REGISTERED input to the 2026-08-19 decision look. PR #1568 fixed the
# first at its own chokepoint; a sweep then measured 198 tests reaching real
# state, so per-fixture discipline demonstrably does not hold.
#
# This is the general chokepoint. It lives INSIDE get_db() rather than in a
# conftest monkeypatch because dozens of modules do `from sibyl.db import
# get_db` at import time — patching the module attribute cannot reach those
# early-bound references (measured: 27 pool opens still escaped). It also
# covers the eight stores whose `__init__(self) -> None: self._db = get_db()`
# makes dependency injection structurally impossible (chat_ops/actions.py,
# learning/lessons.py, research/queue.py, dispatch/queue.py, ...).
#
# WRITE-ONLY, deliberately: refusing every ambient resolution costs 245 tests
# to remediate and breaks read paths that legitimately fail soft; refusing only
# mutating SQL costs 66 for the same protection. The goal is to stop tests
# WRITING real state, not to forbid them reading.
_MUTATING_SQL = (
    "INSERT",
    "UPDATE",
    "DELETE",
    "TRUNCATE",
    "DROP",
    "ALTER",
    "CREATE",
    "COPY",
    "MERGE",
)
# Word-boundary form, for scanning INSIDE a CTE body rather than at the head.
# A bare substring scan is wrong: `created_at` — 57 source files — contains
# "CREATE", and because this guard raises a BaseException a false positive is
# not a soft failure; it tears through every `except Exception` and kills a
# legitimate read-only CTE outright.
_MUTATING_TOKEN = re.compile(r"\b(?:" + "|".join(_MUTATING_SQL) + r")\b")
_ALLOW_AMBIENT_ENV = "SIBYL_ALLOW_AMBIENT_DB_IN_TESTS"


class AmbientDbWriteUnderTest(BaseException):
    """A test issued mutating SQL through the ambient connection pool.

    ``BaseException`` for the same reason as
    ``learning.paper_ledger.AmbientDbWriteUnderTest`` (#1568): nearly every
    writer in this codebase is fail-soft and wraps its DB work in
    ``except Exception`` ("the shadow path must never break trading"), so an
    ``Exception`` subclass would be swallowed somewhere in that chain and the
    guard would be *silently inert* — exactly the failure mode it exists to
    prevent.

    Fix a test that trips this by injecting a database (``db=``/``_get_db``
    patch) or pointing it at a fixture DB. Integration tests that intend to
    reach devdb set ``SIBYL_ALLOW_AMBIENT_DB_IN_TESTS=1``.
    """


def _ambient_writes_forbidden() -> bool:
    """True when mutating SQL on the ambient pool must be refused.

    Both conditions are load-bearing (mirroring #1568): a stray exported
    ``PYTEST_CURRENT_TEST`` must not arm a ``BaseException`` inside a live
    daemon, and a production process never imports pytest — so requiring the
    module too makes an env-var leak inert and keeps the guard out of
    subprocesses, which inherit the variable but not the interpreter state.
    """
    if os.environ.get(_ALLOW_AMBIENT_ENV) == "1":
        return False
    return bool(os.environ.get("PYTEST_CURRENT_TEST") and "pytest" in sys.modules)


def _sql_text(sql: Any) -> str:
    """Normalize a psycopg2 query argument to inspectable upper-case text.

    Three shapes reach ``cursor.execute`` and none is plain ``str``:
    ``bytes`` (psycopg2 accepts it), ``psycopg2.sql`` Composables, and text
    with a leading comment. The Composable case is the dangerous one — its
    ``str()`` is a *repr* (``Composed([SQL('INSERT INTO '), Identifier(...)``),
    so a naive leading-keyword check reads "COMPOSED" and waves the write
    straight through. Verified against psycopg2 before this was written.
    """
    text = sql.decode("utf-8", "replace") if isinstance(sql, bytes) else str(sql)
    while True:
        text = text.lstrip().lstrip("(").lstrip()
        if text.startswith("--"):  # line comment
            text = text.partition("\n")[2]
        elif text.startswith("/*"):  # block comment
            text = text.partition("*/")[2]
        else:
            return text.upper()


# psycopg2.sql Composables stringify to a repr, so the keyword is not leading.
_COMPOSABLE_HEADS = ("COMPOSED(", "SQL(", "IDENTIFIER(", "LITERAL(", "PLACEHOLDER(")


def _refuse(sql: Any) -> None:
    """Raise if ``sql``'s leading keyword mutates. Reads pass through."""
    head = _sql_text(sql)
    # Two shapes hide the verb from a leading-keyword check and need a token
    # scan of the whole string: `WITH ... AS (UPDATE ...)` CTEs, and the
    # Composable repr. Token-boundary matching keeps `created_at` (57 source
    # files, contains "CREATE") from tripping a BaseException on a read.
    if head.startswith("WITH") or head.startswith(_COMPOSABLE_HEADS):
        if _MUTATING_TOKEN.search(head):
            raise AmbientDbWriteUnderTest(
                f"mutating SQL via the ambient pool under pytest: {head[:120]}"
            )
        return
    if head.startswith(_MUTATING_SQL):
        raise AmbientDbWriteUnderTest(
            f"mutating SQL via the ambient pool under pytest: {head[:120]}"
        )


# Escapes that hand back a RAW psycopg2 handle, from which anything can be
# written with no proxy in the path (`db._get_pool().getconn().cursor()`).
# A blanket `__getattr__` passthrough forwards these happily, so they are
# named and refused. `SibylDatabase`'s remaining surface is reads
# (`fetch_one`/`fetch_all`/`*_dicts`/`dsn`/`pool_stats`/`close`) plus the four
# methods wrapped below — pinned by `test_proxy_covers_the_whole_write_surface`
# so the surface cannot grow a new writer silently.
_RAW_HANDLE_ATTRS = frozenset({"_fresh_connection", "_get_pool", "_return_connection", "_pool"})


class _WriteRefusingDb:
    """Delegating proxy that refuses mutating SQL, passing reads through.

    Only wraps the ambient singleton under pytest; production returns the
    real ``SibylDatabase`` untouched.
    """

    def __init__(self, inner: SibylDatabase) -> None:
        # Name-mangled: a plain `self._inner` is reachable as `db._inner`,
        # which hands back the unguarded database.
        self.__inner = inner

    def __getattr__(self, name: str) -> Any:
        if name in _RAW_HANDLE_ATTRS:
            raise AmbientDbWriteUnderTest(
                f"{name!r} hands back a raw pooled connection, which bypasses the "
                "write guard entirely. Inject a database into this test instead."
            )
        return getattr(self.__inner, name)

    def execute(self, query: Any, *a: Any, **kw: Any) -> Any:
        _refuse(query)
        return self.__inner.execute(query, *a, **kw)

    def execute_returning(self, query: Any, *a: Any, **kw: Any) -> Any:
        _refuse(query)
        return self.__inner.execute_returning(query, *a, **kw)

    # NOT @contextmanager: that would defer the inner call to __enter__, and
    # `tests/unit/monitoring/conftest.py` patches these to RAISE ON CALL as its
    # unit-isolation seam (with an explicit test asserting that). Deferring
    # silently disabled that isolation. Call through eagerly, wrap the result.
    def transaction(self) -> Any:
        return _RefusingCm(self.__inner.transaction())

    def get_connection(self) -> Any:
        return _RefusingCm(self.__inner.get_connection())


class _RefusingCm:
    """Wraps a connection context manager so its cursors refuse mutating SQL."""

    def __init__(self, inner_cm: Any) -> None:
        self._cm = inner_cm

    def __enter__(self) -> Any:
        return _RefusingConnection(self._cm.__enter__())

    def __exit__(self, *exc: Any) -> Any:
        return self._cm.__exit__(*exc)


class _RefusingConnection:
    """Connection proxy whose cursors refuse mutating SQL."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def cursor(self, *a: Any, **kw: Any) -> Any:
        """Return a cursor usable BOTH directly and as a context manager.

        A ``@contextmanager`` here would only work for ``with conn.cursor()``.
        Two real call sites take a bare cursor —
        ``learning/pg_event_bus.py:598`` and
        ``monitoring/calibration_tracker.py:355`` — and would have received a
        ``_GeneratorContextManager`` instead: their ``cur.execute(...)`` would
        raise ``AttributeError``, get swallowed by the surrounding fail-soft
        handler, and the guard would report nothing while the write silently
        vanished. Returning a dual-use proxy covers both shapes.
        """
        return _RefusingCursor(self._inner.cursor(*a, **kw))


class _RefusingCursor:
    """Cursor proxy: the write methods refuse mutating SQL.

    Dual-use — direct (``cur = conn.cursor()``) and as a context manager
    (``with conn.cursor() as cur``), because the codebase does both.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def __iter__(self) -> Iterator[Any]:
        return iter(self._inner)

    def __enter__(self) -> _RefusingCursor:
        self._inner.__enter__()
        return self

    def __exit__(self, *exc: Any) -> Any:
        return self._inner.__exit__(*exc)

    # psycopg2's bulk/procedure paths never pass their SQL through execute(),
    # so `__getattr__` would forward them straight to the raw cursor. Nothing
    # in src/ calls them today, but "COPY" is in _MUTATING_SQL — the intent to
    # block it is explicit, and one future bulk writer would void the guard.
    def copy_expert(self, sql: Any, *a: Any, **kw: Any) -> Any:
        _refuse(sql)
        return self._inner.copy_expert(sql, *a, **kw)

    def copy_from(self, *a: Any, **kw: Any) -> Any:
        raise AmbientDbWriteUnderTest("copy_from via the ambient pool under pytest")

    def callproc(self, *a: Any, **kw: Any) -> Any:
        raise AmbientDbWriteUnderTest("callproc via the ambient pool under pytest")

    def execute(self, query: Any, *a: Any, **kw: Any) -> Any:
        _refuse(query)
        return self._inner.execute(query, *a, **kw)

    def executemany(self, query: Any, *a: Any, **kw: Any) -> Any:
        _refuse(query)
        return self._inner.executemany(query, *a, **kw)


def is_ambient_test_proxy(db: Any) -> bool:
    """True if ``db`` is the under-test ambient proxy (not an injected fake).

    Lets a conftest seal a writer ONLY when it resolved the ambient pool,
    leaving tests that inject their own double (the correct pattern) working
    exactly as before.
    """
    return isinstance(db, _WriteRefusingDb)


_db_proxy: Any = None


def get_db() -> SibylDatabase:
    """Return the shared SibylDatabase singleton (created on first call).

    Under pytest the singleton is wrapped so mutating SQL is refused — see
    :class:`AmbientDbWriteUnderTest`.
    """
    global _db, _db_proxy
    if _db is None:
        with _db_lock:
            if _db is None:
                _db = SibylDatabase.from_env()
                _db_proxy = None
    if _ambient_writes_forbidden():
        # Memoized so `get_db() is get_db()` still holds — several callers
        # cache the handle and compare identity.
        if _db_proxy is None:
            _db_proxy = _WriteRefusingDb(_db)
        return cast("SibylDatabase", _db_proxy)
    return _db


def reset_db() -> None:
    """Close and discard the singleton (useful for tests)."""
    global _db, _db_proxy
    with _db_lock:
        if _db is not None:
            _db.close()
            _db = None
        _db_proxy = None
