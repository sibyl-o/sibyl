"""Add 'public' to positions_ledger.broker CHECK constraint.

Revision ID: 030
Revises: 029
Create Date: 2026-06-01

The dashboard money-truth audit (2026-06-01, C2) found Public.com — the
brokerage CLAUDE.md calls "primary" — had no reconciler, so its live positions
could never enter the unified ledger. Adding ``PublicReconciler`` (account
``live:public``, broker ``public``) requires the broker allowlist to accept
``'public'``; migration 014/016 declared it without that value.

Same DROP + re-ADD pattern as migration 016 (adding a value is a no-op scan for
existing rows; PostgreSQL CHECK constraints can't be altered in place).

PRE-FLIGHT (operator, on a populated DB): the following should return 0 —
    SELECT count(*) FROM positions_ledger
    WHERE broker NOT IN
        ('alpaca','kalshi','polymarket','kraken','bybit','paper','ibkr');
"""

from __future__ import annotations

from alembic import op

revision: str = "030"
down_revision: str | None = "029"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_CONSTRAINT = "positions_ledger_broker_check"


def upgrade() -> None:
    # SAFETY: DROP + re-ADD CHECK is the only way to widen the broker allowlist
    # in PostgreSQL. No data loss — CHECK constraints carry no data; only the
    # predicate changes (adds 'public').
    op.execute(f"ALTER TABLE positions_ledger DROP CONSTRAINT IF EXISTS {_CONSTRAINT}")
    op.execute(
        f"""
        ALTER TABLE positions_ledger
        ADD CONSTRAINT {_CONSTRAINT}
        CHECK (broker IN
            ('alpaca','kalshi','polymarket','kraken','bybit','paper','ibkr','public'))
        """
    )


def downgrade() -> None:
    op.execute(f"ALTER TABLE positions_ledger DROP CONSTRAINT IF EXISTS {_CONSTRAINT}")
    op.execute(
        f"""
        ALTER TABLE positions_ledger
        ADD CONSTRAINT {_CONSTRAINT}
        CHECK (broker IN
            ('alpaca','kalshi','polymarket','kraken','bybit','paper','ibkr'))
        """
    )
