"""Widen model_registry.status CHECK to include ``paper_active``.

Revision ID: 055
Revises: 054
Create Date: 2026-07-17

WS1 (ADR-021/023 actuation) adds ``paper_active`` to
``sibyl.models.registry.VALID_STATUSES`` — the PAPER-ONLY tier strictly BELOW
``production`` that a self-proven ``shadow_production`` candidate auto-advances
into (invisible to ``get_production``, the sole LIVE reader). Migration 031
pinned the CHECK constraint to the then-current VALID_STATUSES; on the PG
backend (ADR-011 SoT) ``ModelRegistry.promote(..., "paper_active")`` would raise
a ``CheckViolation`` without this widening. Schema and enum stay in lockstep —
the same drift 031 was created to prevent.

Not destructive: only widens the allowed-value set on the status column.
"""

from __future__ import annotations

from alembic import op

revision: str = "055"
down_revision: str | None = "054"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

# Keep in sync with sibyl.models.registry.VALID_STATUSES.
_ALL_STATUSES = (
    "'production', 'shadow_production', 'paper_active', 'candidate', "
    "'staging', 'deprecated', 'experimental', 'failed'"
)
# The pre-055 set (migration 031's _ALL_STATUSES) — the downgrade target.
_PRE_055_STATUSES = (
    "'production', 'shadow_production', 'candidate', 'staging', "
    "'deprecated', 'experimental', 'failed'"
)


def _set_status_constraint(statuses: str) -> None:
    # SAFETY: Drop-and-recreate the named CHECK constraint. Not destructive (no data
    #         loss): it only widens/narrows the allowed-value set on the status column.
    op.execute("ALTER TABLE model_registry DROP CONSTRAINT IF EXISTS model_registry_status_check")
    op.execute(
        "ALTER TABLE model_registry ADD CONSTRAINT model_registry_status_check "
        f"CHECK (status IN ({statuses}))"
    )


def upgrade() -> None:
    _set_status_constraint(_ALL_STATUSES)


def downgrade() -> None:
    # SAFETY: re-narrowing the CHECK would ABORT if any rows still hold
    # status='paper_active' — and since _set_status_constraint drops the old
    # constraint first, a failed re-add could leave the table unconstrained.
    # So remap any paper_active rows to 'deprecated' (a terminal, pre-055 status
    # with no one-per-domain concern) BEFORE swapping the constraint. Idempotent:
    # a no-op when no such rows exist.
    op.execute("UPDATE model_registry SET status = 'deprecated' WHERE status = 'paper_active'")
    _set_status_constraint(_PRE_055_STATUSES)
