"""Add mark_cents to positions_ledger (ADR-013 / dashboard audit C1).

Revision ID: 029
Revises: 028
Create Date: 2026-06-01

The dashboard money-truth audit (2026-06-01) found the unified ``positions_ledger``
carries cost basis only — ``local_basis_cents = avg_entry × qty`` — and no current
mark. So every positions surface answered "what they *cost*", never "what they're
*worth*": a 5¢ Kalshi contract now worth 95¢ rendered as 5¢.

This adds two nullable columns:

* ``mark_cents``  — the current per-unit mark (mid) in cents, fetched by the
  reconciler. NULL = not yet marked (the reconciler couldn't get a price, or the
  book has no live-mark source). Per-unit (not total) so it mirrors a price, and
  the read path computes ``market_value = mark_cents × local_qty``.
* ``mark_ts``     — when the mark was fetched, so the dashboard can age it.

Nullable + additive: existing rows/writers are byte-identically unaffected until a
reconciler starts supplying a mark. No authority change.
"""

from __future__ import annotations

from alembic import op

revision: str = "029"
down_revision: str | None = "028"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE positions_ledger
            ADD COLUMN IF NOT EXISTS mark_cents BIGINT,
            ADD COLUMN IF NOT EXISTS mark_ts    TIMESTAMPTZ
        """
    )


def downgrade() -> None:
    # SAFETY: dropping two additive, nullable, display-only columns that no
    # authority path reads (market value is derived for the dashboard only).
    # Inside downgrade(), which is exempt from the destructive-migration lint.
    op.execute(
        """
        ALTER TABLE positions_ledger
            DROP COLUMN IF EXISTS mark_cents,
            DROP COLUMN IF EXISTS mark_ts
        """
    )
