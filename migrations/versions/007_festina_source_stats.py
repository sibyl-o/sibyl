"""Festina per-source autofit stats — quarterly refit history.

Revision ID: 007
Revises: 006
Create Date: 2026-04-18

Stores the output of `FestinaSourcePerformanceTracker.stats()` so the
quarterly autofit cron has accumulated history to read instead of
re-walking every prior festina_runs row on each refit.

Snapshot semantics: each refit replaces the prior row for a given
`source`. We keep `refit_at` + `refit_run_id` so an operator can see
when the snapshot was taken without joining a separate audit table.
For per-refit history (charting how mean_ic evolves), use the
`festina_runs` table — every refit invocation lands a row there with
the autofit weights in `notes`.

Schema notes:
- `source` is the PK because we always overwrite per source. A
  multi-version snapshot (e.g. "v7-only" vs "v7+v8c") would need a
  composite PK with a `refit_label` field; not needed yet.
- `mean_ic` and `std_ic` are nullable: a source with insufficient
  observations to produce IC stats (n_periods < 2) emits NULLs.
- `ic_ir` is the autofit-relevant aggregate (mean / std), clipped to
  ≥ 0 in the SourceStats writer. Stored as-written, so re-clipping at
  read time is a no-op.
"""

from __future__ import annotations

from alembic import op

revision: str = "007"
down_revision: str | None = "006"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS festina_source_stats (
            source           TEXT PRIMARY KEY,
            n_observations   INT  NOT NULL,
            n_periods        INT  NOT NULL,
            mean_ic          DOUBLE PRECISION,
            std_ic           DOUBLE PRECISION,
            ic_ir            DOUBLE PRECISION NOT NULL,
            refit_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
            refit_run_id     BIGINT REFERENCES festina_runs(run_id) ON DELETE SET NULL
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_festina_source_stats_refit_at
            ON festina_source_stats (refit_at DESC)
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS festina_source_stats CASCADE")
