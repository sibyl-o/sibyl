"""Persistence for model revalidation verdicts (Stream 7b).

Wraps the ``model_revalidations`` table (migration 018) with an insert
+ latest-row read. Follows the same lazy-SibylDatabase / single-cursor
pattern used by ``FestinaRunRepository.upsert_source_stats``.

Schema recap (migration 018):

    model_revalidations(
        revalidation_id BIGSERIAL PK,
        model_id        TEXT NOT NULL,
        verdict         TEXT NOT NULL CHECK ∈ {'PASS','WARN','HALT'},
        new_ic          DOUBLE PRECISION,
        new_ic_ir       DOUBLE PRECISION,
        new_hit_rate    DOUBLE PRECISION,
        config_hash     TEXT,
        notes           TEXT,
        ran_at          TIMESTAMPTZ DEFAULT now()
    )

Why a separate table (and not extend ``model_registry``):
    Verdicts are time-series — one model can revalidate every quarter
    and we want the trail. The registry stores the *current* state of
    each model; this table stores the *audit trail* of revalidation
    runs against that state.

Why a separate module (and not slot into ``registry.py``):
    The registry is JSON-or-PG (selected via ``SIBYL_REGISTRY_BACKEND``).
    Revalidations are PG-only — the verdict gate is a production-tier
    concern that does not need an offline/test-tier path. Keeping it
    separate avoids dragging the JSON branch through revalidation
    logic that has nowhere to write to in JSON mode.
"""

from __future__ import annotations

import logging
from typing import Any

from sibyl.db import SibylDatabase, get_db

logger = logging.getLogger(__name__)


class ModelRevalidationsRepository:
    """Read/write access to ``model_revalidations``."""

    def __init__(self, db: SibylDatabase | None = None) -> None:
        self._db = db

    @property
    def db(self) -> SibylDatabase:
        if self._db is None:
            self._db = get_db()
        return self._db

    def insert_verdict(
        self,
        model_id: str,
        verdict: str,
        *,
        new_ic: float | None,
        new_ic_ir: float | None,
        new_hit_rate: float | None,
        config_hash: str | None = None,
        notes: str | None = None,
    ) -> int:
        """Persist a single revalidation verdict and return its row id.

        Verdict must be one of PASS / WARN / HALT — the table CHECK
        constraint enforces this server-side, but we validate client-side
        too so a typo surfaces as a ``ValueError`` instead of a
        ``psycopg2.errors.CheckViolation`` deep in the call stack.
        """
        if verdict not in ("PASS", "WARN", "HALT"):
            raise ValueError(
                f"verdict must be one of PASS/WARN/HALT (got {verdict!r})"
            )
        with self.db.transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO model_revalidations
                        (model_id, verdict, new_ic, new_ic_ir, new_hit_rate,
                         config_hash, notes)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    RETURNING revalidation_id
                    """,
                    (
                        model_id,
                        verdict,
                        new_ic,
                        new_ic_ir,
                        new_hit_rate,
                        config_hash,
                        notes,
                    ),
                )
                row = cur.fetchone()
                rid = int(row[0]) if row else 0
        logger.info(
            "Persisted revalidation verdict id=%d model=%s verdict=%s ic=%s",
            rid,
            model_id,
            verdict,
            new_ic,
        )
        return rid

    def latest(self, model_id: str) -> dict[str, Any] | None:
        """Return the most-recent revalidation row for ``model_id``.

        Returns ``None`` if no row exists for the model.
        """
        with self.db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT revalidation_id, model_id, verdict, new_ic,
                           new_ic_ir, new_hit_rate, config_hash, notes,
                           ran_at
                    FROM model_revalidations
                    WHERE model_id = %s
                    ORDER BY ran_at DESC
                    LIMIT 1
                    """,
                    (model_id,),
                )
                row = cur.fetchone()
        if row is None:
            return None
        return _row_to_dict(row)

    def latest_n(self, n: int = 10) -> list[dict[str, Any]]:
        """Return the ``n`` most-recent verdicts across all models.

        Used by the dashboard's ``/api/festina/revalidations`` route.
        Bounded to keep the JSON payload small even after years of
        quarterly runs.
        """
        if n <= 0:
            return []
        with self.db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT revalidation_id, model_id, verdict, new_ic,
                           new_ic_ir, new_hit_rate, config_hash, notes,
                           ran_at
                    FROM model_revalidations
                    ORDER BY ran_at DESC
                    LIMIT %s
                    """,
                    (n,),
                )
                rows = cur.fetchall()
        return [_row_to_dict(r) for r in rows]


def _row_to_dict(row: tuple) -> dict[str, Any]:
    """Convert a SELECT row (9 cols) to the dict shape both
    ``latest()`` and ``latest_n()`` return. Factored to avoid drift
    between the two paths (mirrors ``festina/repo.py:_row_to_dict``)."""
    return {
        "revalidation_id": row[0],
        "model_id": row[1],
        "verdict": row[2],
        "new_ic": float(row[3]) if row[3] is not None else None,
        "new_ic_ir": float(row[4]) if row[4] is not None else None,
        "new_hit_rate": float(row[5]) if row[5] is not None else None,
        "config_hash": row[6],
        "notes": row[7],
        "ran_at": row[8].isoformat() if row[8] else None,
    }
