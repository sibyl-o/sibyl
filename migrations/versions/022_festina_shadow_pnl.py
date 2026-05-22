"""Festina shadow P&L tracker.

Revision ID: 022
Revises: 021
Create Date: 2026-05-21

Per the 2026-05-21 paper-trading audit (Phase 3 / Gap G4, G8): Festina
records verdicts + composite scores in ``festina_shadow_positions`` but
nothing joins those to realized returns. ``CompositeICRow``
(``backtesting/festina_ic_backtest.py``) computes rank-IC of the
composite against forward returns, but rank-IC ≠ dollar P&L; you can
have positive IC and a flat hypothetical equity curve, or vice-versa.

This migration introduces ``festina_shadow_pnl``: one row per (run,
ticker, cohort, horizon). The ``cohort`` column lets the same table
hold both the Festina composite's hypothetical P&L (cohort =
``festina_composite``) and an apples-to-apples baseline cohort
(cohort = ``equities_v7_baseline``) so the operator can answer
"does the overlay add alpha?" directly.

Schema notes
------------
- ``entry_price_cents`` is the close on ``entry_date``; pulled from
  ``EquityDataStore.load_prices()`` by the seeding pass.
- ``exit_price_cents`` + ``excess_return_pct`` + ``hypothetical_pnl_cents``
  fill in at maturity by the ``sibyl festina mature`` CLI (Phase 3, daily
  timer). ``matured`` flips to TRUE in the same UPDATE.
- ``hypothetical_pnl_cents`` assumes equal-weight by verdict bucket
  (HOLD/WATCH = +1, TRIM = -0.25, EXIT = -1) — the bucket weights are
  encoded in the Python writer, not the schema, so policy changes don't
  require a migration.
- Primary key is ``(run_id, ticker, cohort, horizon_days)`` so the
  same ticker can have a Festina row AND a baseline row at multiple
  horizons within one run without collision.
- Foreign key to ``festina_runs.run_id`` keeps the rollup tight to the
  upstream weekly cadence.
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
        CREATE TABLE IF NOT EXISTS festina_shadow_pnl (
            run_id                BIGINT      NOT NULL,
            ticker                TEXT        NOT NULL,
            cohort                TEXT        NOT NULL,
            horizon_days          INT         NOT NULL,
            entry_date            DATE        NOT NULL,
            entry_price_cents     BIGINT,
            exit_price_cents      BIGINT,
            benchmark_return_pct  NUMERIC(12, 6),
            excess_return_pct     NUMERIC(12, 6),
            hypothetical_pnl_cents BIGINT,
            verdict               TEXT,
            composite             NUMERIC(12, 6),
            matured               BOOLEAN     NOT NULL DEFAULT FALSE,
            created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (run_id, ticker, cohort, horizon_days)
        )
        """
    )
    # Foreign key declared separately so the migration tolerates an
    # environment where the FK target is missing during partial setup.
    op.execute(
        """
        ALTER TABLE festina_shadow_pnl
        ADD CONSTRAINT festina_shadow_pnl_run_id_fkey
        FOREIGN KEY (run_id) REFERENCES festina_runs(run_id) ON DELETE CASCADE
        """
    )
    # Hot path for the maturity sweep — find rows whose entry_date +
    # horizon_days has passed AND matured = FALSE. The partial index
    # keeps the size proportional to "still maturing" rather than the
    # full history.
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS festina_shadow_pnl_pending_idx
        ON festina_shadow_pnl (entry_date, horizon_days)
        WHERE matured = FALSE
        """
    )
    # Read path for the /api/festina/pnl endpoint — filter by cohort +
    # horizon, sorted by entry_date desc.
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS festina_shadow_pnl_cohort_horizon_idx
        ON festina_shadow_pnl (cohort, horizon_days, entry_date DESC)
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS festina_shadow_pnl CASCADE")
