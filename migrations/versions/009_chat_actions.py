"""Chat-driven action queue — Telegram approval/halt/gate/promote workflow.

Revision ID: 009
Revises: 008
Create Date: 2026-04-25

Backs the chat_ops layer: Sibyl writes pending action rows, OpenClaw
polls + posts Telegram messages with inline keyboards, the user taps
a button, OpenClaw shells out ``sibyl chatops resolve <action_id> ...``
which writes the consumed_outcome JSONB. Sibyl-side consumers
(LiveTrader, Festina gate, KillSwitch wrapper, registry promote) poll
for their pending actions and act on consumed rows.

Action lifecycle:
    pending ─► confirmed | denied | expired | consumed
                                              ^
                                              └─ producer reads outcome,
                                                 marks consumed once
                                                 the side-effect lands

`pending → confirmed` and `pending → denied` are user-driven (button tap).
`pending → expired` is set by `expire_pending` cleanup (run from cron).
`(confirmed|denied) → consumed` is producer-driven once it's read the
outcome — prevents the same action from being acted on twice if the
producer crashes mid-process.
"""

from __future__ import annotations

from alembic import op

revision: str = "009"
down_revision: str | None = "008"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS chat_actions (
            action_id        BIGSERIAL PRIMARY KEY,
            kind             TEXT NOT NULL CHECK (kind IN (
                'HALT', 'GATE', 'TRADE', 'PROMOTE', 'DEPRECATE'
            )),
            payload          JSONB NOT NULL,
            requested_by     TEXT NOT NULL,
            requested_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
            expires_at       TIMESTAMPTZ NOT NULL,
            status           TEXT NOT NULL DEFAULT 'pending' CHECK (status IN (
                'pending', 'confirmed', 'denied', 'expired', 'consumed'
            )),
            resolved_at      TIMESTAMPTZ,
            resolved_by      TEXT,
            consumed_at      TIMESTAMPTZ,
            consumed_outcome JSONB,
            telegram_message_id TEXT,
            session_id       TEXT
        )
        """
    )
    # Producer poll: "any pending non-expired action of these kinds for
    # this session?" → kind + status + expires_at
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_chat_actions_pending
            ON chat_actions (kind, status, expires_at)
            WHERE status = 'pending'
        """
    )
    # Producer poll for consumable rows: "any confirmed/denied action of
    # this kind I haven't consumed yet?"
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_chat_actions_consumable
            ON chat_actions (kind, status, resolved_at)
            WHERE status IN ('confirmed', 'denied')
        """
    )
    # Session-scoped queries — A4 trade approval needs cumulative notional
    # within a session, so an indexed lookup by session_id pays off.
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_chat_actions_session
            ON chat_actions (session_id, kind, requested_at DESC)
            WHERE session_id IS NOT NULL
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS chat_actions CASCADE")
