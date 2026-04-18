"""Festina composite-level IC backtest stats.

Revision ID: 006
Revises: 005
Create Date: 2026-04-18

Stores per-run composite Rank IC + cohort metrics so the operator can
trend the *combined* signal's predictive power over time. Each row
joins one festina_runs row to its T+horizon excess-return cohort.

Why a dedicated table (vs persisting on festina_runs JSONB):
- Ranged queries by run_at + IC threshold are common ("show me weeks
  the composite IC dropped below 0.05") — a real column beats JSON ops
- The IC depends on horizon_days + benchmark; both are recorded so a
  rerun under different parameters doesn't clobber the prior estimate
- Append-only by (run_id, horizon_days, benchmark) PK — multiple
  horizons per run are valid (90d for production, 30d/180d for ablation)
"""

from __future__ import annotations

from alembic import op

revision: str = "006"
down_revision: str | None = "005"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS festina_composite_stats (
            run_id          BIGINT NOT NULL REFERENCES festina_runs(run_id) ON DELETE CASCADE,
            run_at          TIMESTAMPTZ NOT NULL,
            horizon_days    INT NOT NULL,
            benchmark       TEXT NOT NULL,
            n_tickers       INT NOT NULL,
            rank_ic         DOUBLE PRECISION,
            mean_composite  DOUBLE PRECISION NOT NULL,
            mean_excess     DOUBLE PRECISION NOT NULL,
            hit_rate        DOUBLE PRECISION,
            recorded_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (run_id, horizon_days, benchmark)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_festina_composite_stats_run_at
            ON festina_composite_stats (run_at DESC, horizon_days)
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS festina_composite_stats CASCADE")
