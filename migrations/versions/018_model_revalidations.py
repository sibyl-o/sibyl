"""Model revalidation verdicts (Stream 7b — closes M5 from PR #14).

Revision ID: 018
Revises: 017
Create Date: 2026-05-10

ADR-002 §5.1 names the equities-v7 revalidation gate but Sibyl had no
storage for the verdict it produces. This migration adds a single
``model_revalidations`` table that the Stream 7c CLI writes to on every
PASS / WARN / HALT decision.

One row per ``sibyl equities revalidate`` invocation. The dashboard's
Festina panel reads ``latest()`` per ``model_id`` to surface the verdict
alongside source/composite stats; the operator runbook expects a HALT
row to coincide with ``/tmp/sibyl-dx/halt.json`` being written by the
CLI.

Originally branched off 015 alongside 016 and 017, creating a three-head
chain rejected by `alembic upgrade head`. Reparented onto 017 on
2026-05-17 as part of the merge-heads cleanup. The operations in
016/017/018 touch disjoint tables (positions_ledger CHECK / festina
horizon column / model_revalidations table) so order is immaterial for
any deployed DB.
"""

from __future__ import annotations

from alembic import op

revision: str = "018"
down_revision: str | None = "017"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS model_revalidations (
            revalidation_id BIGSERIAL PRIMARY KEY,
            model_id        TEXT NOT NULL,
            verdict         TEXT NOT NULL,
            new_ic          DOUBLE PRECISION,
            new_ic_ir       DOUBLE PRECISION,
            new_hit_rate    DOUBLE PRECISION,
            config_hash     TEXT,
            notes           TEXT,
            ran_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
            CHECK (verdict IN ('PASS','WARN','HALT'))
        )
    """)

    # The dashboard's "latest verdict per model" query is
    # ``ORDER BY ran_at DESC LIMIT 1`` per model_id — this index makes
    # it an index-only scan.
    op.execute("""
        CREATE INDEX IF NOT EXISTS model_revalidations_model_ran_at_idx
            ON model_revalidations (model_id, ran_at DESC)
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS model_revalidations")
