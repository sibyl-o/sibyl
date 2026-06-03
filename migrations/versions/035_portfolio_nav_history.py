"""Add portfolio_nav_history table (unified NAV equity curve).

Revision ID: 035
Revises: 034
Create Date: 2026-06-02

The dashboard's headline NAV / Day-P&L and the Live-page equity curve were both
sourced from per-paper-book ``pnl_history`` snapshots. That misses all live-broker
capital (Public / Alpaca / Kalshi cash + marked positions in the ledger), and the
Live chart picked the *first* book it found — which happened to be a zero-fill book
pinned flat at $1,000, so the curve was a flat line.

This table is the persisted **total-portfolio** equity curve: one row per reconcile
cycle (every ~10 min, written by ``scripts/positions_reconcile.py``) capturing the
unified NAV = paper-book equity + live-broker cash + marked live position value.
With history persisted, the curve grows correctly over time and Day-P&L can be a
real now-minus-day-open delta across the *whole* book, not just paper.

Append-only time series (no UPSERT); ``ix_portfolio_nav_history_ts`` makes the
windowed reads the endpoint does cheap. Additive + isolated: no existing table or
writer is touched.
"""

from __future__ import annotations

from alembic import op

revision: str = "035"
down_revision: str | None = "034"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS portfolio_nav_history (
            id                    BIGSERIAL PRIMARY KEY,
            ts                    TIMESTAMPTZ NOT NULL DEFAULT now(),
            total_nav_cents       BIGINT NOT NULL,
            paper_equity_cents    BIGINT NOT NULL DEFAULT 0,
            live_cash_cents       BIGINT NOT NULL DEFAULT 0,
            live_value_cents      BIGINT NOT NULL DEFAULT 0,
            live_unrealized_cents BIGINT NOT NULL DEFAULT 0,
            realized_pnl_cents    BIGINT NOT NULL DEFAULT 0,
            breakdown             JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at            TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_portfolio_nav_history_ts ON portfolio_nav_history (ts DESC)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS portfolio_nav_history")
