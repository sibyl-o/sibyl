"""Add PROMOTION_APPROVAL to chat_actions.kind CHECK constraint.

Revision ID: 037
Revises: 036
Create Date: 2026-06-10

Background — the ADR-004 §7 / ADR-005 shadow→live operator gate was a dead
end: paper_soak.py reads ``chat_actions`` for the most recent
``kind='PROMOTION_APPROVAL'`` row per domain to decide whether the operator
has signed off (the four-gate promotion board), but that kind was never in
``VALID_KINDS`` nor the DB CHECK constraint, and no producer ever wrote one.
A domain like crypto could pass every measurable gate (28-day clock, 100+
settlements, clean reconciliation) and still never promote, because the
``/promote_from_shadow`` exit it waited on did not exist.

This migration adds the producer side at the schema layer. The new
``sibyl model promote-from-shadow <domain>`` CLI records a
``kind='PROMOTION_APPROVAL'`` chat-action (status ``confirmed``) that
paper_soak then reads as ``approval='approved'``, unblocking the
READY_FOR_APPROVAL → operator-approved transition.

Mirrors migrations 021 (ALERT) and 036 (PR): drop + recreate the ``kind``
CHECK as a strict superset. The downgrade refuses to run while
PROMOTION_APPROVAL rows exist, to avoid silent data loss.
"""

from __future__ import annotations

from alembic import op

revision: str = "037"
down_revision: str | None = "036"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    # SAFETY: dropping a CHECK constraint does not touch row data; the
    # ADD CONSTRAINT immediately below recreates a strict-superset
    # constraint (the existing kinds + 'PROMOTION_APPROVAL') in the same
    # transaction, so no row that validated under the old constraint can
    # fail under the new one.
    op.execute(
        """
        ALTER TABLE chat_actions
            DROP CONSTRAINT IF EXISTS chat_actions_kind_check
        """
    )
    op.execute(
        """
        ALTER TABLE chat_actions
            ADD CONSTRAINT chat_actions_kind_check
            CHECK (kind IN (
                'HALT', 'GATE', 'TRADE', 'PROMOTE', 'DEPRECATE', 'ALERT',
                'PR', 'PROMOTION_APPROVAL'
            ))
        """
    )


def downgrade() -> None:
    # Refuse to downgrade if PROMOTION_APPROVAL rows exist — data loss
    # without explicit operator action (DELETE or transition kind first).
    op.execute(
        """
        DO $$
        DECLARE n integer;
        BEGIN
            SELECT COUNT(*) INTO n FROM chat_actions WHERE kind = 'PROMOTION_APPROVAL';
            IF n > 0 THEN
                RAISE EXCEPTION
                    'cannot downgrade — % chat_actions rows still have '
                    'kind=PROMOTION_APPROVAL. DELETE them first or transition '
                    'kind manually, then re-run.', n;
            END IF;
        END $$;
        """
    )
    op.execute(
        """
        ALTER TABLE chat_actions
            DROP CONSTRAINT IF EXISTS chat_actions_kind_check
        """
    )
    op.execute(
        """
        ALTER TABLE chat_actions
            ADD CONSTRAINT chat_actions_kind_check
            CHECK (kind IN (
                'HALT', 'GATE', 'TRADE', 'PROMOTE', 'DEPRECATE', 'ALERT', 'PR'
            ))
        """
    )
