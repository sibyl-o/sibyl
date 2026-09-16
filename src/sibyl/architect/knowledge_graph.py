"""DuckDB-backed knowledge graph for the Architect daemon.

Six tables tracking domain health, model events, cross-domain correlations,
interventions, decision audit trail, and research-performance gaps.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

try:
    import duckdb

    _HAS_DUCKDB = True
except ImportError:
    duckdb = None  # type: ignore[assignment]
    _HAS_DUCKDB = False

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS domain_snapshots (
    ts           TIMESTAMP NOT NULL,
    domain       VARCHAR NOT NULL,
    equity_cents BIGINT,
    drawdown_pct DOUBLE,
    trade_count  INTEGER,
    win_rate     DOUBLE,
    n_positions  INTEGER,
    kill_switch  BOOLEAN,
    regime_state VARCHAR,          -- JSON string
    data_freshness_hours DOUBLE
);

CREATE TABLE IF NOT EXISTS model_events (
    ts          TIMESTAMP NOT NULL,
    model_id    VARCHAR,
    domain      VARCHAR NOT NULL,
    event_type  VARCHAR NOT NULL,  -- 'registered','promoted','deprecated','retrained'
    metrics     VARCHAR,           -- JSON
    psi_summary VARCHAR,           -- JSON
    details     VARCHAR            -- JSON
);

CREATE TABLE IF NOT EXISTS cross_domain_nav_return_corr (
    ts                TIMESTAMP NOT NULL,
    domain_a          VARCHAR NOT NULL,
    domain_b          VARCHAR NOT NULL,
    pnl_correlation   DOUBLE,
    signal_correlation DOUBLE,
    regime_alignment  DOUBLE
);

CREATE TABLE IF NOT EXISTS interventions (
    ts                TIMESTAMP NOT NULL,
    intervention_id   VARCHAR PRIMARY KEY,
    domain            VARCHAR NOT NULL,
    trigger           VARCHAR NOT NULL,
    action            VARCHAR NOT NULL,
    details           VARCHAR,      -- JSON
    pre_metrics       VARCHAR,      -- JSON
    post_metrics      VARCHAR,      -- JSON
    confounders       VARCHAR,      -- JSON
    outcome           VARCHAR DEFAULT 'pending',
    causal_confidence DOUBLE,
    llm_analysis      VARCHAR
);

CREATE TABLE IF NOT EXISTS decisions (
    ts               TIMESTAMP NOT NULL,
    decision_id      VARCHAR PRIMARY KEY,
    category         VARCHAR NOT NULL,
    domain           VARCHAR,
    reasoning        VARCHAR,
    llm_used         BOOLEAN DEFAULT FALSE,
    llm_model        VARCHAR,
    llm_cost_usd     DOUBLE DEFAULT 0.0,
    action_taken     VARCHAR,
    confidence       DOUBLE,
    context_snapshot  VARCHAR   -- JSON
);

CREATE TABLE IF NOT EXISTS research_performance (
    ts                TIMESTAMP NOT NULL,
    research_item_id  VARCHAR NOT NULL,
    domain            VARCHAR,
    metric_before     VARCHAR,   -- JSON
    metric_after      VARCHAR,   -- JSON
    expected_impact   VARCHAR,
    actual_impact     VARCHAR
);
"""


class KnowledgeGraph:
    """DuckDB-backed analytical store for Architect decisions and state.

    Falls back to in-memory-only mode if db_path is ``":memory:"`` or
    DuckDB is not installed (all queries return empty results).
    """

    def __init__(self, db_path: str = "data/architect.duckdb") -> None:
        self._db_path = db_path
        self._conn: Any = None
        if _HAS_DUCKDB:
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
            self._conn = duckdb.connect(db_path)
            self._conn.execute("PRAGMA enable_progress_bar=false")
            self._init_schema()
        else:
            logger.warning("DuckDB not installed — knowledge graph disabled")

    def _init_schema(self) -> None:
        """Create tables if they don't exist."""
        if self._conn is None:
            return
        for stmt in _SCHEMA_SQL.strip().split(";"):
            stmt = stmt.strip()
            if stmt:
                self._conn.execute(stmt)

    def close(self) -> None:
        """Close the DuckDB connection."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    # -- Ingest --------------------------------------------------------------

    def ingest_snapshot(self, snapshot: Any) -> int:
        """Ingest a SystemSnapshot into domain_snapshots table.

        Returns number of rows inserted.
        """
        if self._conn is None:
            return 0
        ts = snapshot.timestamp or datetime.now(UTC).isoformat()
        rows = 0
        for domain, ds in snapshot.domains.items():
            self._conn.execute(
                "INSERT INTO domain_snapshots VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    ts,
                    domain,
                    ds.equity_cents,
                    ds.drawdown_pct,
                    ds.trade_count,
                    ds.win_rate,
                    ds.n_positions,
                    ds.kill_switch,
                    None,  # regime_state — populated by cross-domain module
                    None,  # data_freshness_hours — future extension
                ],
            )
            rows += 1
        return rows

    def log_decision(
        self,
        *,
        category: str,
        domain: str | None = None,
        reasoning: str = "",
        llm_used: bool = False,
        llm_model: str = "",
        llm_cost_usd: float = 0.0,
        action_taken: str = "",
        confidence: float = 0.0,
        context: dict[str, Any] | None = None,
    ) -> str:
        """Record a decision in the audit trail. Returns decision_id."""
        decision_id = uuid.uuid4().hex[:12]
        if self._conn is None:
            return decision_id
        self._conn.execute(
            "INSERT INTO decisions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                datetime.now(UTC).isoformat(),
                decision_id,
                category,
                domain,
                reasoning,
                llm_used,
                llm_model,
                llm_cost_usd,
                action_taken,
                confidence,
                json.dumps(context) if context else None,
            ],
        )
        return decision_id

    def log_intervention(
        self,
        *,
        domain: str,
        trigger: str,
        action: str,
        details: dict[str, Any] | None = None,
        pre_metrics: dict[str, Any] | None = None,
        confounders: dict[str, Any] | None = None,
    ) -> str:
        """Record an intervention. Returns intervention_id."""
        iid = uuid.uuid4().hex[:12]
        if self._conn is None:
            return iid
        self._conn.execute(
            "INSERT INTO interventions "
            "(ts, intervention_id, domain, trigger, action, details, "
            "pre_metrics, confounders, outcome) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
            [
                datetime.now(UTC).isoformat(),
                iid,
                domain,
                trigger,
                action,
                json.dumps(details) if details else None,
                json.dumps(pre_metrics) if pre_metrics else None,
                json.dumps(confounders) if confounders else None,
            ],
        )
        return iid

    def log_cross_domain_corr(
        self,
        domain_a: str,
        domain_b: str,
        pnl_corr: float,
        signal_corr: float | None = None,
        regime_alignment: float | None = None,
    ) -> None:
        """Record matched-interval NAV-return correlation, separate from legacy levels."""
        if self._conn is None:
            return
        self._conn.execute(
            "INSERT INTO cross_domain_nav_return_corr VALUES (?, ?, ?, ?, ?, ?)",
            [
                datetime.now(UTC).isoformat(),
                domain_a,
                domain_b,
                pnl_corr,
                signal_corr,
                regime_alignment,
            ],
        )

    # -- Queries -------------------------------------------------------------

    def domain_trend(
        self,
        domain: str,
        days: int = 7,
    ) -> list[dict[str, Any]]:
        """Get recent domain snapshots for trend analysis."""
        if self._conn is None:
            return []
        try:
            result = self._conn.execute(
                "SELECT ts, equity_cents, drawdown_pct, trade_count, win_rate "
                "FROM domain_snapshots "
                f"WHERE domain = $1 AND ts >= NOW() - INTERVAL '{int(days)} days' "
                "ORDER BY ts",
                [domain],
            ).fetchall()
            return [
                {
                    "ts": str(r[0]),
                    "equity_cents": r[1],
                    "drawdown_pct": r[2],
                    "trade_count": r[3],
                    "win_rate": r[4],
                }
                for r in result
            ]
        except Exception:
            logger.warning("domain_trend query failed", exc_info=True)
            return []

    def recent_decisions(self, limit: int = 20) -> list[dict[str, Any]]:
        """Get recent decisions for display."""
        if self._conn is None:
            return []
        try:
            result = self._conn.execute(
                "SELECT ts, decision_id, category, domain, reasoning, "
                "llm_used, action_taken, confidence "
                "FROM decisions ORDER BY ts DESC LIMIT ?",
                [limit],
            ).fetchall()
            return [
                {
                    "ts": str(r[0]),
                    "decision_id": r[1],
                    "category": r[2],
                    "domain": r[3],
                    "reasoning": r[4],
                    "llm_used": r[5],
                    "action_taken": r[6],
                    "confidence": r[7],
                }
                for r in result
            ]
        except Exception:
            logger.warning("recent_decisions query failed", exc_info=True)
            return []

    def intervention_track_record(self) -> dict[str, dict[str, int]]:
        """Aggregate intervention outcomes by trigger type."""
        if self._conn is None:
            return {}
        try:
            result = self._conn.execute(
                "SELECT trigger, outcome, COUNT(*) FROM interventions GROUP BY trigger, outcome",
            ).fetchall()
            record: dict[str, dict[str, int]] = {}
            for trigger, outcome, count in result:
                if trigger not in record:
                    record[trigger] = {
                        "improved": 0,
                        "worsened": 0,
                        "neutral": 0,
                        "pending": 0,
                        "confounded": 0,
                    }
                record[trigger][outcome] = int(count)
            return record
        except Exception:
            logger.warning("intervention_track_record query failed", exc_info=True)
            return {}

    def cross_correlations(self, days: int = 14) -> list[dict[str, Any]]:
        """Get recent cross-domain correlations."""
        if self._conn is None:
            return []
        try:
            result = self._conn.execute(
                "SELECT domain_a, domain_b, "
                "AVG(pnl_correlation) as avg_pnl_corr, "
                "AVG(regime_alignment) as avg_regime "
                "FROM cross_domain_nav_return_corr "
                f"WHERE ts >= NOW() - INTERVAL '{int(days)} days' "
                "GROUP BY domain_a, domain_b",
                [],
            ).fetchall()
            return [
                {
                    "domain_a": r[0],
                    "domain_b": r[1],
                    "pnl_correlation": r[2],
                    "regime_alignment": r[3],
                    "basis": "matched_interval_nav_returns_v1",
                }
                for r in result
            ]
        except Exception:
            logger.warning("cross_correlations query failed", exc_info=True)
            return []

    def snapshot_count(self) -> int:
        """Total number of domain snapshots stored."""
        if self._conn is None:
            return 0
        try:
            result = self._conn.execute("SELECT COUNT(*) FROM domain_snapshots").fetchone()
            return int(result[0]) if result else 0
        except Exception:
            return 0

    def decision_count(self) -> int:
        """Total number of decisions stored."""
        if self._conn is None:
            return 0
        try:
            result = self._conn.execute("SELECT COUNT(*) FROM decisions").fetchone()
            return int(result[0]) if result else 0
        except Exception:
            return 0
