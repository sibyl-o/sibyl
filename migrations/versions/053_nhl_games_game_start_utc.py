"""nhl_games.game_start_utc — persist scheduled puck drop for the game-start guard.

Revision ID: 053
Revises: 052
Create Date: 2026-07-14

The producer-side game-start guard (the alpha_event_ledger lookahead-contamination
fix, extended MLB→NFL→NHL) drops a sports prediction whose decision time is at/after
the game's scheduled start. MLB parses that from the ticker and NFL reads
``games.kickoff``, but NHL had no persisted start time — ``nhl_games`` was date-only,
so NHL couldn't be guarded. The NHL API's ``/v1/score`` response already carries
``startTimeUTC`` (a full UTC instant, often the day AFTER the ET gameDate for late
games); the fetcher now extracts it and ingestion writes it here.

Additive + nullable, so existing rows read NULL until the next schedule ingest
re-populates them (the guard treats a NULL/absent start as a transient miss for an
upcoming game, so it simply re-resolves once the row lands — nothing is dropped in
error). No table rewrite on pg16 (a nullable ADD COLUMN is metadata-only).
"""

from __future__ import annotations

from alembic import op

revision: str = "053"
down_revision: str | None = "052"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    # Nullable ADD COLUMN is metadata-only on pg11+ (prod is TimescaleDB pg16) — no
    # rewrite, brief lock. lock_timeout avoids queueing behind a long read.
    op.execute("SET lock_timeout = '10s'")
    op.execute("ALTER TABLE nhl_games ADD COLUMN IF NOT EXISTS game_start_utc TIMESTAMPTZ")


def downgrade() -> None:
    op.execute("ALTER TABLE nhl_games DROP COLUMN IF EXISTS game_start_utc")
