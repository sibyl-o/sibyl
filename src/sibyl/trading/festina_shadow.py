"""Festina shadow-portfolio ledger (ADR-002).

Append-only record of what the Festina engine recommended at each run.
Each `record_run(run_id, result)` call inserts one row per scored ticker
with (verdict, composite, acceleration). Later comparison against actual
positions produces execution alpha — "what did we say to do vs what we
actually did" — which is the whole point of the shadow pattern.

This module is intentionally thin: no equity tracking, no PnL reconstruction
yet. Those are separate concerns and land when a point-in-time price feed
is wired through.
"""

from __future__ import annotations

import logging
from typing import Any

from psycopg2.extras import execute_values

from sibyl.db import SibylDatabase, get_db
from sibyl.trading.festina_runner import FestinaRunResult

logger = logging.getLogger(__name__)


class FestinaShadowPortfolio:
    """Read/write access to `festina_shadow_positions` (migration 005)."""

    def __init__(self, db: SibylDatabase | None = None) -> None:
        self._db = db

    @property
    def db(self) -> SibylDatabase:
        if self._db is None:
            self._db = get_db()
        return self._db

    def record_run(self, run_id: int, result: FestinaRunResult) -> int:
        """Insert one position row per scored ticker. Returns attempted row count.

        Truly idempotent per (run_id, ticker): a retry after a partial
        success inserts only the missing rows thanks to
        `ON CONFLICT DO NOTHING`. Without this, executemany's first
        conflicting row aborts the batch and drops everything after it.
        Return value is the number of rows *attempted* (len(result.scores));
        use `get_positions(run_id)` to observe the authoritative count.
        """
        if not result.scores:
            return 0
        rows = [
            (
                run_id,
                ticker,
                result.verdicts[ticker],
                score.composite,
                score.acceleration,
            )
            for ticker, score in result.scores.items()
        ]
        with self.db.transaction() as conn:
            with conn.cursor() as cur:
                # execute_values issues a single INSERT with N row-tuples
                # expanded into the VALUES clause, so 500 rows = 1 round-trip
                # vs executemany's 500. Measured 10-50x faster at S&P 500 scale.
                execute_values(
                    cur,
                    """
                    INSERT INTO festina_shadow_positions
                        (run_id, ticker, verdict, composite, acceleration)
                    VALUES %s
                    ON CONFLICT (run_id, ticker) DO NOTHING
                    """,
                    rows,
                )
        logger.info("Recorded %d shadow positions for run_id=%d", len(rows), run_id)
        return len(rows)

    def get_positions(self, run_id: int) -> list[dict[str, Any]]:
        """Return all ticker rows for `run_id`, sorted by composite desc."""
        with self.db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT ticker, verdict, composite, acceleration, recorded_at
                    FROM festina_shadow_positions
                    WHERE run_id = %s
                    ORDER BY composite DESC
                    """,
                    (run_id,),
                )
                rows = cur.fetchall()
        return [
            {
                "ticker": r[0],
                "verdict": r[1],
                "composite": r[2],
                "acceleration": r[3],
                "recorded_at": r[4],
            }
            for r in rows
        ]

    def get_ticker_history(self, ticker: str, limit: int = 12) -> list[dict[str, Any]]:
        """Return the last `limit` runs for `ticker` (newest first).

        12 matches Festina's implicit quarterly horizon (~3 months of
        weekly runs) — useful for "how has AAPL's verdict drifted?"
        """
        with self.db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT run_id, verdict, composite, acceleration, recorded_at
                    FROM festina_shadow_positions
                    WHERE ticker = %s
                    ORDER BY run_id DESC
                    LIMIT %s
                    """,
                    (ticker, limit),
                )
                rows = cur.fetchall()
        return [
            {
                "run_id": r[0],
                "verdict": r[1],
                "composite": r[2],
                "acceleration": r[3],
                "recorded_at": r[4],
            }
            for r in rows
        ]
