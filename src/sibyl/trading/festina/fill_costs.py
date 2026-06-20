"""Festina realized fill-cost (TCA) persistence — Lever 1, piece (a).

The Festina execute loop places limit orders against a real broker
(Alpaca paper / Public.com). ``intent.limit_price_cents`` is the honest
decision price (= quote last_price at plan time, no slippage buffer
added). After placement, the loop queries ``get_fills(order_id)`` and
hands the realized fill (or ``None`` if the async limit hasn't filled
yet) to this repository, one row per placed order.

This is the *realized* counterpart to the *modeled* haircut applied on
the hypothetical ``festina_shadow_pnl`` cohorts (see ``shadow_pnl.py``).
Those cohorts are seeded from close prices at composite-run time and are
NOT 1:1 with broker fills, so real slippage cannot be joined there —
hence the split.

Follows the existing Sibyl repository pattern (``FestinaRunRepository``):
lazy ``SibylDatabase`` acquisition via the ``db`` property, single
``with self.db.transaction()`` writes, ``execute_values`` + ON CONFLICT
upsert. All money in cents (CLAUDE.md). Schema lives in migration 038.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from psycopg2.extras import execute_values

from sibyl.db import SibylDatabase, get_db

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FillCost:
    """One realized fill-cost record (mirrors a festina_fill_costs row).

    ``fill_price_cents`` / ``slippage_cents`` are ``None`` when the async
    limit order had not filled by the time ``get_fills`` was queried —
    ``decision_price_cents`` and ``est_cost_cents`` are always known at
    placement time.
    """

    run_id: int
    ticker: str
    side: str
    quantity: int
    decision_price_cents: int
    fill_price_cents: int | None
    slippage_cents: int | None
    est_cost_cents: int
    paper: bool
    broker_label: str | None = None
    order_id: str | None = None


class FestinaFillCostRepository:
    """Read/write access to ``festina_fill_costs``."""

    def __init__(self, db: SibylDatabase | None = None) -> None:
        self._db = db

    @property
    def db(self) -> SibylDatabase:
        if self._db is None:
            self._db = get_db()
        return self._db

    def record_fill_costs(self, rows: list[dict]) -> int:
        """Upsert realized fill-cost rows for one execute run.

        Each dict carries: run_id, ticker, side, quantity,
        decision_price_cents, fill_price_cents (or None),
        slippage_cents (or None), est_cost_cents, paper, broker_label
        (or None), order_id (or None).

        Idempotent on UNIQUE(run_id, ticker, side, order_id) via ON
        CONFLICT DO UPDATE so a retry after a partial execute refreshes
        the row (e.g. a previously-pending fill that has since filled)
        instead of failing. Returns the number of rows persisted.
        """
        if not rows:
            return 0
        bound = [
            (
                r["run_id"],
                r["ticker"],
                r["side"],
                r["quantity"],
                r["decision_price_cents"],
                r.get("fill_price_cents"),
                r.get("slippage_cents"),
                r["est_cost_cents"],
                r["paper"],
                r.get("broker_label"),
                r.get("order_id"),
            )
            for r in rows
        ]
        with self.db.transaction() as conn:
            with conn.cursor() as cur:
                execute_values(
                    cur,
                    """
                    INSERT INTO festina_fill_costs
                        (run_id, ticker, side, quantity, decision_price_cents,
                         fill_price_cents, slippage_cents, est_cost_cents,
                         paper, broker_label, order_id)
                    VALUES %s
                    ON CONFLICT (run_id, ticker, side, order_id) DO UPDATE SET
                        quantity             = EXCLUDED.quantity,
                        decision_price_cents = EXCLUDED.decision_price_cents,
                        fill_price_cents     = EXCLUDED.fill_price_cents,
                        slippage_cents       = EXCLUDED.slippage_cents,
                        est_cost_cents       = EXCLUDED.est_cost_cents,
                        paper                = EXCLUDED.paper,
                        broker_label         = EXCLUDED.broker_label,
                        placed_at            = now()
                    """,
                    bound,
                )
        logger.info("Persisted %d festina_fill_costs rows", len(bound))
        return len(bound)

    def sum_turnover(self, run_id: int) -> int:
        """Return total estimated transaction cost (cents) for a run.

        Sums ``est_cost_cents`` across every recorded fill for ``run_id``.
        Returns 0 when the run has no rows.
        """
        with self.db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT COALESCE(SUM(est_cost_cents), 0)
                    FROM festina_fill_costs
                    WHERE run_id = %s
                    """,
                    (run_id,),
                )
                row = cur.fetchone()
        return int(row[0]) if row and row[0] is not None else 0

    def recent_summary(self, limit: int = 10) -> list[dict]:
        """Per-run TCA rollup over the most recent runs with fill-cost rows.

        Returns one dict per run (newest first), each with:

        - ``run_id``                  — festina_runs.run_id
        - ``placed_at``               — earliest placement time for the run
        - ``n_fills``                 — total rows recorded
        - ``n_unfilled``              — rows whose async limit hadn't filled
                                        (``fill_price_cents IS NULL``)
        - ``turnover_cents``          — Σ quantity × COALESCE(fill, decision)
                                        price (notional traded, in cents)
        - ``total_est_cost_cents``    — Σ est_cost_cents (modeled cost)
        - ``total_abs_slippage_cents``— Σ |slippage_cents| over filled rows
        - ``avg_slippage_cents``      — AVG slippage_cents over filled rows,
                                        or ``None`` when nothing has filled

        Fail-open: returns ``[]`` on any DB/parse error — a read-only
        operator readout must never crash the CLI.
        """
        try:
            with self.db.get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT
                            run_id,
                            MIN(placed_at)                          AS placed_at,
                            COUNT(*)                                AS n_fills,
                            COUNT(*) FILTER (
                                WHERE fill_price_cents IS NULL
                            )                                       AS n_unfilled,
                            COALESCE(SUM(
                                quantity * COALESCE(
                                    fill_price_cents, decision_price_cents
                                )
                            ), 0)                                   AS turnover_cents,
                            COALESCE(SUM(est_cost_cents), 0)        AS total_est_cost_cents,
                            COALESCE(SUM(
                                ABS(slippage_cents)
                            ) FILTER (WHERE slippage_cents IS NOT NULL), 0)
                                                                    AS total_abs_slippage_cents,
                            AVG(slippage_cents) FILTER (
                                WHERE slippage_cents IS NOT NULL
                            )                                       AS avg_slippage_cents
                        FROM festina_fill_costs
                        GROUP BY run_id
                        ORDER BY run_id DESC
                        LIMIT %s
                        """,
                        (limit,),
                    )
                    rows = cur.fetchall()
        except Exception as exc:  # noqa: BLE001 — fail-open read for the operator readout
            logger.warning("recent_summary read failed: %s", exc)
            return []

        out: list[dict] = []
        for r in rows or []:
            avg_slip = r[7]
            out.append(
                {
                    "run_id": int(r[0]),
                    "placed_at": r[1],
                    "n_fills": int(r[2]),
                    "n_unfilled": int(r[3]),
                    "turnover_cents": int(r[4]),
                    "total_est_cost_cents": int(r[5]),
                    "total_abs_slippage_cents": int(r[6]),
                    "avg_slippage_cents": (float(avg_slip) if avg_slip is not None else None),
                }
            )
        return out
