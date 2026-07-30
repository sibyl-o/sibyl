"""incidents.close_reason += 'ttl_expired' — distinguish giving-up from recovery.

The TTL close sweep (`run_ttl_close_sweep`, #1544) retires an active incident that
has not re-fired within its window. It had to reuse `auto_resolved` because the
original CHECK constraint (migration 056) allowed only
{auto_resolved, operator_resolved, superseded} — so the DB could not tell
"we OBSERVED the condition recover" from "we stopped hearing anything and gave up
waiting". Every panel leg flagged the conflation: it poisons MTTR/postmortem
queries and specifically masks the blind spot the TTL sweep exists to bound (a
still-broken thing whose alert simply went quiet).

Postgres cannot ALTER a CHECK in place, so the constraint is dropped and rebuilt
with the added value. All pre-existing values are preserved — omitting one would
make historical rows violate the new constraint.

Chained off 058 (P1c.1's pending_escalation), not 057: two migrations sharing a
down_revision give alembic multiple heads.
"""

from __future__ import annotations

from alembic import op

revision: str = "059"
down_revision: str | None = "058"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

# The constraint is unnamed in 056, so Postgres auto-named it
# `<table>_<column>_check`. DROP ... IF EXISTS keeps this idempotent and safe on a
# box where the constraint was already rebuilt by hand.
_CONSTRAINT = "incidents_close_reason_check"


def upgrade() -> None:
    op.execute("SET lock_timeout = '10s'")
    op.execute(f"ALTER TABLE incidents DROP CONSTRAINT IF EXISTS {_CONSTRAINT}")
    op.execute(
        f"ALTER TABLE incidents ADD CONSTRAINT {_CONSTRAINT} "
        "CHECK (close_reason IN ("
        "'auto_resolved', 'operator_resolved', 'superseded', 'ttl_expired'"
        "))"
    )


def downgrade() -> None:
    # Rows already stamped 'ttl_expired' would violate the narrower constraint, so
    # fold them back to the value they previously shared before re-adding it.
    op.execute("SET lock_timeout = '10s'")
    op.execute(f"ALTER TABLE incidents DROP CONSTRAINT IF EXISTS {_CONSTRAINT}")
    op.execute(
        "UPDATE incidents SET close_reason = 'auto_resolved' WHERE close_reason = 'ttl_expired'"
    )
    op.execute(
        f"ALTER TABLE incidents ADD CONSTRAINT {_CONSTRAINT} "
        "CHECK (close_reason IN ("
        "'auto_resolved', 'operator_resolved', 'superseded'"
        "))"
    )
