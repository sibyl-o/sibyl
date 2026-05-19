"""Festina source-stats — add horizon_days column for partial-IC snapshots.

Revision ID: 017
Revises: 016
Create Date: 2026-05-10

Originally branched directly off 015 alongside 016, which created a
multi-head chain rejected by `alembic upgrade head`. Reparented onto
016 on 2026-05-17 as part of the merge-heads cleanup; the operations
in 016 (positions_ledger CHECK) and 017 (festina_source_stats columns)
touch disjoint tables, so order is immaterial for any deployed DB.

The original `festina_source_stats` (migration 007) keyed snapshots solely
on `source` because the methodology doc fixed the forward-return horizon
at 90 days. That bakes in a 90-day cold-start: until a `festina_runs`
cohort matures past the 90d cutoff, the table is empty (the cohort-mature
trigger refuses to fire) and the autofit refit reads only its priors.

Earliest `festina_runs` row is 2026-04-19, so the first 90d-horizon fire
is 2026-07-19 — 70+ more days of empty stats.

A 30d partial-IC snapshot, run alongside the authoritative 90d job, lets
the operator and the dashboard see *something* about source quality
during the cold-start window. Both rows live in the same table, keyed
by (source, horizon_days), so downstream consumers can pick the horizon
they want without a schema fork.

Schema change:
- DROP existing PRIMARY KEY (source).
- ADD horizon_days INT NOT NULL DEFAULT 90.
- ADD PRIMARY KEY (source, horizon_days).

The DEFAULT 90 backfills any pre-existing rows to the methodology
horizon (none on gmk as of 2026-05-10 — `SELECT count(*) FROM
festina_source_stats` returns 0 — so the migration is empty-table safe).
"""

from __future__ import annotations

from alembic import op

revision: str = "017"
down_revision: str | None = "016"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    # SAFETY: DROP + re-ADD PRIMARY KEY constraint to widen it from
    # (source) to (source, horizon_days). No row data is lost — only the
    # index identity changes. The transactional block + DEFAULT 90 on
    # horizon_days guarantee no NOT NULL violation during the swap.
    op.execute(
        "ALTER TABLE festina_source_stats DROP CONSTRAINT IF EXISTS festina_source_stats_pkey"
    )
    op.execute(
        "ALTER TABLE festina_source_stats "
        "ADD COLUMN IF NOT EXISTS horizon_days INT NOT NULL DEFAULT 90"
    )
    op.execute(
        "ALTER TABLE festina_source_stats "
        "ADD CONSTRAINT festina_source_stats_pkey PRIMARY KEY (source, horizon_days)"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE festina_source_stats DROP CONSTRAINT IF EXISTS festina_source_stats_pkey"
    )
    op.execute("ALTER TABLE festina_source_stats DROP COLUMN IF EXISTS horizon_days")
    op.execute(
        "ALTER TABLE festina_source_stats "
        "ADD CONSTRAINT festina_source_stats_pkey PRIMARY KEY (source)"
    )
