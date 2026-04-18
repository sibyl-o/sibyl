"""Festina shadow portfolio — mechanical recommendation ledger.

Revision ID: 005
Revises: 004
Create Date: 2026-04-18

Shadow portfolio records what the Festina engine recommended at each run.
It is append-only and mechanical: every row is "at run R, ticker T had
verdict V with composite score C". Execution-alpha analysis compares the
shadow ledger to the operator's actual positions (held in
paper_trading_positions / brokerage statements).

Keeping equity tracking out of this schema is deliberate — it depends on
a price feed at the shadow "as_of" timestamp, which is a separate
concern. When that lands, add a companion table
`festina_shadow_equity(run_id, snapshot_at, equity_cents)` or reuse
existing paper_pnl_history machinery.
"""

from __future__ import annotations

from alembic import op

revision: str = "005"
down_revision: str | None = "004"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS festina_shadow_positions (
            run_id         BIGINT NOT NULL REFERENCES festina_runs(run_id) ON DELETE CASCADE,
            ticker         TEXT   NOT NULL,
            verdict        TEXT   NOT NULL CHECK (verdict IN ('HOLD','WATCH','TRIM','EXIT')),
            composite      DOUBLE PRECISION NOT NULL,
            acceleration   DOUBLE PRECISION NOT NULL,
            recorded_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (run_id, ticker)
        )
        """
    )
    # Ticker-primary index for "show me AAPL's verdict history across runs".
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_festina_shadow_positions_ticker
            ON festina_shadow_positions (ticker, run_id DESC)
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS festina_shadow_positions CASCADE")
