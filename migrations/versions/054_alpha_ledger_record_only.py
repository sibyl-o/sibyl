"""alpha_event_ledger.record_only — full-ladder forecast rows (P1b) not tied to a trade.

Revision ID: 054
Revises: 053
Create Date: 2026-07-14

P1b records a ledger row for EVERY bracket of a crypto scalar-bracket partition
(up to ~188), not only the ~8 traded near-money brackets, so the recorded
partition telescopes to Σp≈1 and clears the coherence firewall. The extra
(~180/event) rows are genuine model forecasts recorded at quantity=0 (no
position). ``record_only = TRUE`` marks them so forecast-skill readers include
them (they WANT the full partition) while count / PnL / execution views exclude
them (``... WHERE NOT record_only``). Additive + default FALSE, so every existing
and future traded row is unaffected.
"""

from __future__ import annotations

from alembic import op

revision: str = "054"
down_revision: str | None = "053"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute("SET lock_timeout = '10s'")
    op.execute(
        "ALTER TABLE alpha_event_ledger "
        "ADD COLUMN IF NOT EXISTS record_only BOOLEAN NOT NULL DEFAULT FALSE"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE alpha_event_ledger DROP COLUMN IF EXISTS record_only")
