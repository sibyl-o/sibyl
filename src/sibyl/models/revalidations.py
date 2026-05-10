"""Model re-validation history persistence.

Owns reads/writes against the `model_revalidations` PG table
(migration 017). A revalidation row captures the verdict of a single
post-bugfix retrain pass for a production model, with enough
reproducibility metadata (config_hash) that re-running the same
config produces the same row instead of duplicating.

The table is the durable answer to "is the IC=0.139 number we built
the strategic pivot on still real after every fix wave?" — see
docs/audits/2026-05-10-v7-validation-status.md for the full thesis.

Verdict semantics (codified in `apply_gate`):

    new_ic >= 0.111 AND ir >= 0.84 AND hit >= 0.85  → PASS
    0.08 <= new_ic < 0.111                          → WARN
    new_ic < 0.08                                   → HALT  (writes
                                                       halt.json)

Thresholds are module constants so they're greppable; tests
parametrize over the boundary cases.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sibyl.db import SibylDatabase

logger = logging.getLogger(__name__)


# §5.1 acceptance thresholds from
# docs/audits/2026-05-10-v7-validation-status.md
PASS_IC_THRESHOLD: float = 0.111
PASS_IR_THRESHOLD: float = 0.84
PASS_HIT_THRESHOLD: float = 0.85
HALT_IC_THRESHOLD: float = 0.08

VERDICTS = ("PASS", "WARN", "HALT")


@dataclass(frozen=True)
class RevalidationVerdict:
    """Outcome of applying the §5.1 3-tier gate to a fresh retrain."""

    verdict: str  # "PASS" | "WARN" | "HALT"
    new_ic: float
    new_ic_ir: float
    new_hit_rate: float
    threshold_pass: dict[str, float]


def apply_gate(*, new_ic: float, new_ic_ir: float, new_hit_rate: float) -> RevalidationVerdict:
    """Apply the §5.1 3-tier verdict gate.

    PASS requires ALL three thresholds (IC, IR, hit_rate). WARN/HALT
    branches are decided by IC alone — IR and hit_rate are reported but
    do not move the verdict between WARN and HALT (per the doc table:
    "0.08-0.111 → varies / WARN", "<0.08 → varies / HALT").

    The threshold_pass dict captures the exact per-metric thresholds
    used so a row from this table is self-explanatory.
    """
    threshold_pass = {
        "ic": PASS_IC_THRESHOLD,
        "ir": PASS_IR_THRESHOLD,
        "hit": PASS_HIT_THRESHOLD,
        "halt_ic": HALT_IC_THRESHOLD,
    }
    if (
        new_ic >= PASS_IC_THRESHOLD
        and new_ic_ir >= PASS_IR_THRESHOLD
        and new_hit_rate >= PASS_HIT_THRESHOLD
    ):
        verdict = "PASS"
    elif new_ic >= HALT_IC_THRESHOLD:
        verdict = "WARN"
    else:
        verdict = "HALT"
    return RevalidationVerdict(
        verdict=verdict,
        new_ic=new_ic,
        new_ic_ir=new_ic_ir,
        new_hit_rate=new_hit_rate,
        threshold_pass=threshold_pass,
    )


def compute_config_hash(
    *,
    horizon_days: int,
    ranker: str,
    features_sha: str,
    sample_freq: str,
    thresholds: dict[str, float] | None = None,
) -> str:
    """SHA-256 of the inputs that should make a revalidation reproducible.

    Two re-validations with identical config_hash + tag must produce
    identical verdicts (modulo upstream FRED/FMP/Polygon revisions —
    which we accept as outside the scope of "reproducible"). The
    UNIQUE constraint on (model_id, config_hash, revalidation_tag)
    enforces the idempotency contract at the DB level.
    """
    payload = {
        "horizon_days": horizon_days,
        "ranker": ranker,
        "features_sha": features_sha,
        "sample_freq": sample_freq,
        "thresholds": thresholds
        or {
            "ic": PASS_IC_THRESHOLD,
            "ir": PASS_IR_THRESHOLD,
            "hit": PASS_HIT_THRESHOLD,
            "halt_ic": HALT_IC_THRESHOLD,
        },
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class RevalidationRow:
    """Hydrated model_revalidations row for downstream consumers."""

    revalidation_id: int
    model_id: str
    revalidation_tag: str
    ran_at: datetime
    new_ic: float
    new_ic_ir: float
    new_hit_rate: float
    verdict: str
    config_hash: str
    threshold_pass: dict[str, float]
    new_model_path: str
    halt_artifact_path: str | None
    notes: str | None


class RevalidationsRepository:
    """Reads and writes against `model_revalidations`.

    Stateless aside from the DB handle. All methods are safe to call
    from any context; the underlying SibylDatabase pool handles
    connection sharing.
    """

    def __init__(self, db: SibylDatabase | None = None) -> None:
        self._db = db or SibylDatabase()

    @property
    def db(self) -> SibylDatabase:
        return self._db

    def upsert(
        self,
        *,
        model_id: str,
        revalidation_tag: str,
        verdict: RevalidationVerdict,
        config_hash: str,
        new_model_path: str,
        halt_artifact_path: str | None = None,
        notes: str | None = None,
    ) -> int:
        """Insert (or update existing) revalidation row, returning revalidation_id.

        Idempotent on (model_id, config_hash, revalidation_tag). On
        conflict, the row is updated with the latest metric values +
        verdict + halt_artifact_path so a re-run after a failed write
        recovers cleanly.
        """
        if verdict.verdict not in VERDICTS:
            raise ValueError(f"unknown verdict {verdict.verdict!r}")
        with self._db.transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO model_revalidations
                        (model_id, revalidation_tag,
                         new_ic, new_ic_ir, new_hit_rate,
                         verdict, config_hash, threshold_pass,
                         new_model_path, halt_artifact_path, notes)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (model_id, config_hash, revalidation_tag) DO UPDATE SET
                        ran_at = now(),
                        new_ic = EXCLUDED.new_ic,
                        new_ic_ir = EXCLUDED.new_ic_ir,
                        new_hit_rate = EXCLUDED.new_hit_rate,
                        verdict = EXCLUDED.verdict,
                        threshold_pass = EXCLUDED.threshold_pass,
                        new_model_path = EXCLUDED.new_model_path,
                        halt_artifact_path = EXCLUDED.halt_artifact_path,
                        notes = EXCLUDED.notes
                    RETURNING revalidation_id
                    """,
                    (
                        model_id,
                        revalidation_tag,
                        verdict.new_ic,
                        verdict.new_ic_ir,
                        verdict.new_hit_rate,
                        verdict.verdict,
                        config_hash,
                        json.dumps(verdict.threshold_pass),
                        new_model_path,
                        halt_artifact_path,
                        notes,
                    ),
                )
                (revalidation_id,) = cur.fetchone()
        return int(revalidation_id)

    def latest_for(self, model_id: str) -> RevalidationRow | None:
        """Most-recent revalidation row for ``model_id``, or None if absent."""
        with self._db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT revalidation_id, model_id, revalidation_tag, ran_at,
                           new_ic, new_ic_ir, new_hit_rate, verdict, config_hash,
                           threshold_pass, new_model_path, halt_artifact_path, notes
                    FROM model_revalidations
                    WHERE model_id = %s
                    ORDER BY ran_at DESC
                    LIMIT 1
                    """,
                    (model_id,),
                )
                row = cur.fetchone()
        if not row:
            return None
        return _row_from_tuple(row)

    def recent(self, *, limit: int = 5, model_id: str | None = None) -> list[RevalidationRow]:
        """Recent revalidations, newest first.

        Optional model_id filter — pass None for "across all models"
        (used by the Festina dashboard's revalidation panel).
        """
        with self._db.get_connection() as conn:
            with conn.cursor() as cur:
                if model_id is None:
                    cur.execute(
                        """
                        SELECT revalidation_id, model_id, revalidation_tag, ran_at,
                               new_ic, new_ic_ir, new_hit_rate, verdict, config_hash,
                               threshold_pass, new_model_path, halt_artifact_path, notes
                        FROM model_revalidations
                        ORDER BY ran_at DESC
                        LIMIT %s
                        """,
                        (limit,),
                    )
                else:
                    cur.execute(
                        """
                        SELECT revalidation_id, model_id, revalidation_tag, ran_at,
                               new_ic, new_ic_ir, new_hit_rate, verdict, config_hash,
                               threshold_pass, new_model_path, halt_artifact_path, notes
                        FROM model_revalidations
                        WHERE model_id = %s
                        ORDER BY ran_at DESC
                        LIMIT %s
                        """,
                        (model_id, limit),
                    )
                rows = cur.fetchall()
        return [_row_from_tuple(r) for r in rows]


def _row_from_tuple(row: tuple[Any, ...]) -> RevalidationRow:
    threshold_pass = row[9] if isinstance(row[9], dict) else json.loads(row[9])
    return RevalidationRow(
        revalidation_id=int(row[0]),
        model_id=row[1],
        revalidation_tag=row[2],
        ran_at=row[3],
        new_ic=float(row[4]),
        new_ic_ir=float(row[5]),
        new_hit_rate=float(row[6]),
        verdict=row[7],
        config_hash=row[8],
        threshold_pass=threshold_pass,
        new_model_path=row[10],
        halt_artifact_path=row[11],
        notes=row[12],
    )


__all__ = [
    "HALT_IC_THRESHOLD",
    "PASS_HIT_THRESHOLD",
    "PASS_IC_THRESHOLD",
    "PASS_IR_THRESHOLD",
    "VERDICTS",
    "RevalidationRow",
    "RevalidationVerdict",
    "RevalidationsRepository",
    "apply_gate",
    "compute_config_hash",
]
