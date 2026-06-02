"""Widen research_registry.priority CHECK to allow priority 5 (backlog tier).

Revision ID: 033
Revises: 032
Create Date: 2026-06-02

The ``research_registry.priority`` CHECK from migration 003 allowed only 1-4,
but the JSON research registry has long used **priority 5** as the lowest
'backlog/someday' tier — 118 of ~408 items. The JSON backend stored it fine
(no DB constraint), so the value is real data; the constraint was simply too
narrow. This blocked the ADR-011 research-registry backfill (and therefore the
``SIBYL_REGISTRY_BACKEND=pg`` flip).

Widens the constraint to ``BETWEEN 1 AND 5`` to match the data. ``migrate_json_to_pg``'s
``_priority()`` helper also parses ``"P1"``-``"P4"`` strings and clamps to 1-5.
"""

from __future__ import annotations

from alembic import op

revision: str = "033"
down_revision: str | None = "032"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def _set_priority_constraint(lo: int, hi: int) -> None:
    # SAFETY: drop-and-recreate the named CHECK constraint. Not destructive (no
    # data loss): it only widens/narrows the allowed priority range; no column,
    # row, or index is touched, and IF EXISTS makes the drop idempotent.
    op.execute(
        "ALTER TABLE research_registry DROP CONSTRAINT IF EXISTS research_registry_priority_check"
    )
    op.execute(
        "ALTER TABLE research_registry ADD CONSTRAINT research_registry_priority_check "
        f"CHECK (priority BETWEEN {lo} AND {hi})"
    )


def upgrade() -> None:
    _set_priority_constraint(1, 5)


def downgrade() -> None:
    # SAFETY: re-narrowing to 1-4 will fail if any priority-5 rows exist; the
    # operator must relabel them first. Acceptable for a downgrade path.
    _set_priority_constraint(1, 4)
