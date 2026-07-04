"""Live-validation stamp columns on model_registry (ADR-021 safe-demote residual).

Revision ID: 050
Revises: 049
Create Date: 2026-07-04

The ``model_registry`` ``status='production'`` label is the paper ``@production``
resolution pointer (``cli/factory.py._resolve_model_dir``), NOT a live-validation
claim — the live-order path is ``model_dir``-pinned and reads no registry. The
two-stage promotion gate (backtest entry + live-settled confirmation, #1125-#1128)
computes live-worthiness from ``model_performance_series`` but had nowhere durable
to stamp its verdict. These columns are that stamp, read only by the new
``get_live_production`` accessor:

* ``live_validated`` — the gate's boolean verdict; the ONLY field a live-routing
  consumer keys on. Defaults FALSE so every existing/legacy row is un-validated.
* ``live_validated_at`` — UTC timestamp of the stamp (NULL until validated / after
  a revoke).
* ``live_validation_note`` — evidence provenance ("two-stage gate: n=214
  live-settled, PSR 0.93 …"); a revoke APPENDS "revoked <iso>: <reason>" so the
  audit trail survives the demote.

Additive and backward-compatible: ``_dict_to_entry``/``_row_to_entry`` read them
defensively (missing → False/None), so old JSON files and pre-050 rows load
unchanged.
"""

from __future__ import annotations

from alembic import op

revision: str = "050"
down_revision: str | None = "049"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_LIVE_VALIDATION_COLUMNS = (
    "live_validated BOOLEAN NOT NULL DEFAULT FALSE",
    "live_validated_at TIMESTAMPTZ NULL",
    "live_validation_note TEXT NULL",
)


def upgrade() -> None:
    for col in _LIVE_VALIDATION_COLUMNS:
        op.execute(f"ALTER TABLE model_registry ADD COLUMN IF NOT EXISTS {col}")


def downgrade() -> None:
    for col in _LIVE_VALIDATION_COLUMNS:
        name = col.split()[0]
        op.execute(f"ALTER TABLE model_registry DROP COLUMN IF EXISTS {name}")
