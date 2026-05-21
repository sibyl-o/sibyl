"""Festina shadow-portfolio equity ledger — synthetic P&L for verdicts.

Revision ID: 022
Revises: 021
Create Date: 2026-05-21

Migration 005 explicitly deferred equity tracking on the Festina shadow
ledger, leaving `festina_shadow_positions` as a verdict-only record
(``verdict``, ``composite``, ``acceleration``). The portfolio audit
(2026-05-21) surfaced that this makes the "is Festina actually
profitable?" question unanswerable end-to-end — the IC trend lives in
``festina_composite_stats`` but no NAV does.

This migration adds the companion table called out by migration 005's
docstring: one row per (run, horizon, benchmark, snapshot) capturing the
synthetic shadow-portfolio NAV at T+horizon. The synthetic portfolio is
a $100k notional long-only book of the top-half composite weights at
``run_at``, with a short SPY hedge sized to long notional × beta. P&L is
marked at T+horizon using the same ``excess_forward_return`` helper the
IC backtest uses, so composite IC and shadow P&L share their math.

Append-only by PK (run_id, horizon_days, benchmark, snapshot_at) — a
single run may have multiple horizons + benchmarks, and any horizon may
be re-marked as more forward-return data arrives.
"""

from __future__ import annotations

from alembic import op

revision: str = "022"
down_revision: str | None = "021"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS festina_shadow_equity (
            run_id            BIGINT NOT NULL REFERENCES festina_runs(run_id) ON DELETE CASCADE,
            snapshot_at       TIMESTAMPTZ NOT NULL,
            horizon_days      INT NOT NULL,
            benchmark         TEXT NOT NULL,
            nav_cents         BIGINT NOT NULL,
            long_pnl_cents    BIGINT NOT NULL,
            excess_pnl_cents  BIGINT NOT NULL,
            n_positions       INT NOT NULL,
            recorded_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (run_id, horizon_days, benchmark, snapshot_at)
        )
        """
    )
    # Time-range queries dominate the dashboard read pattern: "show me
    # NAV @90d horizon over the last 90 days". A composite index on
    # (horizon_days, snapshot_at DESC) covers that without scanning the
    # whole table.
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_festina_shadow_equity_horizon_at
            ON festina_shadow_equity (horizon_days, snapshot_at DESC)
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS festina_shadow_equity CASCADE")
