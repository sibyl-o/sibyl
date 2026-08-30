"""player_game_stats — per-player per-game box score derived from plays (spec P0-6).

Revision ID: 065
Revises: 064
Create Date: 2026-08-30

A VIEW (always current) plus a MATERIALIZED VIEW (fast, refreshed by
`sibyl ingest nfl all` right after ingest_pbp.R). Deliberately NOT a table
with REFERENCES games ON DELETE CASCADE — plays is delete-season-then-insert
every Tuesday (the 2026-08-01 postmortem lost two seasons of plays to cascade
ordering). No new R ingest: nflreadr::load_player_stats is a later
reconciliation source, not the authority.

Known gap: `touchdowns` = rushing_tds + receiving_tds. plays has no
td_player_id, so return / fumble-recovery TDs are unattributable here.

Changelog
    2026-08-30 (final review, Ruling 20): `qb_kneel`/`qb_spike` added to the
    base play_type filter. This revision is EDITED IN PLACE rather than
    superseded because it has not shipped to gmk — no database has run it, so
    there is nothing to migrate forward from. Any environment that HAS run 065
    must `DROP MATERIALIZED VIEW player_game_stats` (the refresh hook in
    `sibyl.domains.nfl_props.box_score_ddl` re-creates it from the corrected
    DDL on the next `sibyl ingest nfl`).

Conditional on `plays`/`games` existing. Those are R-owned tables created by
`ingest_pbp.R` / `ingest_current_season.R`, not by any alembic migration, so
a database that has never run NFL ingestion (every fresh dev/CI database)
does not have them yet at migration time. On such a database this migration
logs a WARNING and returns without creating the view/matview; the first
`sibyl ingest nfl` run creates them itself via
`sibyl.domains.nfl_props.box_score_ddl.refresh_player_game_stats`, which
keeps its own frozen copy of this migration's DDL (pinned equal by
`tests/unit/domains/nfl_props/test_box_score_ddl.py` — a migration must not
import evolving app code, so the two copies are kept in sync by that test,
not by a shared import).
"""

from __future__ import annotations

import logging

from alembic import op

logger = logging.getLogger("alembic.runtime.migration")

revision: str = "065"
down_revision: str | None = "064"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_VIEW = """
CREATE OR REPLACE VIEW player_game_stats_v AS
WITH base AS (
    SELECT p.game_id, g.season, g.week, p.posteam AS team, p.defteam AS opponent,
           p.passer_player_id, p.rusher_player_id, p.receiver_player_id,
           COALESCE(p.passing_yards, 0)::int AS passing_yards,
           COALESCE(p.rushing_yards, 0)::int AS rushing_yards,
           COALESCE(p.receiving_yards, 0)::int AS receiving_yards,
           COALESCE(p.pass_attempt, FALSE) AS pass_attempt,
           COALESCE(p.rush_attempt, FALSE) AS rush_attempt,
           COALESCE(p.complete_pass, FALSE) AS complete_pass,
           COALESCE(p.pass_touchdown, FALSE) AS pass_touchdown,
           COALESCE(p.rush_touchdown, FALSE) AS rush_touchdown,
           COALESCE(p.qb_dropback, FALSE) AS qb_dropback,
           COALESCE(p.sack, FALSE) AS sack
    FROM plays p JOIN games g USING (game_id)
    -- Official box-score semantics (verified against plays 2025 on 2026-08-29):
    --   * spikes ARE pass attempts (82 rows, pass_attempt=true, 0 yds)  -> keep
    --   * kneels ARE rushes with negative yards (453 rows, -481 yds)     -> keep
    --   * sacks carry NULL passing_yards                                -> SUM ignores
    --   * two-point tries are EXCLUDED from official stats              -> drop
    -- nflfastR gives kneels and spikes their OWN play_type ('qb_kneel'/'qb_spike'),
    -- NOT 'run'/'pass', and a kneel has qb_dropback=0 -- so they must be named
    -- explicitly or the "keep" above is a comment the WHERE clause contradicts, and
    -- a QB's rushing yards come out ~+3 yds/kneel above the box score Kalshi settles on.
    WHERE (p.play_type IN ('pass', 'run', 'qb_kneel', 'qb_spike') OR p.qb_dropback)
      AND NOT COALESCE(p.two_point_attempt, FALSE)
),
passing AS (
    SELECT passer_player_id AS gsis_id, game_id, season, week, team, opponent,
           SUM(passing_yards) AS passing_yards,
           COUNT(*) FILTER (WHERE pass_attempt AND NOT sack) AS pass_attempts,
           COUNT(*) FILTER (WHERE complete_pass) AS completions,
           COUNT(*) FILTER (WHERE pass_touchdown) AS passing_tds,
           COUNT(*) FILTER (WHERE qb_dropback) AS dropbacks
    FROM base WHERE passer_player_id IS NOT NULL GROUP BY 1,2,3,4,5,6
),
rushing AS (
    SELECT rusher_player_id AS gsis_id, game_id, season, week, team, opponent,
           SUM(rushing_yards) AS rushing_yards,
           COUNT(*) FILTER (WHERE rush_attempt) AS rush_attempts,
           COUNT(*) FILTER (WHERE rush_touchdown) AS rushing_tds
    FROM base WHERE rusher_player_id IS NOT NULL GROUP BY 1,2,3,4,5,6
),
receiving AS (
    SELECT receiver_player_id AS gsis_id, game_id, season, week, team, opponent,
           SUM(receiving_yards) AS receiving_yards,
           COUNT(*) FILTER (WHERE pass_attempt AND NOT sack) AS targets,
           COUNT(*) FILTER (WHERE complete_pass) AS receptions,
           COUNT(*) FILTER (WHERE pass_touchdown) AS receiving_tds
    FROM base WHERE receiver_player_id IS NOT NULL GROUP BY 1,2,3,4,5,6
),
keys AS (
    SELECT gsis_id, game_id, season, week, team, opponent FROM passing
    UNION SELECT gsis_id, game_id, season, week, team, opponent FROM rushing
    UNION SELECT gsis_id, game_id, season, week, team, opponent FROM receiving
)
SELECT k.gsis_id, k.game_id, k.season, k.week, k.team, k.opponent,
       COALESCE(pa.passing_yards, 0)  AS passing_yards,
       COALESCE(pa.pass_attempts, 0)  AS pass_attempts,
       COALESCE(pa.completions, 0)    AS completions,
       COALESCE(pa.passing_tds, 0)    AS passing_tds,
       COALESCE(ru.rushing_yards, 0)  AS rushing_yards,
       COALESCE(ru.rush_attempts, 0)  AS rush_attempts,
       COALESCE(ru.rushing_tds, 0)    AS rushing_tds,
       COALESCE(re.receiving_yards, 0) AS receiving_yards,
       COALESCE(re.targets, 0)        AS targets,
       COALESCE(re.receptions, 0)     AS receptions,
       COALESCE(re.receiving_tds, 0)  AS receiving_tds,
       COALESCE(ru.rushing_tds, 0) + COALESCE(re.receiving_tds, 0) AS touchdowns,
       COALESCE(pa.dropbacks, 0)      AS dropbacks
FROM keys k
LEFT JOIN passing   pa USING (gsis_id, game_id, season, week, team, opponent)
LEFT JOIN rushing   ru USING (gsis_id, game_id, season, week, team, opponent)
LEFT JOIN receiving re USING (gsis_id, game_id, season, week, team, opponent);
"""

_MATVIEW = """
CREATE MATERIALIZED VIEW IF NOT EXISTS player_game_stats AS SELECT * FROM player_game_stats_v;
CREATE UNIQUE INDEX IF NOT EXISTS player_game_stats_pk ON player_game_stats (gsis_id, game_id);
CREATE INDEX IF NOT EXISTS player_game_stats_season_idx ON player_game_stats (season, week);
"""


def upgrade() -> None:
    bind = op.get_bind()
    # exec_driver_sql (a plain string) rather than execute(sa.text(...)): the
    # migration must import nothing but alembic — the unit tests load it by path
    # in an environment that has alembic's `op` proxy but no sqlalchemy (CI's
    # domains job), and a migration should not carry a driver import it does
    # not need.
    row = bind.exec_driver_sql(
        "SELECT to_regclass('public.plays'), to_regclass('public.games')"
    ).fetchone()
    plays_oid, games_oid = (row[0], row[1]) if row is not None else (None, None)
    if plays_oid is None or games_oid is None:
        logger.warning(
            "065: plays/games not present — player_game_stats deferred; the "
            "first `sibyl ingest nfl` run creates it "
            "(see sibyl.domains.nfl_props.box_score_ddl)"
        )
        return
    op.execute(_VIEW)
    op.execute(_MATVIEW)


def downgrade() -> None:
    op.execute("DROP MATERIALIZED VIEW IF EXISTS player_game_stats;")
    op.execute("DROP VIEW IF EXISTS player_game_stats_v;")
