"""Cross-link lessons ↔ research_queue with caused_by FKs.

Revision ID: 023
Revises: 022
Create Date: 2026-05-24

Closes the learning-loop traceability gap: HYPOTHESIS tickets dropped by
the weekly synthesizer carried no pointer to the lesson that motivated
them, and lessons written by the tournament's auto-promote carried no
pointer to the ticket they resolved. Without these FKs, "did we
actually get smarter on the thing we said we'd study?" was not
queryable.

Two columns, both nullable, both ``ON DELETE SET NULL`` (we never want
a synthesis cleanup to cascade-delete tickets, or vice versa — the
historical chain stays even when a parent row is GC'd):

* ``research_queue.caused_by_lesson_id BIGINT → lessons.id``
* ``lessons.caused_by_ticket_id BIGINT → research_queue.ticket_id``

Indexed for the two natural queries:
* "show me all tickets spawned by lesson X" (synthesizer audit)
* "show me all lessons that closed ticket Y" (tournament audit)
"""

from __future__ import annotations

from alembic import op

revision: str = "023"
down_revision: str | None = "022"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE research_queue
            ADD COLUMN IF NOT EXISTS caused_by_lesson_id BIGINT
                REFERENCES lessons(id) ON DELETE SET NULL
        """
    )
    op.execute(
        """
        ALTER TABLE lessons
            ADD COLUMN IF NOT EXISTS caused_by_ticket_id BIGINT
                REFERENCES research_queue(ticket_id) ON DELETE SET NULL
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_research_queue_caused_by_lesson
            ON research_queue (caused_by_lesson_id)
            WHERE caused_by_lesson_id IS NOT NULL
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_lessons_caused_by_ticket
            ON lessons (caused_by_ticket_id)
            WHERE caused_by_ticket_id IS NOT NULL
        """
    )


def downgrade() -> None:
    # SAFETY: downgrade drops the FK columns. Any rows that recorded a
    # causal link lose that history. Acceptable because the migration
    # is additive and downgrade is a dev-only escape hatch.
    op.execute("DROP INDEX IF EXISTS idx_lessons_caused_by_ticket")
    op.execute("DROP INDEX IF EXISTS idx_research_queue_caused_by_lesson")
    op.execute("ALTER TABLE lessons DROP COLUMN IF EXISTS caused_by_ticket_id")
    op.execute(
        "ALTER TABLE research_queue DROP COLUMN IF EXISTS caused_by_lesson_id"
    )
