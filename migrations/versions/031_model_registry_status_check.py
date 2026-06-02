"""Widen model_registry.status CHECK to match VALID_STATUSES.

Revision ID: 031
Revises: 030
Create Date: 2026-06-01

(Renumbered 029 → 031 after a parallel-merge race put two revision-029
migrations on main — 029_positions_ledger_mark landed alongside this one.
Re-chained onto 030 to linearize the history.)

The ``model_registry.status`` CHECK created in 003 listed only four statuses
(production / staging / deprecated / experimental). Three more were later added
to ``sibyl.models.registry.VALID_STATUSES`` without a matching DB migration:

* ``shadow_production`` — the 4-week shadow-soak slot (ADR-005 §3, ADR-004 §7).
* ``candidate``         — autopilot's auto-promotion step before the soak.
* ``failed``            — training crashed / metrics catastrophically bad
                          (entry retained per ``models/CLEANUP_POLICY.md``).

On the JSON backend these wrote fine (the file has no DB constraint). But
**ADR-011 Phase 1** makes PostgreSQL the registry source of truth, and
``ModelRegistry`` pg ``register()`` / ``promote()`` would raise a
``CheckViolation`` for any of these three — breaking the v8c shadow soak and
the autopilot candidate flow the moment ``SIBYL_REGISTRY_BACKEND=pg`` is set.
This migration widens the constraint to match the application's VALID_STATUSES
exactly.
"""

from __future__ import annotations

from alembic import op

revision: str = "031"
down_revision: str | None = "030"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

# Keep in sync with sibyl.models.registry.VALID_STATUSES.
_ALL_STATUSES = (
    "'production', 'shadow_production', 'candidate', 'staging', "
    "'deprecated', 'experimental', 'failed'"
)
_ORIGINAL_STATUSES = "'production', 'staging', 'deprecated', 'experimental'"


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
    # SAFETY: re-narrowing will fail if rows with the newer statuses exist; the
    # operator must clear/relabel them first. Acceptable for a downgrade path.
    _set_status_constraint(_ORIGINAL_STATUSES)
