"""Add 'ibkr' to positions_ledger.broker CHECK constraint.

Revision ID: 016
Revises: 015
Create Date: 2026-05-10

Migration 014 declared ``CHECK (broker IN ('alpaca','kalshi','polymarket',
'kraken','bybit','paper'))``. This migration extends that allowlist with
``'ibkr'`` so the IBKR reconciler (Stream 5 of the post-weekend-sprint
closeout) can write rows.

PostgreSQL CHECK constraints can't be altered in place — the standard
pattern is DROP + ADD with the new predicate. The new constraint is
``NOT VALID``-validated as part of ``ADD`` (PG default), which means the
table is briefly scanned to confirm every existing row satisfies the new
predicate. Since we are *adding* an allowed value (not removing one),
that scan is a no-op for any existing rows.

PRE-FLIGHT SAFETY CHECK — the operator MUST verify before running this
migration on a populated database:

    BEGIN;
    SELECT count(*) FROM positions_ledger
    WHERE broker NOT IN ('alpaca','kalshi','polymarket','kraken','bybit','paper');
    COMMIT;

Should return ``0``. If it doesn't, some prior writer slipped past the
ledger's Python-side ``VALID_BROKERS`` guard and the new constraint will
fail to create. Investigate before applying.
"""

from __future__ import annotations

from alembic import op

revision: str = "016"
down_revision: str | None = "015"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


# The CHECK constraint created by migration 014 was unnamed (auto-generated
# by PostgreSQL as ``positions_ledger_broker_check``). We DROP that name
# and re-ADD with an explicit name so future migrations can target it
# without guesswork.
_OLD_CONSTRAINT = "positions_ledger_broker_check"
_NEW_CONSTRAINT = "positions_ledger_broker_check"


def upgrade() -> None:
    # SAFETY: DROP + re-ADD CHECK constraint is the only way to widen the
    # broker allowlist in PostgreSQL. No data loss — CHECK constraints
    # don't carry data; only the predicate changes (adds 'ibkr').
    op.execute(f"ALTER TABLE positions_ledger DROP CONSTRAINT IF EXISTS {_OLD_CONSTRAINT}")
    op.execute(
        f"""
        ALTER TABLE positions_ledger
        ADD CONSTRAINT {_NEW_CONSTRAINT}
        CHECK (broker IN ('alpaca','kalshi','polymarket','kraken','bybit','paper','ibkr'))
        """
    )


def downgrade() -> None:
    op.execute(f"ALTER TABLE positions_ledger DROP CONSTRAINT IF EXISTS {_NEW_CONSTRAINT}")
    op.execute(
        f"""
        ALTER TABLE positions_ledger
        ADD CONSTRAINT {_OLD_CONSTRAINT}
        CHECK (broker IN ('alpaca','kalshi','polymarket','kraken','bybit','paper'))
        """
    )
