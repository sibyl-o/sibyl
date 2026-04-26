"""Cross-process fan-out for chat_actions via PG LISTEN/NOTIFY.

Revision ID: 010
Revises: 009
Create Date: 2026-04-26

Closes the gap left by Phase 2 of the OpenClaw × portal integration:
in-process callers can wire ``ChatActions(event_hook=bus.publish_sync)``
to fan out state transitions to the portal's ``LiveEventBus``, but
**cross-process** state changes (CLI ``sibyl chatops resolve`` running
under cron, ``halt_consumer`` subprocess, festina-gate-chat collector,
etc.) bypass that hook entirely.

This migration adds a PG-level trigger on ``chat_actions`` INSERT and
UPDATE that emits ``pg_notify('chat_actions_changed', json_payload)``.
The dashboard process opens a single ``LISTEN`` connection and forwards
notifications to its in-process ``LiveEventBus``, giving the browser
real-time updates regardless of which process wrote the row.

Channel name: ``chat_actions_changed``
Payload JSON: ``{op, action_id, kind, status, session_id}``
  - op: 'INSERT' | 'UPDATE'
  - action_id: bigint (the action that changed)
  - kind, status, session_id: copied from the row for routing convenience

Subscribers should refresh affected panes (pending / consumable /
recent) and avoid relying solely on the payload — the SQL row is the
source of truth.
"""

from __future__ import annotations

from alembic import op

revision: str = "010"
down_revision: str | None = "009"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION chat_actions_notify() RETURNS trigger AS $$
        BEGIN
            PERFORM pg_notify(
                'chat_actions_changed',
                json_build_object(
                    'op',         TG_OP,
                    'action_id',  NEW.action_id,
                    'kind',       NEW.kind,
                    'status',     NEW.status,
                    'session_id', NEW.session_id
                )::text
            );
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
        """
    )

    op.execute("DROP TRIGGER IF EXISTS trg_chat_actions_notify ON chat_actions")
    op.execute(
        """
        CREATE TRIGGER trg_chat_actions_notify
            AFTER INSERT OR UPDATE ON chat_actions
            FOR EACH ROW
            EXECUTE FUNCTION chat_actions_notify()
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_chat_actions_notify ON chat_actions")
    op.execute("DROP FUNCTION IF EXISTS chat_actions_notify()")
