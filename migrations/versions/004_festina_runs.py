"""Festina runs table for run-stored pattern (ADR-002).

Revision ID: 004
Revises: 003
Create Date: 2026-04-18

Creates `festina_runs` for the run-stored pattern required by ADR-002:
every invocation of the weekly Festina job writes a full artifact
(inputs, composite scores, recommendations, operator overrides) so that
the decision trail is durable and replayable. The `scores` JSONB column
holds the per-ticker output of `ConvictionScore.to_dict()` keyed by
ticker symbol; `briefing_md` holds the human-readable briefing as
rendered by the CLI.
"""

from __future__ import annotations

from alembic import op

revision: str = "004"
down_revision: str | None = "003"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS festina_runs (
            run_id              BIGSERIAL PRIMARY KEY,
            run_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
            config_hash         TEXT NOT NULL,
            n_tickers           INTEGER NOT NULL,
            n_sources           INTEGER NOT NULL,
            scores              JSONB NOT NULL DEFAULT '{}'::jsonb,
            briefing_md         TEXT,
            operator_override   JSONB NOT NULL DEFAULT '{}'::jsonb,
            notes               TEXT
        )
        """
    )

    # Most common query: latest run for briefing/gate/rebuild. Index on run_at DESC
    # so `ORDER BY run_at DESC LIMIT 1` is O(1).
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_festina_runs_run_at
            ON festina_runs (run_at DESC)
        """
    )

    # Config-diff query: find runs with a specific config hash (for A/B comparison
    # when weights change).
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_festina_runs_config_hash
            ON festina_runs (config_hash)
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS festina_runs CASCADE")
