"""
DuckDB-based querying of JSONL trade logs.

Provides structured querying over TradeLogger's JSONL output using DuckDB's
``read_json_auto()`` with predicate pushdown for efficient filtering.

Usage::

    from sibyl.monitoring.log_query import LogQueryEngine

    engine = LogQueryEngine(log_dir="logs/trading")
    df = engine.signals(last_n=20)
    df = engine.trace("abc123def456")
    df = engine.query("SELECT * FROM logs WHERE event = 'fill'")

Requires the ``duckdb`` optional dependency:
    uv pip install 'sibyl[duckdb]'
"""

from __future__ import annotations

import logging
from pathlib import Path

import duckdb
import pandas as pd

logger = logging.getLogger(__name__)


class LogQueryEngine:
    """Query JSONL trade logs via DuckDB.

    All methods return pandas DataFrames for easy display and analysis.
    The JSONL files are read directly — no ETL step needed.
    """

    def __init__(self, log_dir: str = "logs/trading"):
        self._log_dir = Path(log_dir)
        self._conn = duckdb.connect(":memory:")

    @property
    def _jsonl_glob(self) -> str:
        """Glob pattern for all JSONL files in the log directory.

        Matches both active and rotated logs:
        - trades.jsonl (active)
        - trades.jsonl.1, trades.jsonl.2 (RotatingFileHandler rotated)
        """
        return str(self._log_dir / "trades.jsonl*")

    def _base_query(self) -> str:
        """Base FROM clause using read_json_auto."""
        return f"read_json_auto('{self._jsonl_glob}', ignore_errors=true, union_by_name=true)"

    def signals(
        self,
        *,
        last_n: int = 50,
        contract_id: str = "",
    ) -> pd.DataFrame:
        """Query recent trading signals.

        Args:
            last_n: Number of recent signals to return.
            contract_id: Filter by contract ID (substring match).

        Returns:
            DataFrame with signal events.
        """
        where = "WHERE event = 'signal'"
        if contract_id:
            where += (
                f" AND json_extract_string(data, '$.contract_id')"
                f" LIKE '%{_escape_like(contract_id)}%' ESCAPE '\\'"
            )

        sql = f"""
            SELECT
                timestamp,
                json_extract_string(data, '$.contract_id') AS contract_id,
                json_extract_string(data, '$.side') AS side,
                CAST(json_extract(data, '$.price_cents') AS INTEGER) AS price_cents,
                CAST(json_extract(data, '$.edge_cents') AS INTEGER) AS edge_cents,
                CAST(json_extract(data, '$.model_prob') AS DOUBLE) AS model_prob,
                CAST(json_extract(data, '$.risk_approved') AS BOOLEAN) AS approved,
                json_extract_string(data, '$.risk_layer') AS risk_layer,
                json_extract_string(data, '$.trace_id') AS trace_id,
                CAST(json_extract(data, '$.cycle') AS INTEGER) AS cycle
            FROM {self._base_query()}
            {where}
            ORDER BY timestamp DESC
            LIMIT {last_n}
        """
        return self._exec(sql)

    def fills(
        self,
        *,
        since: str = "",
        contract_id: str = "",
    ) -> pd.DataFrame:
        """Query trade fills.

        Args:
            since: Filter fills since date (YYYY-MM-DD).
            contract_id: Filter by contract ID (substring match).

        Returns:
            DataFrame with fill events.
        """
        where = "WHERE event = 'fill'"
        if since:
            where += f" AND timestamp >= '{_escape(since)}'"
        if contract_id:
            where += (
                f" AND json_extract_string(data, '$.contract_id')"
                f" LIKE '%{_escape_like(contract_id)}%' ESCAPE '\\'"
            )

        sql = f"""
            SELECT
                timestamp,
                json_extract_string(data, '$.contract_id') AS contract_id,
                json_extract_string(data, '$.side') AS side,
                CAST(json_extract(data, '$.price_cents') AS INTEGER) AS price_cents,
                CAST(json_extract(data, '$.quantity') AS INTEGER) AS quantity,
                CAST(json_extract(data, '$.pnl_cents') AS INTEGER) AS pnl_cents,
                json_extract_string(data, '$.trace_id') AS trace_id
            FROM {self._base_query()}
            {where}
            ORDER BY timestamp DESC
        """
        return self._exec(sql)

    def trace(self, trace_id: str) -> pd.DataFrame:
        """Get full lifecycle of a traced signal.

        Returns all events (signal, order, fill, settlement) that share
        the given trace_id.

        Args:
            trace_id: The 12-char hex trace identifier. User-supplied via
                the dashboard /api/logs/trace endpoint, so SQL injection
                exposure — parameterized via DuckDB ? placeholders.

        Returns:
            DataFrame ordered by timestamp.
        """
        sql = f"""
            SELECT
                timestamp,
                event,
                json_extract_string(data, '$.contract_id') AS contract_id,
                json_extract_string(data, '$.side') AS side,
                CAST(json_extract(data, '$.price_cents') AS INTEGER) AS price_cents,
                CAST(json_extract(data, '$.quantity') AS INTEGER) AS quantity,
                CAST(json_extract(data, '$.risk_approved') AS BOOLEAN) AS approved,
                json_extract_string(data, '$.risk_layer') AS risk_layer,
                CAST(json_extract(data, '$.pnl_cents') AS INTEGER) AS pnl_cents,
                json_extract_string(data, '$.trace_id') AS trace_id,
                CAST(json_extract(data, '$.cycle') AS INTEGER) AS cycle
            FROM {self._base_query()}
            WHERE json_extract_string(data, '$.trace_id') = ?
               OR json_extract_string(data, '$.metadata.trace_id') = ?
            ORDER BY timestamp ASC
        """
        return self._exec(sql, params=[trace_id, trace_id])

    def latency_stats(self, *, since: str = "") -> pd.DataFrame:
        """Compute signal-to-fill latency statistics.

        Pairs signal and fill events by contract_id to compute timing.

        Args:
            since: Filter since date (YYYY-MM-DD).

        Returns:
            DataFrame with latency percentiles.
        """
        where = ""
        if since:
            where = f"WHERE s.timestamp >= '{_escape(since)}'"

        sql = f"""
            WITH signals AS (
                SELECT
                    timestamp AS signal_time,
                    json_extract_string(data, '$.contract_id') AS contract_id,
                    json_extract_string(data, '$.trace_id') AS trace_id
                FROM {self._base_query()}
                WHERE event = 'signal'
                  AND CAST(json_extract(data, '$.risk_approved') AS BOOLEAN) = true
            ),
            fills AS (
                SELECT
                    timestamp AS fill_time,
                    json_extract_string(data, '$.contract_id') AS contract_id,
                    json_extract_string(data, '$.trace_id') AS trace_id
                FROM {self._base_query()}
                WHERE event = 'fill'
            )
            SELECT
                COUNT(*) AS n_pairs,
                ROUND(AVG(EPOCH_MS(f.fill_time::TIMESTAMP - s.signal_time::TIMESTAMP)), 1)
                    AS avg_latency_ms,
                ROUND(PERCENTILE_CONT(0.50) WITHIN GROUP
                    (ORDER BY EPOCH_MS(f.fill_time::TIMESTAMP - s.signal_time::TIMESTAMP)), 1)
                    AS p50_ms,
                ROUND(PERCENTILE_CONT(0.95) WITHIN GROUP
                    (ORDER BY EPOCH_MS(f.fill_time::TIMESTAMP - s.signal_time::TIMESTAMP)), 1)
                    AS p95_ms,
                ROUND(PERCENTILE_CONT(0.99) WITHIN GROUP
                    (ORDER BY EPOCH_MS(f.fill_time::TIMESTAMP - s.signal_time::TIMESTAMP)), 1)
                    AS p99_ms
            FROM signals s
            JOIN fills f ON s.trace_id = f.trace_id AND s.trace_id IS NOT NULL
            {where}
        """
        return self._exec(sql)

    def query(self, sql: str) -> pd.DataFrame:
        """Run raw SQL over the JSONL log files.

        The table alias ``logs`` is pre-defined as read_json_auto()
        over the trade log directory.

        Args:
            sql: SQL query. Use ``logs`` as the table name.

        Returns:
            DataFrame with query results.
        """
        # Replace the 'logs' table reference with the actual read_json_auto call.
        # Use word-boundary matching to avoid corrupting column names or
        # string literals that contain "logs" as a substring (e.g. "catalogs").
        import re

        resolved = re.sub(r"\blogs\b", self._base_query(), sql, count=1)
        return self._exec(resolved)

    def checkpoint_nonblocking(self) -> None:
        """Run a non-blocking checkpoint (DuckDB 1.2+).

        Checkpoints flush the WAL to disk.  In DuckDB >= 1.2 the default
        ``CHECKPOINT`` is already non-blocking for read queries.  Falls
        back gracefully if the command is unsupported (e.g. in-memory DB
        with no WAL).
        """
        try:
            self._conn.execute("CHECKPOINT")
        except Exception:
            logger.debug("Non-blocking checkpoint not available, skipping")

    # Columns allowed in query_variant() to prevent SQL injection
    ALLOWED_JSON_COLUMNS: frozenset[str] = frozenset({"data", "event", "timestamp"})

    def query_variant(self, json_column: str, json_path: str) -> pd.DataFrame:
        """Extract a JSON field from trade log events.

        Uses DuckDB's ``json_extract`` (compatible with the VARIANT type
        in DuckDB 1.2+) to pull structured sub-fields out of the
        semi-structured JSONL logs.

        Args:
            json_column: Top-level column name containing JSON (e.g. "data").
                Must be one of the allowed columns: data, event, timestamp.
            json_path: JSONPath expression (e.g. "$.strategy" or "$.price_cents").

        Returns:
            DataFrame with ``value`` column for matching rows.

        Raises:
            ValueError: If *json_column* is not in the allowlist.
        """
        if json_column not in self.ALLOWED_JSON_COLUMNS:
            raise ValueError(
                f"Invalid json_column: {json_column!r}. "
                f"Allowed: {sorted(self.ALLOWED_JSON_COLUMNS)}"
            )
        escaped_path = json_path.replace("'", "''")
        sql = f"""
            SELECT json_extract({json_column}, '{escaped_path}') AS value
            FROM {self._base_query()}
            WHERE json_extract({json_column}, '{escaped_path}') IS NOT NULL
        """
        return self._exec(sql)

    def _exec(self, sql: str, params: list | tuple | None = None) -> pd.DataFrame:
        """Execute SQL and return DataFrame.

        Pass `params` for any value that originates from user input — DuckDB
        accepts ``?`` placeholders. Avoid f-string interpolation for those —
        the prior `_escape` helper only handled single quotes, not the full
        DuckDB literal syntax (backslashes, comments, etc.).
        """
        try:
            if params is None:
                return self._conn.execute(sql).fetchdf()
            return self._conn.execute(sql, params).fetchdf()
        except duckdb.IOException:
            # No matching files
            return pd.DataFrame()


def _escape(value: str) -> str:
    """Escape single quotes for SQL injection prevention.

    DEPRECATED — only safe for known-clean inputs (date strings, fixed
    enums). User input must use parameterized ? placeholders via
    `_exec(sql, params=[...])` instead. The single-quote-only escape
    misses backslash/comment evasions on DuckDB.
    """
    return value.replace("'", "''")


def _escape_like(value: str) -> str:
    """Escape special characters for use in SQL LIKE patterns.

    Escapes ``%``, ``_``, and ``'`` so that user-supplied strings are
    matched literally, not interpreted as wildcards.
    """
    return value.replace("'", "''").replace("%", "\\%").replace("_", "\\_")
