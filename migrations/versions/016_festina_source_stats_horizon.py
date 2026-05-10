"""Festina source stats — add horizon_days dimension.

Revision ID: 016
Revises: 015
Create Date: 2026-05-10

The original `festina_source_stats` (migration 007) had a PK on
`source` alone, implicitly assuming a single forward-return horizon
(90 days, hard-coded in the FestinaSourcePerformanceTracker writer).
This version adds an explicit `horizon_days` column (default 90 for
backward compat) and lifts the PK to `(source, horizon_days)` so we
can run two parallel autofit jobs:

  * authoritative 90d cohort backfill (existing
    sibyl-festina-cohort-backfill timer; only fires when a run is
    >=90d old)
  * partial 30d backfill (new, lands later this slice) for early
    observability while the 90d cohort matures

Pre-bump readers (e.g. dashboard tile that joins source stats by
source name only) keep working because the column has DEFAULT 90 —
existing rows backfill to horizon_days=90 transparently.

Critical: festina_source_stats was 0 rows in production (per the
2026-05-10 v7-validation-status doc §4) so the PK change has no
data to migrate. We still write the migration as ALTER rather than
DROP/CREATE to preserve any locally-populated rows on dev DBs.
"""

from __future__ import annotations

from alembic import op

revision: str = "016"
down_revision: str | None = "015"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    # Add the column first (NOT NULL DEFAULT 90 backfills any existing rows).
    op.execute(
        """
        ALTER TABLE festina_source_stats
            ADD COLUMN IF NOT EXISTS horizon_days INT NOT NULL DEFAULT 90
        """
    )
    # Lift the PK from (source) to (source, horizon_days).
    # Wrapped in a DO block so the migration is idempotent — re-running
    # against a DB that already has the new PK (e.g. partial-failure
    # rerun) doesn't error.
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM   pg_constraint
                WHERE  conname = 'festina_source_stats_pkey'
                AND    pg_get_constraintdef(oid) NOT LIKE '%horizon_days%'
            ) THEN
                ALTER TABLE festina_source_stats
                    DROP CONSTRAINT festina_source_stats_pkey;
                ALTER TABLE festina_source_stats
                    ADD CONSTRAINT festina_source_stats_pkey
                    PRIMARY KEY (source, horizon_days);
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM   pg_constraint
                WHERE  conname = 'festina_source_stats_pkey'
                AND    pg_get_constraintdef(oid) LIKE '%horizon_days%'
            ) THEN
                ALTER TABLE festina_source_stats
                    DROP CONSTRAINT festina_source_stats_pkey;
                ALTER TABLE festina_source_stats
                    ADD CONSTRAINT festina_source_stats_pkey PRIMARY KEY (source);
            END IF;
        END $$;
        """
    )
    op.execute(
        """
        ALTER TABLE festina_source_stats DROP COLUMN IF EXISTS horizon_days
        """
    )
