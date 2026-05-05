"""Attribution query helpers — what does the trades table tell us?

Wraps the ``trades`` table (migration 015) with grouped-aggregate
queries the dashboard + flywheel use to answer "is this lesson / regime
/ strategy actually doing anything?"

All methods filter on ``settled_at IS NOT NULL`` — open trades have no
PnL yet, and including them would dilute the averages. ``feature_*``
queries additionally filter on ``feature_snapshot IS NOT NULL`` since
unattributed legacy fills won't have one.

Public surface:

    pnl_by_lesson(domain=None, since=None)        — Phase 3.4 conditioning eval
    pnl_by_regime(domain=None, since=None)        — regime PnL rollup
    pnl_by_strategy(domain=None, since=None)      — per-strategy attribution
    pnl_by_decision_path(domain=None, since=None) — gate-by-gate breakdown
    feature_quintile_pnl(feature, ...)            — feature → outcome relationship

Each returns ``list[dict[str, Any]]`` so the dashboard JSON-serializes
without translation.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sibyl.db import get_db

logger = logging.getLogger(__name__)


def _domain_clause(domain: str | None, params: list[Any]) -> str:
    if domain is None:
        return ""
    params.append(domain)
    return " AND domain = %s"


def _since_clause(since: datetime | None, params: list[Any]) -> str:
    if since is None:
        return ""
    params.append(since)
    return " AND ts >= %s"


class TradesAttribution:
    """Read-only aggregator over the ``trades`` table."""

    def __init__(self) -> None:
        self._db = get_db()

    # ── grouped PnL rollups ────────────────────────────────────────────

    def pnl_by_lesson(
        self,
        *,
        domain: str | None = None,
        since: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """For each lesson_id active when a settled trade fired, return
        ``(lesson_id, n_trades, sum_pnl_cents, win_rate)``.

        UNNESTs ``active_lesson_ids[]`` so a trade tagged with N lessons
        contributes to N rows — operators read this as "what's the PnL
        of the cohort of trades where lesson X was active". A trade with
        no lessons doesn't appear (NULL lesson_id is filtered).
        """
        params: list[Any] = []
        sql = f"""
            SELECT
                lesson_id::int,
                COUNT(*)::int AS n_trades,
                COALESCE(SUM(pnl_cents), 0)::bigint AS sum_pnl_cents,
                AVG(CASE WHEN win THEN 1.0 ELSE 0.0 END)::float AS win_rate
            FROM trades, UNNEST(active_lesson_ids) AS lesson_id
            WHERE settled_at IS NOT NULL
              AND active_lesson_ids IS NOT NULL
              {_domain_clause(domain, params)}
              {_since_clause(since, params)}
            GROUP BY lesson_id
            ORDER BY sum_pnl_cents DESC
        """
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(sql, params)
            return [
                {
                    "lesson_id": r[0],
                    "n_trades": r[1],
                    "sum_pnl_cents": r[2],
                    "win_rate": r[3],
                }
                for r in cur.fetchall()
            ]

    def pnl_by_regime(
        self,
        *,
        domain: str | None = None,
        since: datetime | None = None,
    ) -> list[dict[str, Any]]:
        params: list[Any] = []
        sql = f"""
            SELECT
                regime_tag,
                COUNT(*)::int AS n_trades,
                COALESCE(SUM(pnl_cents), 0)::bigint AS sum_pnl_cents,
                AVG(CASE WHEN win THEN 1.0 ELSE 0.0 END)::float AS win_rate
            FROM trades
            WHERE settled_at IS NOT NULL
              AND regime_tag IS NOT NULL
              {_domain_clause(domain, params)}
              {_since_clause(since, params)}
            GROUP BY regime_tag
            ORDER BY sum_pnl_cents DESC
        """
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(sql, params)
            return [
                {
                    "regime_tag": r[0],
                    "n_trades": r[1],
                    "sum_pnl_cents": r[2],
                    "win_rate": r[3],
                }
                for r in cur.fetchall()
            ]

    def pnl_by_strategy(
        self,
        *,
        domain: str | None = None,
        since: datetime | None = None,
    ) -> list[dict[str, Any]]:
        params: list[Any] = []
        sql = f"""
            SELECT
                strategy,
                COUNT(*)::int AS n_trades,
                COALESCE(SUM(pnl_cents), 0)::bigint AS sum_pnl_cents,
                AVG(CASE WHEN win THEN 1.0 ELSE 0.0 END)::float AS win_rate
            FROM trades
            WHERE settled_at IS NOT NULL
              AND strategy IS NOT NULL
              {_domain_clause(domain, params)}
              {_since_clause(since, params)}
            GROUP BY strategy
            ORDER BY sum_pnl_cents DESC
        """
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(sql, params)
            return [
                {
                    "strategy": r[0],
                    "n_trades": r[1],
                    "sum_pnl_cents": r[2],
                    "win_rate": r[3],
                }
                for r in cur.fetchall()
            ]

    def pnl_by_decision_path(
        self,
        *,
        domain: str | None = None,
        since: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """How does PnL break down across the gate path that let each trade through?

        Useful when shipping a new gate (Phase 1.5 drift, future
        zero-edge gate) — the operator can immediately see whether
        trades that took the new path outperform trades that didn't.
        """
        params: list[Any] = []
        sql = f"""
            SELECT
                decision_path,
                COUNT(*)::int AS n_trades,
                COALESCE(SUM(pnl_cents), 0)::bigint AS sum_pnl_cents,
                AVG(CASE WHEN win THEN 1.0 ELSE 0.0 END)::float AS win_rate
            FROM trades
            WHERE settled_at IS NOT NULL
              AND decision_path IS NOT NULL
              {_domain_clause(domain, params)}
              {_since_clause(since, params)}
            GROUP BY decision_path
            ORDER BY sum_pnl_cents DESC
        """
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(sql, params)
            return [
                {
                    "decision_path": r[0],
                    "n_trades": r[1],
                    "sum_pnl_cents": r[2],
                    "win_rate": r[3],
                }
                for r in cur.fetchall()
            ]

    # ── feature → outcome ──────────────────────────────────────────────

    def feature_quintile_pnl(
        self,
        feature_name: str,
        *,
        domain: str | None = None,
        since: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Bucket ``feature_snapshot[feature_name]`` into 5 quintiles, return mean PnL per bucket.

        The "is this feature signal?" check at decision time. If the
        feature has predictive power, mean PnL should rise (or fall)
        monotonically across the quintiles.

        Filters trades where the requested feature key is missing from
        ``feature_snapshot``.
        """
        params: list[Any] = [feature_name, feature_name]
        # ntile(5) buckets values across the filtered trade cohort.
        sql = f"""
            WITH feature_pnl AS (
                SELECT
                    (feature_snapshot ->> %s)::float AS feature_value,
                    pnl_cents,
                    win
                FROM trades
                WHERE settled_at IS NOT NULL
                  AND feature_snapshot IS NOT NULL
                  AND feature_snapshot ? %s
                  {_domain_clause(domain, params)}
                  {_since_clause(since, params)}
            ),
            bucketed AS (
                SELECT
                    NTILE(5) OVER (ORDER BY feature_value) AS quintile,
                    feature_value,
                    pnl_cents,
                    win
                FROM feature_pnl
            )
            SELECT
                quintile::int,
                COUNT(*)::int AS n_trades,
                AVG(feature_value)::float AS mean_value,
                AVG(pnl_cents)::float AS mean_pnl_cents,
                AVG(CASE WHEN win THEN 1.0 ELSE 0.0 END)::float AS win_rate
            FROM bucketed
            GROUP BY quintile
            ORDER BY quintile
        """
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(sql, params)
            return [
                {
                    "quintile": r[0],
                    "n_trades": r[1],
                    "mean_value": r[2],
                    "mean_pnl_cents": r[3],
                    "win_rate": r[4],
                }
                for r in cur.fetchall()
            ]
