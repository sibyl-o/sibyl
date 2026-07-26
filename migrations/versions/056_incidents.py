"""incidents table — PG source-of-truth for the incident/ticket layer.

Spec: docs/superpowers/specs/2026-07-24-slack-github-incident-triage-design.md §6.
GitHub is a projection; this table is canonical. The partial unique index makes
two OPEN incidents with the same signature unrepresentable.
"""

from __future__ import annotations

from alembic import op

revision: str = "056"
down_revision: str | None = "055"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute("SET lock_timeout = '10s'")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS incidents (
            id                     BIGSERIAL PRIMARY KEY,
            signature_hash         TEXT NOT NULL,
            signature_debug        TEXT NOT NULL,
            event_type             TEXT NOT NULL,
            domain                 TEXT,
            entity                 TEXT,
            severity               TEXT NOT NULL CHECK (severity IN (
                                       'critical', 'warning', 'info'
                                   )),
            state                  TEXT NOT NULL DEFAULT 'open' CHECK (state IN (
                                       'open', 'investigating', 'draft_pending_review',
                                       'resolved', 'closed'
                                   )),
            close_reason           TEXT CHECK (close_reason IN (
                                       'auto_resolved', 'operator_resolved', 'superseded'
                                   )),
            first_seen_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
            last_seen_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
            occurrence_count       INT NOT NULL DEFAULT 1,
            reopen_count           INT NOT NULL DEFAULT 0,
            recovery_pending_since TIMESTAMPTZ,
            investigator_run_id    TEXT,
            gh_issue_number        INT,
            gh_last_synced_at      TIMESTAMPTZ,
            inhibited_by           BIGINT REFERENCES incidents(id),
            muted_until            TIMESTAMPTZ,
            payload                JSONB NOT NULL DEFAULT '{}'::jsonb
        )
        """
    )
    # Race-killer: at most ONE active incident per signature. ON CONFLICT on this
    # index turns a concurrent second-fire into an occurrence bump, not a new row.
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_incidents_open_sig
            ON incidents (signature_hash)
            WHERE state IN ('open', 'investigating', 'draft_pending_review')
        """
    )
    # Recovery/close sweeps read pending closes by recovery_pending_since.
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_incidents_recovery_pending
            ON incidents (recovery_pending_since)
            WHERE recovery_pending_since IS NOT NULL
        """
    )
    # NOTIFY trigger — latency hint for the (P1) projector/listener. P0 does not
    # consume it, but the durable row is the source of truth either way.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION incidents_notify() RETURNS trigger AS $$
        BEGIN
            PERFORM pg_notify(
                'incidents_changed',
                json_build_object(
                    'op',    TG_OP,
                    'id',    NEW.id,
                    'state', NEW.state
                )::text
            );
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute("DROP TRIGGER IF EXISTS trg_incidents_notify ON incidents")
    op.execute(
        """
        CREATE TRIGGER trg_incidents_notify
            AFTER INSERT OR UPDATE ON incidents
            FOR EACH ROW
            EXECUTE FUNCTION incidents_notify()
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_incidents_notify ON incidents")
    op.execute("DROP FUNCTION IF EXISTS incidents_notify()")
    op.execute("DROP TABLE IF EXISTS incidents CASCADE")
