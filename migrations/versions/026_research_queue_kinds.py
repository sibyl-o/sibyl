"""Realign research_queue.kind CHECK with VALID_KINDS (OPS_TICKET, PROMPT_OPTIMIZE).

Revision ID: 026
Revises: 025
Create Date: 2026-05-29

The ``research_queue.kind`` CHECK constraint created in 008 listed only the
original six kinds. Two kinds were later added to
``sibyl.research.queue.VALID_KINDS`` without a matching DB migration:

* ``OPS_TICKET``      — service_health failure micro-tasks.
* ``PROMPT_OPTIMIZE`` — consumed by ``sibyl.optim.queue_consumer`` (the prompt
  optimizer's autonomous loop).

Inserting either kind failed with ``research_queue_kind_check`` violation
(caught in a live smoke test of the prompt-optimize timer). This migration
widens the constraint to match the application's ``VALID_KINDS`` exactly.
"""

from __future__ import annotations

from alembic import op

revision: str = "026"
down_revision: str | None = "025"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

# Keep in sync with sibyl.research.queue.VALID_KINDS.
_ALL_KINDS = (
    "'AUDIT', 'HYPOTHESIS', 'TOURNAMENT_RUN', 'EXPLAIN', 'SENTIMENT_LABEL', "
    "'ADVERSARIAL_VALIDATION', 'OPS_TICKET', 'PROMPT_OPTIMIZE'"
)
_ORIGINAL_KINDS = (
    "'AUDIT', 'HYPOTHESIS', 'TOURNAMENT_RUN', 'EXPLAIN', 'SENTIMENT_LABEL', "
    "'ADVERSARIAL_VALIDATION'"
)


def _set_kind_constraint(kinds: str) -> None:
    # SAFETY: drop-and-recreate the named CHECK constraint is NOT destructive
    # — no data loss. It only widens/narrows the allowed-VALUE set on the kind
    # column; no column, table, index, or row is dropped, and `IF EXISTS` makes
    # the drop idempotent. (The check_migration_safety lint requires this
    # `# SAFETY:` marker within 5 lines above a DROP CONSTRAINT; #484 landed
    # without it, red-barring the migration-safety gate on main.)
    op.execute("ALTER TABLE research_queue DROP CONSTRAINT IF EXISTS research_queue_kind_check")
    op.execute(
        "ALTER TABLE research_queue ADD CONSTRAINT research_queue_kind_check "
        f"CHECK (kind IN ({kinds}))"
    )


def upgrade() -> None:
    _set_kind_constraint(_ALL_KINDS)


def downgrade() -> None:
    # SAFETY: re-narrowing will fail if rows with the newer kinds exist; the
    # operator must clear them first. Acceptable for a downgrade path.
    _set_kind_constraint(_ORIGINAL_KINDS)
