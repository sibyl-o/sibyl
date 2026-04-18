"""Persistence for Festina weekly runs (ADR-002 run-stored pattern).

Wraps the `festina_runs` table (migration 004) with insert + read_latest
operations. Follows the existing Sibyl repository pattern used by
PaperTradingStateDB / ModelRegistryDB — lazy SibylDatabase acquisition,
single-transaction writes, cursor-scoped reads.

Schema recap (migration 004):

    festina_runs(
        run_id BIGSERIAL PK,
        run_at TIMESTAMPTZ DEFAULT now(),
        config_hash TEXT,
        n_tickers INT, n_sources INT,
        scores JSONB, briefing_md TEXT,
        operator_override JSONB DEFAULT '{}', notes TEXT
    )
"""

from __future__ import annotations

import json
import logging
from typing import Any

from sibyl.db import SibylDatabase, get_db
from sibyl.trading.festina_runner import FestinaRunResult

logger = logging.getLogger(__name__)


class FestinaRunRepository:
    """Read/write access to `festina_runs`."""

    def __init__(self, db: SibylDatabase | None = None) -> None:
        self._db = db

    @property
    def db(self) -> SibylDatabase:
        if self._db is None:
            self._db = get_db()
        return self._db

    def insert_run(self, result: FestinaRunResult, notes: str = "") -> int:
        """Persist a run and return its run_id.

        Scores are stored as a single JSONB blob keyed by ticker;
        operator_override starts empty and is populated later by the
        decision-gate CLI.
        """
        payload = result.to_dict()
        scores_json = json.dumps(payload["scores"])
        with self.db.transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO festina_runs
                        (run_at, config_hash, n_tickers, n_sources,
                         scores, briefing_md, operator_override, notes)
                    VALUES (%s, %s, %s, %s, %s::jsonb, %s, '{}'::jsonb, %s)
                    RETURNING run_id
                    """,
                    (
                        result.as_of,
                        result.config_hash,
                        result.n_tickers_scored,
                        len(result.sources_fired),
                        scores_json,
                        result.briefing_md,
                        notes,
                    ),
                )
                run_id = cur.fetchone()[0]
        logger.info("Persisted Festina run %d (%d tickers)", run_id, result.n_tickers_scored)
        return run_id

    def get_latest(self) -> dict[str, Any] | None:
        """Return the most recent row as a dict, or None if empty."""
        with self.db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT run_id, run_at, config_hash, n_tickers, n_sources,
                           scores, briefing_md, operator_override, notes
                    FROM festina_runs
                    ORDER BY run_at DESC
                    LIMIT 1
                    """
                )
                row = cur.fetchone()
        if row is None:
            return None
        return {
            "run_id": row[0],
            "run_at": row[1],
            "config_hash": row[2],
            "n_tickers": row[3],
            "n_sources": row[4],
            "scores": row[5],
            "briefing_md": row[6],
            "operator_override": row[7],
            "notes": row[8],
        }

    def set_operator_override(self, run_id: int, overrides: dict[str, str]) -> None:
        """Attach operator HOLD/WATCH/TRIM/EXIT overrides to a run.

        `overrides` maps ticker -> operator-chosen verdict. Stored as
        JSONB, fully replacing any prior override on the row. The
        decision-gate CLI is the expected caller.

        Uses RETURNING + fetchone to detect a missing run_id reliably —
        psycopg2's `rowcount` is -1 under some cursor configurations, so
        a `rowcount != 1` check can spuriously raise.
        """
        with self.db.transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE festina_runs
                       SET operator_override = %s::jsonb
                     WHERE run_id = %s
                    RETURNING run_id
                    """,
                    (json.dumps(overrides), run_id),
                )
                if cur.fetchone() is None:
                    raise LookupError(f"festina_runs row {run_id} not found")
