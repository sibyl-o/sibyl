"""TrainSandbox: the local, read-only SQLite file where hunt kill queries run (PR3).

A generated (LLM-written) SQL query never runs on gmk's PostgreSQL. The packet
builder (``scripts/hunt/build_packets.py``) exports TRAIN-only rows once per cycle
into a SQLite file, and every kill query, red-team objection query and adjudication
query runs here instead, through stdlib ``sqlite3``.

Defences, outermost first:

1. **Lexical.** ``run`` accepts one statement whose first keyword (after comments)
   is ``SELECT`` or ``WITH``; anything else is ``NOT_SELECT``. A second statement
   is ``MULTI_STATEMENT``.
2. **Connection.** The file is opened ``mode=ro`` through a ``file:`` URI, with
   ``PRAGMA query_only = ON`` and ``trusted_schema = OFF``, and extension loading
   stays disabled (the stdlib default).
3. **Authorizer.** ``set_authorizer`` admits only ``SQLITE_SELECT``,
   ``SQLITE_READ`` and ``SQLITE_FUNCTION`` (and denies the ``load_extension``
   function by name). Every other action code (INSERT/UPDATE/DELETE, CREATE/DROP,
   PRAGMA, ATTACH/DETACH, TRANSACTION, RECURSIVE, ...) is denied at prepare time:
   ``DENIED``.
4. **Time.** A progress handler aborts a query running past ``timeout_s``:
   ``TIMEOUT``.
5. **Size.** SQLite's own limits are lowered on the connection: no single string or blob
   VALUE above :data:`MAX_VALUE_BYTES` (``SQLITE_LIMIT_LENGTH``; ``randomblob(4e8)``,
   ``zeroblob``, ``printf('%.*c', ...)`` and derived strings fail inside SQLite before
   allocating: ``TOO_BIG``), no result row wider than :data:`MAX_RESULT_COLUMNS` columns
   (``SQLITE_LIMIT_COLUMN``; refused at prepare time, before any value is built:
   ``TOO_BIG`` "too many columns") and no statement text above :data:`MAX_SQL_BYTES`
   (``SQL_TOO_LONG``). ``SQLITE_LIMIT_LENGTH`` bounds each value, NOT a row, so one result
   row can hold up to ``MAX_RESULT_COLUMNS * MAX_VALUE_BYTES`` (64 MB) of values. A result
   above ``max_rows`` rows (``ROW_CAP``) or ``max_bytes`` bytes in total (``RESULT_CAP``)
   is refused, never silently truncated, because an adjudicator quotes result lines
   verbatim. Rows are fetched ONE at a time and the caps are checked after each, so at
   most one row (``MAX_RESULT_COLUMNS * MAX_VALUE_BYTES`` of values) is ever held past
   either cap.

Any other SQLite error (unknown table, syntax) is ``SQL_ERROR``. All refusals raise
:class:`SandboxRefused` with a ``code`` attribute.

``TrainSandbox.build`` writes the file: tables in name order, ``STRICT`` typed
columns, rows inserted in sorted order, so equal inputs give byte-identical files
whatever order the rows arrived in WITH THE SAME SQLite LIBRARY. The file is then chmod
0o444. The file's bytes are not a cross-machine identity: header bytes 96-99 hold the
writing library's version number. :meth:`TrainSandbox.dump_sha256` is the identity the
packet's ``content_sha256`` uses instead: a canonical JSON dump of every table (name,
declared columns, rows sorted) read back from the file. :func:`table_digest` is the same
per-table digest computed from the rows before they are written.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: Column types a sandbox table may declare (SQLite STRICT types).
COLUMN_TYPES = frozenset({"INTEGER", "REAL", "TEXT"})
#: Default wall-clock bound for one query.
DEFAULT_TIMEOUT_S = 30.0
#: Default result-size bound for one query.
DEFAULT_MAX_ROWS = 5000
#: Default bound on a result's total size (sum of value sizes, see :func:`_value_bytes`).
DEFAULT_MAX_BYTES = 8_000_000
#: SQLITE_LIMIT_LENGTH: the largest single string or blob value any query may build.
MAX_VALUE_BYTES = 1_000_000
#: SQLITE_LIMIT_COLUMN: the widest result row (every exported table is narrower; pinned by
#: test). One row is therefore at most MAX_RESULT_COLUMNS * MAX_VALUE_BYTES of values.
MAX_RESULT_COLUMNS = 64
#: SQLITE_LIMIT_SQL_LENGTH: the longest statement text (UTF-8 bytes).
MAX_SQL_BYTES = 100_000
#: VM instructions between progress-handler checks.
_PROGRESS_STEPS = 1000
#: Rows fetched per chunk while the caps are checked: one, so at most one row
#: (<= MAX_RESULT_COLUMNS * MAX_VALUE_BYTES) is held past a cap.
_FETCH_CHUNK = 1

_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")
_ALLOWED_ACTIONS = frozenset({sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION})
_DENIED_FUNCTIONS = frozenset({"load_extension"})
_LEADING_COMMENTS = re.compile(r"^(?:\s+|--[^\n]*(?:\n|$)|/\*.*?\*/)*", re.DOTALL)


class SandboxRefused(Exception):
    """A query the sandbox will not run, or could not finish. ``code`` names why."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


Row = tuple[Any, ...]


@dataclass(frozen=True)
class SandboxTable:
    """One exported TRAIN table: name, typed columns, rows (tuples in column order)."""

    name: str
    columns: tuple[tuple[str, str], ...]
    rows: Sequence[Row] = field(default_factory=list)

    def validate(self) -> None:
        if not _IDENT.match(self.name):
            raise ValueError(f"bad sandbox table name {self.name!r}")
        if not self.columns:
            raise ValueError(f"table {self.name} declares no columns")
        for col, typ in self.columns:
            if not _IDENT.match(col):
                raise ValueError(f"bad column name {col!r} in {self.name}")
            if typ not in COLUMN_TYPES:
                raise ValueError(f"bad column type {typ!r} for {self.name}.{col}")
        width = len(self.columns)
        for i, row in enumerate(self.rows):
            if len(row) != width:
                raise ValueError(f"{self.name} row {i} has {len(row)} values, expected {width}")


def _sort_key(row: Row) -> tuple[tuple[int, Any], ...]:
    # None sorts first; values of one column share a type (STRICT), so they compare.
    return tuple((0, 0) if v is None else (1, v) for v in row)


def _sorted_rows(table: SandboxTable) -> list[Row]:
    return sorted((tuple(r) for r in table.rows), key=_sort_key)


def table_digest(table: SandboxTable) -> str:
    """sha256 over the canonical JSON of (name, columns, sorted rows): order-free."""
    body = {
        "name": table.name,
        "columns": [list(c) for c in table.columns],
        "rows": [list(r) for r in _sorted_rows(table)],
    }
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _value_bytes(v: Any) -> int:
    if isinstance(v, str):
        return len(v.encode("utf-8"))
    if isinstance(v, bytes | bytearray | memoryview):
        return len(v)
    return 8  # INTEGER, REAL, NULL


def _first_keyword(query: str) -> str:
    rest = query[_LEADING_COMMENTS.match(query).end() :]  # type: ignore[union-attr]
    m = re.match(r"[A-Za-z]+", rest)
    return m.group(0).upper() if m else ""


class TrainSandbox:
    """A read-only connection to a built sandbox file. Use :meth:`open`."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        tables: frozenset[str],
        timeout_s: float,
        max_rows: int,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> None:
        self._conn = conn
        self.tables = tables
        self.timeout_s = timeout_s
        self.max_rows = max_rows
        self.max_bytes = max_bytes
        self._deadline = 0.0

    # ---- build -------------------------------------------------------------------
    @staticmethod
    def build(path: Path, tables: Iterable[SandboxTable]) -> dict[str, dict[str, Any]]:
        """Write a new sandbox file at ``path`` (refuses an existing one).

        Returns ``{table: {"columns": [[name, type], ...], "rows": n, "rows_sha256": d}}``
        for the packet manifest.
        """
        tabs = sorted(tables, key=lambda t: t.name)
        names = [t.name for t in tabs]
        if len(set(names)) != len(names):
            raise ValueError(f"duplicate sandbox table names: {names}")
        for t in tabs:
            t.validate()
        path = Path(path)
        # Reserve the path exclusively: an existing file is never overwritten.
        with open(path, "xb"):
            pass
        manifest: dict[str, dict[str, Any]] = {}
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA page_size = 4096")
            conn.execute("PRAGMA journal_mode = OFF")
            for t in tabs:
                cols = ", ".join(f"{c} {typ}" for c, typ in t.columns)
                conn.execute(f"CREATE TABLE {t.name} ({cols}) STRICT")
                marks = ", ".join("?" for _ in t.columns)
                rows = _sorted_rows(t)
                try:
                    conn.executemany(f"INSERT INTO {t.name} VALUES ({marks})", rows)
                except sqlite3.Error as exc:
                    raise ValueError(f"table {t.name}: {exc}") from exc
                manifest[t.name] = {
                    "columns": [list(c) for c in t.columns],
                    "rows": len(rows),
                    "rows_sha256": table_digest(t),
                }
            conn.commit()
        except BaseException:
            conn.close()
            path.unlink(missing_ok=True)
            raise
        conn.close()
        os.chmod(path, 0o444)
        return manifest

    @staticmethod
    def dump_sha256(path: Path) -> str:
        """sha256 of a canonical dump of the file's tables, independent of the SQLite
        library that wrote it: canonical JSON of ``[{name, columns, rows}]`` with tables in
        name order, columns as declared (``[name, type]``) and rows sorted."""
        uri = f"{Path(path).resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            names = sorted(
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name NOT LIKE 'sqlite_%'"
                )
            )
            body = []
            for name in names:
                if not _IDENT.match(name):
                    raise ValueError(f"unexpected table name {name!r}")
                cols = [
                    [str(r[1]), str(r[2]).upper()]
                    for r in conn.execute(f"PRAGMA table_info({name})")
                ]
                rows = [tuple(r) for r in conn.execute(f"SELECT * FROM {name}")]  # noqa: S608
                rows.sort(key=_sort_key)
                body.append({"name": name, "columns": cols, "rows": [list(r) for r in rows]})
        finally:
            conn.close()
        text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    # ---- open --------------------------------------------------------------------
    @classmethod
    def open(
        cls,
        path: Path,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_rows: int = DEFAULT_MAX_ROWS,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> TrainSandbox:
        path = Path(path).resolve()
        if not path.is_file():
            raise FileNotFoundError(path)
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA trusted_schema = OFF")
        names = frozenset(
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        )
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_VALUE_BYTES)
        conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, MAX_SQL_BYTES)
        conn.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, MAX_RESULT_COLUMNS)
        sb = cls(conn, names, timeout_s, max_rows, max_bytes)
        conn.set_authorizer(sb._authorize)
        conn.set_progress_handler(sb._progress, _PROGRESS_STEPS)
        return sb

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> TrainSandbox:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ---- guards ------------------------------------------------------------------
    @staticmethod
    def _authorize(
        action: int, arg1: str | None, arg2: str | None, db: str | None, trigger: str | None
    ) -> int:
        if action not in _ALLOWED_ACTIONS:
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() in _DENIED_FUNCTIONS:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def _progress(self) -> int:
        return 1 if time.monotonic() > self._deadline else 0

    # ---- run ---------------------------------------------------------------------
    def run(self, query: str) -> tuple[tuple[str, ...], list[Row]]:
        """Run one SELECT; return ``(column names, rows)`` or raise SandboxRefused."""
        if len(query.encode("utf-8")) > MAX_SQL_BYTES:
            raise SandboxRefused("SQL_TOO_LONG", f"query text above {MAX_SQL_BYTES} bytes")
        if _first_keyword(query) not in {"SELECT", "WITH"}:
            raise SandboxRefused("NOT_SELECT", "only a single SELECT (or WITH ... SELECT) runs")
        self._deadline = time.monotonic() + self.timeout_s
        rows: list[Row] = []
        size = 0
        try:
            cur = self._conn.execute(query)
            while True:
                chunk = cur.fetchmany(_FETCH_CHUNK)
                if not chunk:
                    break
                for r in chunk:
                    rows.append(tuple(r))
                    size += sum(_value_bytes(v) for v in r)
                    if len(rows) > self.max_rows:
                        cur.close()
                        raise SandboxRefused("ROW_CAP", f"more than {self.max_rows} rows")
                    if size > self.max_bytes:
                        cur.close()
                        raise SandboxRefused("RESULT_CAP", f"result above {self.max_bytes} bytes")
        except sqlite3.ProgrammingError as exc:
            if "one statement" in str(exc):
                raise SandboxRefused("MULTI_STATEMENT", str(exc)) from exc
            raise SandboxRefused("SQL_ERROR", str(exc)) from exc
        except sqlite3.DatabaseError as exc:
            msg = str(exc)
            if "not authorized" in msg or "prohibited" in msg:
                raise SandboxRefused("DENIED", msg) from exc
            if "interrupted" in msg:
                raise SandboxRefused("TIMEOUT", f"exceeded {self.timeout_s}s") from exc
            if "too many columns" in msg:
                raise SandboxRefused(
                    "TOO_BIG", f"{msg} (limit {MAX_RESULT_COLUMNS} columns)"
                ) from exc
            if "too big" in msg or "too large" in msg:
                raise SandboxRefused("TOO_BIG", f"{msg} (limit {MAX_VALUE_BYTES} bytes)") from exc
            raise SandboxRefused("SQL_ERROR", msg) from exc
        cols = tuple(d[0] for d in cur.description or ())
        return cols, rows
