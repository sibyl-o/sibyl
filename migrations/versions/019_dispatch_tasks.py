"""Dispatch tasks — PG-backed multi-agent task fan-out queue.

Revision ID: 019
Revises: 018
Create Date: 2026-05-16

Pattern C from the multi-agent dispatch design: a "dispatcher" Claude
session enqueues self-contained sub-task briefs, one or more worker
Claude sessions claim them atomically via ``SELECT ... FOR UPDATE
SKIP LOCKED``, execute in an isolated git worktree, open a PR, and
write the result back. Shape is a direct port of ``research_queue``
(migration 008) and ``chat_actions`` (009/010) — same status enum
arc, same NOTIFY trigger for dashboard fan-out.

Lifecycle:
    queued → claimed → in_progress → (completed | failed)
                                    ↘ cancelled (manual)

``down_revision="018"`` chains off the linearized 016→017→018 sequence.
Originally 016/017/018 each branched off 015 (creating a three-head
chain rejected by ``alembic upgrade head``); 017 and 018 were reparented
on 2026-05-17 so the full sequence is 015→016→017→018→019.
"""

from __future__ import annotations

from alembic import op

revision: str = "019"
down_revision: str | None = "018"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dispatch_tasks (
            dispatch_id      BIGSERIAL PRIMARY KEY,
            parent_session   TEXT NOT NULL,
            worker_session   TEXT,
            subtask_brief    TEXT NOT NULL,
            payload          JSONB NOT NULL DEFAULT '{}'::jsonb,
            status           TEXT NOT NULL DEFAULT 'queued' CHECK (status IN (
                'queued', 'claimed', 'in_progress',
                'completed', 'failed', 'cancelled'
            )),
            priority         INT  NOT NULL DEFAULT 5,
            retry_count      INT  NOT NULL DEFAULT 0,
            pr_url           TEXT,
            outcome          JSONB,
            evidence_uri     TEXT,
            error_message    TEXT,
            created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
            claimed_at       TIMESTAMPTZ,
            completed_at     TIMESTAMPTZ
        )
        """
    )
    # Worker claim hot path: status='queued' ORDER BY priority DESC, created_at ASC.
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_dispatch_tasks_claim
            ON dispatch_tasks (status, priority DESC, created_at ASC)
            WHERE status = 'queued'
        """
    )
    # Dispatcher's "what did I enqueue" lookup.
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_dispatch_tasks_parent
            ON dispatch_tasks (parent_session, created_at DESC)
        """
    )
    # Recency scan for dashboard pane.
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_dispatch_tasks_recent
            ON dispatch_tasks (created_at DESC)
        """
    )

    # ── Cross-process fan-out via LISTEN/NOTIFY ────────────────────────
    # Mirror of migration 010 (chat_actions_notify). The dashboard process
    # opens a single LISTEN connection and forwards notifications to its
    # in-process LiveEventBus, giving the browser real-time updates
    # regardless of which process wrote the row.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION dispatch_tasks_notify() RETURNS trigger AS $$
        BEGIN
            PERFORM pg_notify(
                'dispatch_tasks_changed',
                json_build_object(
                    'op',             TG_OP,
                    'dispatch_id',    NEW.dispatch_id,
                    'status',         NEW.status,
                    'parent_session', NEW.parent_session,
                    'worker_session', NEW.worker_session
                )::text
            );
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute("DROP TRIGGER IF EXISTS trg_dispatch_tasks_notify ON dispatch_tasks")
    op.execute(
        """
        CREATE TRIGGER trg_dispatch_tasks_notify
            AFTER INSERT OR UPDATE ON dispatch_tasks
            FOR EACH ROW
            EXECUTE FUNCTION dispatch_tasks_notify()
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_dispatch_tasks_notify ON dispatch_tasks")
    op.execute("DROP FUNCTION IF EXISTS dispatch_tasks_notify()")
    op.execute("DROP TABLE IF EXISTS dispatch_tasks CASCADE")
