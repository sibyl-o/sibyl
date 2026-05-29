"""Procedural playbooks — self-improving how-to memory distilled from trajectories.

Revision ID: 025
Revises: 024
Create Date: 2026-05-28

Sibyl already records *what* it learned (``lessons``, migration 011) and
*why* a ticket was opened (``research_queue``). What it lacked was a
distilled, reusable *how-to* surface: when a kill-switch trips on
signature X, here are the diagnose→fix→verify steps that historically
resolved it. This table is that surface — the procedural analog of the
declarative ``lessons`` store, and the substrate for Hermes-style
"skills that improve during use".

Schema choices (mirrors ``lessons`` where it can so the CRUD wrapper and
LanceDB sidecar stay structurally identical):

* ``trigger_kind`` — the class of event a playbook applies to. ``trade``
  is advisory prompt-context for the LessonConditioner; the other four
  are operational (kill_switch / anomaly / drift / retrain).
* ``signature`` — the normalized event key (reuses anomaly dedup-key
  normalization) used for O(1) lookup at application sites.
* ``steps`` — ordered JSONB list of ``{phase, text, evidence_ids}`` where
  phase ∈ diagnose|fix|verify. This is the procedural payload.
* ``applies_to`` — JSONB match hints (regimes, domains, reason strings).
* ``times_applied`` / ``times_succeeded`` / ``success_score`` — the
  improve-during-use signal. ``success_score`` drives retrieval rank and
  the auto-deprecate floor.
* ``applications`` — JSONB audit log of each application
  (``{ref, status, at}``); ``record_application`` appends here.
* ``transferable`` — gates cross-domain reuse (Phase 5 PlaybookBridge).
* ``status`` + ``superseded_by`` — same supersede-chain provenance as
  ``lessons``; never DELETE.

Indexes prioritize the application read patterns:
  - lookup_by_signature: (trigger_kind, status) + signature
"""

from __future__ import annotations

from alembic import op

revision: str = "025"
down_revision: str | None = "024"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS playbooks (
            id                      BIGSERIAL PRIMARY KEY,
            created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
            trigger_kind            TEXT NOT NULL CHECK (trigger_kind IN (
                'kill_switch',
                'anomaly',
                'drift',
                'retrain',
                'trade'
            )),
            signature               TEXT NOT NULL,
            domain                  TEXT,
            title                   TEXT NOT NULL,
            steps                   JSONB NOT NULL DEFAULT '[]'::jsonb,
            applies_to              JSONB NOT NULL DEFAULT '{}'::jsonb,
            times_applied           INTEGER NOT NULL DEFAULT 0,
            times_succeeded         INTEGER NOT NULL DEFAULT 0,
            success_score           REAL NOT NULL DEFAULT 0,
            applications            JSONB NOT NULL DEFAULT '[]'::jsonb,
            source_trajectory_ids   JSONB,
            transferable            BOOLEAN NOT NULL DEFAULT false,
            status                  TEXT NOT NULL DEFAULT 'active'
                                        CHECK (status IN ('active', 'deprecated')),
            superseded_by           BIGINT REFERENCES playbooks(id) ON DELETE SET NULL
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_playbooks_kind_status
            ON playbooks (trigger_kind, status)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_playbooks_signature
            ON playbooks (signature)
        """
    )


def downgrade() -> None:
    # SAFETY: additive migration; downgrade is a dev-only escape hatch.
    # Dropping the table loses all distilled playbooks and their
    # application history — acceptable because PG playbooks are
    # regenerable from trajectories by the weekly synthesizer.
    op.execute("DROP TABLE IF EXISTS playbooks CASCADE")
