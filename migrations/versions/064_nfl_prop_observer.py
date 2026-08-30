"""nfl_prop_observer — Phase-0 record-only tables for Kalshi NFL player props.

Revision ID: 064
Revises: 063
Create Date: 2026-08-30

Spec: docs/superpowers/specs/2026-08-29-nfl-player-props-design.md §3.1 (P0-3,
P0-4, P0-5, P0-7b). Props are ladders of independent binary `greater` rungs;
one row per (capture time, rung, source). `source` = 'live' (hourly timer) or
'candlestick' (window backfill, one row per hourly candle close). Sizes are
contracts (Kalshi *_size_fp), prices are integer cents. Nothing here is read
by any trading path.

Changelog (this revision has NOT shipped, so it is edited in place):
- 2026-08-30 (Ruling 31): added `observed_at` — the REAL instant the quote was
  read. `captured_at` is an hour-truncated BUCKET (the PK's idempotency key), so
  a quote read at 15:07:30 is stamped 15:00:00 and would pass a `<= 15:00`
  anchor cutoff, i.e. the scorer could read a price from 7 minutes AFTER the
  T-2h anchor of every :00/:05 kickoff. The scorer's anchor now filters on
  `observed_at`; the bucket keeps its idempotency job. For candlestick rows the
  two are equal (the candle close IS the observation instant).
"""

from __future__ import annotations

from alembic import op

revision: str = "064"
down_revision: str | None = "063"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS nfl_prop_ladder_snapshots (
            captured_at     TIMESTAMPTZ NOT NULL,   -- hour-truncated BUCKET (PK/idempotency)
            observed_at     TIMESTAMPTZ NOT NULL,   -- the real instant the quote was read
            ticker          TEXT NOT NULL,
            event_ticker    TEXT NOT NULL,
            series          TEXT NOT NULL,
            stat            TEXT NOT NULL,
            player_key      TEXT NOT NULL,
            gsis_id         TEXT,
            game_key        TEXT NOT NULL,
            floor_strike    DOUBLE PRECISION NOT NULL,
            yes_bid         INTEGER NOT NULL,
            yes_ask         INTEGER NOT NULL,
            yes_bid_size    INTEGER NOT NULL DEFAULT 0,
            yes_ask_size    INTEGER NOT NULL DEFAULT 0,
            last_price      INTEGER NOT NULL DEFAULT 0,
            volume          INTEGER NOT NULL DEFAULT 0,
            open_interest   INTEGER NOT NULL DEFAULT 0,
            status          TEXT NOT NULL,
            source          TEXT NOT NULL CHECK (source IN ('live', 'candlestick')),
            PRIMARY KEY (captured_at, ticker, source)
        );
        -- Belt for a dev database that ran this revision before observed_at existed
        -- (2026-08-30, unshipped): CREATE TABLE IF NOT EXISTS would skip silently and
        -- the missing column would only surface on the first write_snapshots. No-op on
        -- a fresh apply. FOUR steps, not one (panel pass 2): `ADD COLUMN ... NOT NULL
        -- DEFAULT NOW()` would stamp every PRE-EXISTING row with the ALTER instant, and
        -- the scorer's `observed_at <= cutoff` filter would then silently exclude all
        -- of them from every past-kickoff anchor — a quietly short ladder, not a loud
        -- failure. Backfill with captured_at (the row's own hour bucket, <= the true
        -- observation), then forbid NULLs, then drop the default so a writer that
        -- forgets the column fails loudly (store.py refuses naive datetimes anyway).
        ALTER TABLE nfl_prop_ladder_snapshots
            ADD COLUMN IF NOT EXISTS observed_at TIMESTAMPTZ;
        UPDATE nfl_prop_ladder_snapshots SET observed_at = captured_at
            WHERE observed_at IS NULL;
        ALTER TABLE nfl_prop_ladder_snapshots
            ALTER COLUMN observed_at SET NOT NULL,
            ALTER COLUMN observed_at DROP DEFAULT;
        SELECT create_hypertable('nfl_prop_ladder_snapshots', by_range('captured_at'),
                                 if_not_exists => TRUE);
        CREATE INDEX IF NOT EXISTS nfl_prop_snap_game_idx
            ON nfl_prop_ladder_snapshots (game_key, series, captured_at DESC);
        CREATE INDEX IF NOT EXISTS nfl_prop_snap_ticker_idx
            ON nfl_prop_ladder_snapshots (ticker, captured_at DESC);

        CREATE TABLE IF NOT EXISTS nfl_prop_market_results (
            ticker           TEXT PRIMARY KEY,
            event_ticker     TEXT NOT NULL,
            result           TEXT NOT NULL,          -- 'yes' | 'no' | 'scalar' | 'rotated_out' | ''
            expiration_value TEXT,
            settlement_value TEXT,              -- Kalshi settlement_value_dollars (scalar settles)
            settled_at       TIMESTAMPTZ,            -- Kalshi settlement_ts
            close_time       TIMESTAMPTZ,
            fetched_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        -- Kalshi rotates settled markets out of its API ~2-3 months after settlement
        -- (verified 2026-08-29): this table is the ONLY durable record of a result.

        CREATE TABLE IF NOT EXISTS nfl_props_unresolved_players (
            season      INTEGER NOT NULL,
            team        TEXT NOT NULL,
            player_key  TEXT NOT NULL,
            reason      TEXT NOT NULL,
            first_seen  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_seen   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (season, team, player_key)
        );

        CREATE TABLE IF NOT EXISTS nfl_prop_odds_lines (
            captured_at  TIMESTAMPTZ NOT NULL,
            event_id     TEXT NOT NULL,             -- The Odds API event id
            game_key     TEXT,
            gsis_id      TEXT,
            player_name  TEXT NOT NULL,
            stat         TEXT NOT NULL,
            bookmaker    TEXT NOT NULL,
            line         NUMERIC(6,1) NOT NULL,   -- exact: a float in a PK is a duplicate-row trap
            over_price   INTEGER NOT NULL,          -- american odds
            under_price  INTEGER NOT NULL,
            source       TEXT NOT NULL CHECK (source IN ('live', 'historical')),
            PRIMARY KEY (captured_at, event_id, player_name, stat, bookmaker, line)
        );
        SELECT create_hypertable('nfl_prop_odds_lines', by_range('captured_at'),
                                 if_not_exists => TRUE);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE IF EXISTS nfl_prop_odds_lines;
        DROP TABLE IF EXISTS nfl_props_unresolved_players;
        DROP TABLE IF EXISTS nfl_prop_market_results;
        DROP TABLE IF EXISTS nfl_prop_ladder_snapshots;
        """
    )
