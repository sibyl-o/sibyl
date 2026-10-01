"""venue_determination.venue_settlement_value — what the venue paid a YES contract.

Revision ID: 073
Revises: 072
Create Date: 2026-10-01

WHY (#2393)
-----------
Kalshi's weather market text allows a "last fair price" settle: if the source has no
data by expiration, the market settles at a price, not yes/no. It fired once,
KXHIGHMIA-26APR11: two cells ``result='scalar'``, ``settlement_value_dollars`` ``'0.9900'``
and ``'0.0100'``. Until this column the capture kept ``result`` and ``expiration_value``
(which is ``''`` for those cells), so the price the venue paid existed nowhere in our
store. A held position on such a cell could not be booked at the venue's value, and was
left open.

WHAT THIS COLUMN IS
-------------------
``settlement_value_dollars`` as Kalshi's market endpoint sends it, verbatim TEXT, for
070's reason: parsing is interpretation, and this table holds the venue's bytes. The
reader (``determination_store.settlement_value_cents``) parses it to whole cents, exactly
or not at all. NULL means the key was absent, the fetch failed, or the value arrived
non-string; a row captured before 073 keeps NULL forever (the append-only trigger refuses
UPDATE), and a NULL is never a payout: such a scalar capture stays unreadable.

ADDITIVE ONLY
-------------
One nullable column with no default: a catalog-only change in PostgreSQL 11+, no table
rewrite, no row touched. 069's append-only trigger fires ``BEFORE UPDATE OR DELETE``,
which ``ADD COLUMN`` is not. Code that predates 073 never names the column, so applying
073 before the code deploys is safe (tau's deploy order, 2026-10-01: migration first).
"""

from __future__ import annotations

from alembic import op

revision: str = "073"
down_revision: str | None = "072"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute("SET lock_timeout = '10s'")
    op.execute(
        """
        ALTER TABLE venue_determination
            ADD COLUMN IF NOT EXISTS venue_settlement_value TEXT
        """
    )


def downgrade() -> None:
    # SAFETY: the column is introduced by THIS migration. Downgrading loses the payout of
    #         every capture made while 073 was applied, unrecoverably (the append-only
    #         trigger refuses UPDATE, and a settled market is never re-offered), and code
    #         that INSERTs the column must not be running. Downgrade only a database whose
    #         captures you are willing to lose, after rolling the code back.
    op.execute("ALTER TABLE venue_determination DROP COLUMN IF EXISTS venue_settlement_value")
