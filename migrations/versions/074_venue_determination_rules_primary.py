"""venue_determination.venue_rules_primary — the settlement station and source the venue names.

Revision ID: 074
Revises: 073
Create Date: 2026-10-01

WHY (#2397, R4 B9)
------------------
Between events 26AUG13 and 26AUG14 every Kalshi daily-temperature series stopped settling
on the NWS climate report and started settling on "The Weather Company" at a named
climate station. The label path did not care (the verdict is copied from the venue), but
the SUBSTITUTION was invisible: nothing we capture per market said where it settles. Each
market's ``rules_primary`` says it ("recorded at Chicago (CLIMDW) ... according to The
Weather Company"), on the same ``{"market": ...}`` body the capture already decodes, live
and archive alike. This column keeps it with every capture, so a station or source a
market names is on the record next to its verdict, and a mid-life edit of one market's
text is visible as two values for one ticker (the API shows only the current text).

WHAT THIS COLUMN IS
-------------------
``rules_primary`` as Kalshi's market endpoint sends it, verbatim TEXT, for 070's reason:
parsing is interpretation, and this table holds the venue's bytes. The reader is the
``venue_rules_captured`` doctor probe (``doctor/probes/venue_rules.py``). NULL means the
key was absent, the fetch failed, or the value arrived non-string; a row captured before
074 keeps NULL forever (the append-only trigger refuses UPDATE). Not ``rules_secondary``
and not ``settlement_sources`` (tau's ruling, 2026-10-01: the latter is a series field,
which the network ``venue_rules`` probe compares daily).

ADDITIVE ONLY
-------------
One nullable column with no default: a catalog-only change in PostgreSQL 11+, no table
rewrite, no row touched. 069's append-only trigger fires ``BEFORE UPDATE OR DELETE``,
which ``ADD COLUMN`` is not. Code that predates 074 never names the column, so applying
074 before the code deploys is safe; code that INSERTs it fails every capture INSERT on a
database without it, so the migration goes first (tau applies it on gmk).
"""

from __future__ import annotations

from alembic import op

revision: str = "074"
down_revision: str | None = "073"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute("SET lock_timeout = '10s'")
    op.execute(
        """
        ALTER TABLE venue_determination
            ADD COLUMN IF NOT EXISTS venue_rules_primary TEXT
        """
    )


def downgrade() -> None:
    # SAFETY: the column is introduced by THIS migration. Downgrading loses the rules text
    #         of every capture made while 074 was applied, unrecoverably (the append-only
    #         trigger refuses UPDATE, and the venue serves only a market's CURRENT text),
    #         and code that INSERTs the column must not be running. Downgrade only a
    #         database whose captures you are willing to lose, after rolling the code back.
    op.execute("ALTER TABLE venue_determination DROP COLUMN IF EXISTS venue_rules_primary")
