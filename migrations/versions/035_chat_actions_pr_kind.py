"""Add PR to chat_actions.kind CHECK constraint.

Revision ID: 035
Revises: 034
Create Date: 2026-06-03

Background — the autonomous dev loop (PR #626) opens PRs that may need a
human decision (a diff that touches non-safe paths, or one whose local
gate stayed red and was handed off as a ``[needs-human]`` draft). In
"complement" auto-merge mode, safe+green PRs merge silently and only the
human-needed ones should ping the operator. We reuse the existing
``chat_actions`` approval substrate (Telegram inline buttons → confirm/
deny → consumer), which requires a new ``PR`` kind.

This mirrors migration 021 (which added ALERT): drop + recreate the
``kind`` CHECK as a strict superset. The downgrade refuses to run while
PR rows exist, to avoid silent data loss.
"""

from __future__ import annotations

from alembic import op

revision: str = "035"
down_revision: str | None = "034"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    # SAFETY: dropping a CHECK constraint does not touch row data; the
    # ADD CONSTRAINT immediately below recreates a strict-superset
    # constraint (the existing kinds + 'PR') in the same transaction, so
    # no row that validated under the old constraint can fail under the
    # new one.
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


def downgrade() -> None:
    # Refuse to downgrade if PR rows exist — data loss without explicit
    # operator action (DELETE or transition kind first, then downgrade).
    op.execute(
        """
        DO $$
        DECLARE n integer;
        BEGIN
            SELECT COUNT(*) INTO n FROM chat_actions WHERE kind = 'PR';
            IF n > 0 THEN
                RAISE EXCEPTION
                    'cannot downgrade — % chat_actions rows still have kind=PR. '
                    'DELETE them first or transition kind manually, then re-run.', n;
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
                'HALT', 'GATE', 'TRADE', 'PROMOTE', 'DEPRECATE', 'ALERT'
            ))
        """
    )
