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
    # Postgres cannot ALTER a CHECK in place, so widening the allowed
    # close_reason set requires drop-then-re-add. The rebuild below is a strict
    # SUPERSET of the original values, so no existing row can become invalid, and
    # the table is unconstrained only between these two statements in one txn.
    op.execute("SET lock_timeout = '10s'")
    # SAFETY: no rows or columns lost — the CHECK is rebuilt as a superset below.
    op.execute(f"ALTER TABLE incidents DROP CONSTRAINT IF EXISTS {_CONSTRAINT}")
    op.execute(
        f"ALTER TABLE incidents ADD CONSTRAINT {_CONSTRAINT} "
        "CHECK (close_reason IN ("
        "'auto_resolved', 'operator_resolved', 'superseded', 'ttl_expired'"
        "))"
    )


def downgrade() -> None:
    # This direction IS lossy, intentionally: a narrowed CHECK cannot coexist with
    # rows holding the removed value, so the UPDATE below folds every
    # `ttl_expired` row back to `auto_resolved` — the exact value those closes
    # carried before this migration existed. The TTL-expiry-vs-observed-recovery
    # distinction is lost for those rows: the unavoidable cost of reverting the
    # widened enum, and why the fold MUST precede the re-add (see ordering test).
    op.execute("SET lock_timeout = '10s'")
    # SAFETY: intentional, reversible-in-kind data loss — see the note above.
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
