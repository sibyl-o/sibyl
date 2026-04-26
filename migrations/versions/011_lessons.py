"""Cross-side lessons store — Mac sessions + gmk routines write here.

Revision ID: 011
Revises: 010
Create Date: 2026-04-26

The two halves of the brain (Mac-side Claude Code, gmk-side OpenClaw +
claude-routines) didn't have a shared place to record what each iteration
learned. This table is that surface.

Schema choices:

* ``source`` is free-text but follows ``<host>:<actor>`` convention, e.g.
  ``mac:claude-code``, ``gmk:07-research-audit``, ``auto:tournament``,
  ``auto:anomaly_subscriber``. Used for filtering ("what did OpenClaw
  learn yesterday" → ``WHERE source LIKE 'gmk:%'``).
* ``kind`` is constrained to a small enum so the index is dense and
  consumers (portal pane, MCP tool) can render kind-specific views.
* ``detail`` is JSONB — schema-on-read, lets each writer carry whatever
  context is meaningful (commits, ticket_ids, gate evidence, etc.).
* ``links`` is JSONB pointing to canonical sources (``audit_id``,
  ``ticket_id``, ``commit``, ``session_id``) — keeps lessons as
  summaries, not duplicate data.
* ``superseded_by`` self-FK lets later synthesis lessons (kind=
  ``synthesis``) point back to the raw observations they aggregated;
  never DELETE — provenance preserved.

Indexes prioritize the read patterns we expect:
  - "last 7d by kind" (kind+created_at DESC)
  - "last 7d by source" (source+created_at DESC)
  - "last 30d in equities domain" (domain+kind+created_at DESC,
    partial WHERE domain IS NOT NULL)
"""

from __future__ import annotations

from alembic import op

revision: str = "011"
down_revision: str | None = "010"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS lessons (
            id              BIGSERIAL PRIMARY KEY,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            source          TEXT NOT NULL,
            kind            TEXT NOT NULL CHECK (kind IN (
                'session_debrief',
                'routine_outcome',
                'anomaly',
                'auto_promotion',
                'auto_deprecation',
                'manual',
                'synthesis'
            )),
            domain          TEXT,
            summary         TEXT NOT NULL,
            detail          JSONB NOT NULL DEFAULT '{}'::jsonb,
            links           JSONB,
            confidence      REAL CHECK (confidence IS NULL
                                        OR (confidence >= 0 AND confidence <= 1)),
            superseded_by   BIGINT REFERENCES lessons(id) ON DELETE SET NULL
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_lessons_kind_recent
            ON lessons (kind, created_at DESC)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_lessons_source_recent
            ON lessons (source, created_at DESC)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_lessons_domain_kind
            ON lessons (domain, kind, created_at DESC)
            WHERE domain IS NOT NULL
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS lessons CASCADE")
