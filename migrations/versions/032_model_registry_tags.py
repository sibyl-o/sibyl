"""Add tags column to model_registry (ADR-011 Phase 1 — persist model tags to PG).

Revision ID: 032
Revises: 031
Create Date: 2026-06-02

``ModelEntry.tags`` (added in #536) was serialized only on the JSON backend;
the PG backend silently dropped it — no column, and ``_UPSERT_SQL`` never
wrote it. The ``dl_expert`` tag is load-bearing for the ADR-005 §5 gate
(``count_dl_experts``), so under ``SIBYL_REGISTRY_BACKEND=pg`` it must persist
or the gate (currently at its 5/5 threshold) would silently read 0 and
re-freeze the deep hedger.

Adds a JSONB ``tags`` column defaulting to ``[]``. ``_row_to_entry`` already
reads it defensively (``_json_or(row.get("tags"), [])``), so this is purely
additive — existing rows get ``[]`` and the registry keeps working unchanged.
"""

from __future__ import annotations

from alembic import op

revision: str = "032"
down_revision: str | None = "031"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE model_registry "
        "ADD COLUMN IF NOT EXISTS tags JSONB NOT NULL DEFAULT '[]'::jsonb"
    )


def downgrade() -> None:
    # SAFETY: dropping the tags column loses any persisted tags (incl.
    # dl_expert). Destructive, but acceptable on a downgrade path; the JSON
    # backend still carries tags so they can be re-migrated.
    op.execute("ALTER TABLE model_registry DROP COLUMN IF EXISTS tags")
