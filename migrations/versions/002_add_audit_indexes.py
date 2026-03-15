"""Add audit indexes for standings, rosters, and skater lookups.

Revision ID: 002
Revises: 001
Create Date: 2026-03-15

Indexes identified during code audit to speed up common query patterns:
- mlb_standings(season, league) — league-filtered standings queries
- mlb_rosters(position) — position-based roster filtering
- nhl_skater_stats(team, season) — team-first skater lookups
- nhl_rosters(position) — position-based roster filtering
"""
from __future__ import annotations

from alembic import op

revision: str = "002"
down_revision: str | None = "001"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_mlb_standings_season_league "
        "ON mlb_standings(season, league)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_mlb_rosters_position "
        "ON mlb_rosters(position)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_nhl_skater_team_season "
        "ON nhl_skater_stats(team, season)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_nhl_rosters_position "
        "ON nhl_rosters(position)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_nhl_rosters_position")
    op.execute("DROP INDEX IF EXISTS idx_nhl_skater_team_season")
    op.execute("DROP INDEX IF EXISTS idx_mlb_rosters_position")
    op.execute("DROP INDEX IF EXISTS idx_mlb_standings_season_league")
