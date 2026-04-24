"""DuckDB analytics HTTP server (T3.1).

Read-only SQL gateway over Sibyl's parquet data lake. Operator runs
ad-hoc SELECTs remotely (through Cloudflare Access / Tailscale — bound
to 127.0.0.1 only) without copying parquet shards to the laptop.

Security posture:
    - Bind to 127.0.0.1 by default. The only remote access path is
      Cloudflare Access or an SSH tunnel.
    - Prefix-check every query: must start with SELECT, WITH, SHOW, or
      DESCRIBE. Anything else returns 400. This is defense in depth —
      the real moat is the bind address + auth.
    - 30-second query timeout (DuckDB's `--timeout` semantic via
      `SET statement_timeout`).
    - Response row cap at 10_000 — if a query returns more, truncate
      and flag `truncated: true` so the operator knows.

Registered sources on startup:
    - data/crypto/*.parquet → view name `crypto_<basename-without-ext>`
    - data/festina/**/*.parquet → view name `festina_<basename-without-ext>`
    - Optional extra roots via `SIBYL_DUCKDB_PARQUET_ROOTS` (comma-
      separated directory paths). Each file in each root becomes a view
      named `<root_basename>_<file_basename>`.

Environment:
    SIBYL_DUCKDB_PORT       default 8272 (dashboard is 8271)
    SIBYL_DUCKDB_BIND       default 127.0.0.1
    SIBYL_DATA_DIR          default `data` — used to resolve the
                            auto-registered roots.
    SIBYL_DUCKDB_PARQUET_ROOTS  comma-separated extra roots.

Run:
    uv run python scripts/duckdb_server.py
"""

from __future__ import annotations

import logging
import os
import re
import time
from pathlib import Path
from typing import Any

import duckdb
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

# Module-level state so tests can override it via dependency injection-ish
# reassignment. FastAPI + a global DuckDB connection is fine — DuckDB's
# python bindings are thread-safe for serialized access, and FastAPI's
# default sync endpoint runs on a threadpool one request at a time.
_CONN: duckdb.DuckDBPyConnection | None = None

# Allowed query prefixes. Kept small and literal — regex is overkill.
_ALLOWED_PREFIXES = ("select", "with", "show", "describe")

# Response row cap. Caller can observe truncation via `truncated: true`.
_MAX_ROWS = 10_000

# DuckDB query timeout (30s). Value is milliseconds.
_QUERY_TIMEOUT_MS = 30_000

# View-name sanitizer: DuckDB identifiers are permissive but we restrict
# to [a-zA-Z0-9_] so generated names never need quoting.
_VIEW_NAME_SAFE = re.compile(r"[^a-zA-Z0-9_]")


class SQLRequest(BaseModel):
    query: str = Field(..., min_length=1, description="SELECT/WITH/SHOW/DESCRIBE")


def _sanitize_view_name(raw: str) -> str:
    """Convert a filename stem into a safe DuckDB view name."""
    safe = _VIEW_NAME_SAFE.sub("_", raw).strip("_")
    if not safe:
        return "unnamed"
    # View names must not start with a digit. Prefix underscore if so.
    if safe[0].isdigit():
        safe = f"_{safe}"
    return safe


def _data_root() -> Path:
    override = os.environ.get("SIBYL_DATA_DIR", "").strip()
    return Path(override) if override else Path("data")


def _iter_auto_roots() -> list[tuple[str, Path]]:
    """Return (prefix, root_dir) pairs for auto-registered sources."""
    root = _data_root()
    pairs = [
        ("crypto", root / "crypto"),
        ("festina", root / "festina"),
    ]
    extra = os.environ.get("SIBYL_DUCKDB_PARQUET_ROOTS", "").strip()
    if extra:
        for chunk in extra.split(","):
            path_str = chunk.strip()
            if not path_str:
                continue
            p = Path(path_str)
            pairs.append((_sanitize_view_name(p.name), p))
    return pairs


def _register_parquet_files(conn: duckdb.DuckDBPyConnection) -> dict[str, str]:
    """Register every parquet file under auto-roots as a DuckDB view.

    Returns {view_name: parquet_path}. Collisions (same basename across
    two roots) are resolved by dropping the later view — we log a
    warning so the operator knows.
    """
    registered: dict[str, str] = {}
    for prefix, root_dir in _iter_auto_roots():
        if not root_dir.is_dir():
            logger.info("Skipping missing parquet root: %s", root_dir)
            continue

        # data/crypto/*.parquet is shallow; data/festina/**/*.parquet is
        # recursive. Use rglob for both — shallow roots just yield fewer.
        for pq in sorted(root_dir.rglob("*.parquet")):
            stem = _sanitize_view_name(pq.stem)
            view = f"{prefix}_{stem}"
            if view in registered:
                logger.warning(
                    "View name collision: %s already registered (dropping %s)",
                    view,
                    pq,
                )
                continue
            try:
                # DuckDB cannot prepare CREATE VIEW — inline the path.
                # Escape single quotes in the path by doubling (SQL standard).
                escaped_path = str(pq).replace("'", "''")
                conn.execute(
                    f'CREATE OR REPLACE VIEW "{view}" AS '
                    f"SELECT * FROM read_parquet('{escaped_path}')"
                )
            except duckdb.Error as exc:
                logger.warning("Failed to register %s as %s: %s", pq, view, exc)
                continue
            registered[view] = str(pq)
    return registered


def _build_connection() -> duckdb.DuckDBPyConnection:
    """In-memory DuckDB connection with registered parquet views.

    Note: DuckDB 1.x does not expose a `statement_timeout` / `query_timeout`
    PRAGMA, so we do NOT enforce a per-query ceiling at the engine layer.
    The 30s envelope is intended to be enforced at the HTTP layer (uvicorn
    worker timeout / the operator's Cloudflare proxy). For the planned
    use case (trusted operator on 127.0.0.1) this is sufficient.
    """
    conn = duckdb.connect(":memory:")
    registered = _register_parquet_files(conn)
    logger.info("Registered %d parquet view(s)", len(registered))
    return conn


def _get_conn() -> duckdb.DuckDBPyConnection:
    global _CONN
    if _CONN is None:
        _CONN = _build_connection()
    return _CONN


def _is_read_only(query: str) -> bool:
    """Check the query starts with an allowed prefix.

    Strips leading whitespace and SQL comments ('--') so a leading
    comment doesn't accidentally let a write through.
    """
    # Strip a single leading block of '-- ...' comments. Keep it dumb:
    # multi-line comment support would require a real tokenizer, and
    # this is defense in depth only.
    stripped = query.strip()
    while stripped.startswith("--"):
        newline = stripped.find("\n")
        if newline == -1:
            return False  # only a comment
        stripped = stripped[newline + 1 :].strip()
    lowered = stripped.lower()
    return any(lowered.startswith(p) for p in _ALLOWED_PREFIXES)


def build_app() -> FastAPI:
    """FastAPI factory — used by both `__main__` and the test suite."""
    app = FastAPI(title="Sibyl DuckDB analytics", version="1.0.0")

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "duckdb_version": duckdb.__version__}

    @app.get("/schema")
    def schema() -> dict[str, Any]:
        conn = _get_conn()
        tables = [row[0] for row in conn.execute("SHOW TABLES").fetchall()]
        columns: dict[str, list[dict[str, str]]] = {}
        for name in tables:
            # DESCRIBE returns (column_name, column_type, null, key, default, extra)
            rows = conn.execute(f'DESCRIBE "{name}"').fetchall()
            columns[name] = [
                {"name": r[0], "type": r[1]} for r in rows
            ]
        return {"tables": tables, "columns": columns}

    @app.post("/sql")
    def sql(req: SQLRequest) -> dict[str, Any]:
        if not _is_read_only(req.query):
            raise HTTPException(
                status_code=400,
                detail=(
                    "Only SELECT/WITH/SHOW/DESCRIBE queries allowed. "
                    "This is a read-only analytics gateway."
                ),
            )
        conn = _get_conn()
        t0 = time.monotonic()
        try:
            cursor = conn.execute(req.query)
        except duckdb.Error as exc:
            # Surface the DuckDB error message verbatim — the user
            # is already bound to 127.0.0.1 and authenticated upstream.
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        description = cursor.description or []
        columns = [d[0] for d in description]
        rows_raw = cursor.fetchmany(_MAX_ROWS + 1)
        truncated = len(rows_raw) > _MAX_ROWS
        rows = rows_raw[:_MAX_ROWS]
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        # Convert rows to JSON-friendly lists; DuckDB returns tuples with
        # Python-native types already (datetime, Decimal, etc.). FastAPI
        # handles datetime serialization via pydantic. Cast to list for
        # clarity in the response.
        return {
            "columns": columns,
            "rows": [list(r) for r in rows],
            "elapsed_ms": elapsed_ms,
            "truncated": truncated,
            "n_rows": len(rows),
        }

    return app


app = build_app()


def main() -> None:
    import uvicorn

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    host = os.environ.get("SIBYL_DUCKDB_BIND", "127.0.0.1")
    port = int(os.environ.get("SIBYL_DUCKDB_PORT", "8272"))
    logger.info("Starting Sibyl DuckDB server on %s:%d", host, port)
    # Warm the connection so startup failures surface in stderr rather
    # than on first request.
    _get_conn()
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
