"""Partial index supporting research_queue stale-claim reclaim.

Revision ID: 027
Revises: 026
Create Date: 2026-05-30

``ResearchQueue.reclaim_stale`` scans for tickets stuck in
``status IN ('claimed','in_progress')`` past an age fence on
``claimed_at`` (a crashed/SIGKILLed worker leaves them orphaned). This
partial index covers ONLY in-flight rows, so the reclaim scan never
touches the queued/terminal bulk of the table. The leading ``status``
column serves both the dead-letter status filter and the per-status
timeout branches; ``claimed_at`` supports the age-fence range and the
``ORDER BY claimed_at ASC`` candidate selection.
"""

from __future__ import annotations

from alembic import op

revision: str = "027"
down_revision: str | None = "026"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    # CREATE INDEX is non-destructive — no SAFETY comment required.
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_research_queue_reclaim
            ON research_queue (status, claimed_at)
            WHERE status IN ('claimed', 'in_progress')
        """
    )


def downgrade() -> None:
    # SAFETY: dropping an index is non-destructive (no data loss); inside
    # downgrade() which is exempt from the destructive-migration lint anyway.
    op.execute("DROP INDEX IF EXISTS idx_research_queue_reclaim")
