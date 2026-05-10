"""Model revalidation history table.

Revision ID: 017
Revises: 016
Create Date: 2026-05-10

Stores the verdict of every model re-validation run so the dashboard,
ADR audit trail, and the live trading halt-gate can read a single
source of truth instead of scraping logs. Born of the 2026-05-10 v7
re-validation requirement (docs/audits/2026-05-10-v7-validation-status):
ADR-002's IC=0.139 number was reported pre-bugfix and we need a durable
record proving each retrain re-confirms (or fails to confirm) the
acceptance threshold.

Verdict mapping:
  IC >= 0.111 AND IR >= 0.84 AND hit >= 0.85  → 'PASS'
  0.08 <= IC < 0.111                          → 'WARN'
  IC < 0.08                                   → 'HALT'

Reproducibility: config_hash is SHA-256 over (thresholds, horizon,
ranker, features SHA, sample frequency). The UNIQUE constraint on
(model_id, config_hash, revalidation_tag) means a re-run with
identical config + tag is idempotent.

HALT verdict has a side effect outside this table: writes
/tmp/sibyl-dx/halt.json so OCaml DX refuses orders. The new column
halt_artifact_path captures the IPC path so an operator can audit the
linkage.
"""

from __future__ import annotations

from alembic import op

revision: str = "017"
down_revision: str | None = "016"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS model_revalidations (
            revalidation_id     BIGSERIAL PRIMARY KEY,
            model_id            TEXT NOT NULL,
            revalidation_tag    TEXT NOT NULL,
            ran_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
            new_ic              DOUBLE PRECISION NOT NULL,
            new_ic_ir           DOUBLE PRECISION NOT NULL,
            new_hit_rate        DOUBLE PRECISION NOT NULL,
            verdict             TEXT NOT NULL CHECK (verdict IN ('PASS','WARN','HALT')),
            config_hash         TEXT NOT NULL,
            threshold_pass      JSONB NOT NULL,
            new_model_path      TEXT NOT NULL,
            halt_artifact_path  TEXT,
            notes               TEXT,
            CONSTRAINT model_revalidations_unique
                UNIQUE (model_id, config_hash, revalidation_tag)
        )
        """
    )
    # Hot path: dashboard / `sibyl model revalidate-history` reads the
    # latest verdict for a given model_id.
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_model_revalidations_model_ran_at
            ON model_revalidations (model_id, ran_at DESC)
        """
    )
    # Verdict-only filter: dashboard's "any active HALT" query.
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_model_revalidations_verdict
            ON model_revalidations (verdict, ran_at DESC)
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS model_revalidations CASCADE")
