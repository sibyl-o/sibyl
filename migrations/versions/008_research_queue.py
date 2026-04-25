"""Research queue — ticket-driven idle-compute research loop.

Revision ID: 008
Revises: 007
Create Date: 2026-04-25

Backs the closed-loop research factory: producer drops tickets here,
claude-routine workers claim and drain them, outcomes are written back
for digest + audit.

Ticket lifecycle:
    queued → claimed → in_progress → (completed | failed)
                                    ↘ cancelled (manual)

`claim_next` uses `SELECT ... FOR UPDATE SKIP LOCKED` so concurrency=2
workers never claim the same ticket. The unique-claim invariant is
enforced by transaction, not application code.
"""

from __future__ import annotations

from alembic import op

revision: str = "008"
down_revision: str | None = "007"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS research_queue (
            ticket_id      BIGSERIAL PRIMARY KEY,
            kind           TEXT NOT NULL CHECK (kind IN (
                'AUDIT', 'HYPOTHESIS', 'TOURNAMENT_RUN', 'EXPLAIN',
                'SENTIMENT_LABEL', 'ADVERSARIAL_VALIDATION'
            )),
            payload        JSONB NOT NULL,
            status         TEXT NOT NULL DEFAULT 'queued' CHECK (status IN (
                'queued', 'claimed', 'in_progress', 'completed',
                'failed', 'cancelled'
            )),
            priority       INT NOT NULL DEFAULT 5,
            retry_count    INT NOT NULL DEFAULT 0,
            created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
            claimed_at     TIMESTAMPTZ,
            completed_at   TIMESTAMPTZ,
            claimed_by     TEXT,
            outcome        JSONB,
            evidence_uri   TEXT,
            error_message  TEXT
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_research_queue_claim
            ON research_queue (status, kind, priority DESC, created_at ASC)
            WHERE status = 'queued'
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_research_queue_recent
            ON research_queue (created_at DESC)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_research_queue_kind_recent
            ON research_queue (kind, created_at DESC)
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS research_queue CASCADE")
