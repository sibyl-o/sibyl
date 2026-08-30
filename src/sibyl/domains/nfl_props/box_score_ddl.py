"""DDL for `player_game_stats_v` / `player_game_stats` (migration 065's box score).

Frozen copies of the migration's own `_VIEW`/`_MATVIEW` strings, pinned
byte-identical by `tests/unit/domains/nfl_props/test_box_score_ddl.py`. No
migration in this repo imports from `sibyl` (a migration must not depend on
evolving app code), so this module keeps its own copy rather than the
migration importing from here -- the drift test is what keeps them in sync
instead.

Migration 065 is conditional: on a database that has never run NFL
ingestion, `plays`/`games` do not exist yet and the migration is a no-op
(see its docstring). `ensure_player_game_stats` lets the first
`sibyl ingest nfl` run create the view/matview itself, instead of depending
on an alembic revision the database may already be past.
"""

from __future__ import annotations

from typing import Any

PLAYER_GAME_STATS_VIEW_SQL = """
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

PLAYER_GAME_STATS_MATVIEW_SQL = """
CREATE MATERIALIZED VIEW IF NOT EXISTS player_game_stats AS SELECT * FROM player_game_stats_v;
CREATE UNIQUE INDEX IF NOT EXISTS player_game_stats_pk ON player_game_stats (gsis_id, game_id);
CREATE INDEX IF NOT EXISTS player_game_stats_season_idx ON player_game_stats (season, week);
"""

REFRESH_PLAYER_GAME_STATS_SQL = "REFRESH MATERIALIZED VIEW CONCURRENTLY player_game_stats"


def ensure_player_game_stats(db: Any) -> None:
    """Create `player_game_stats_v` / `player_game_stats` if missing (idempotent).

    `CREATE OR REPLACE VIEW`, `CREATE MATERIALIZED VIEW IF NOT EXISTS`, and
    `CREATE ... INDEX IF NOT EXISTS` are all safe to run on every ingest --
    including the very first one on a database where migration 065 no-opped
    for lack of `plays`/`games` at migration time.
    """
    db.execute(PLAYER_GAME_STATS_VIEW_SQL)
    db.execute(PLAYER_GAME_STATS_MATVIEW_SQL)


def refresh_player_game_stats(db: Any) -> None:
    """Rebuild the per-player box score matview after `ingest_pbp.R`.

    `plays` is delete-then-insert every Tuesday, so the matview must be
    refreshed on every ingest run -- and it may not exist at all yet, on a
    database whose first NFL ingest happens after migration 065 already ran
    and no-opped (065 defers view/matview creation when `plays`/`games` are
    absent; see its docstring). `ensure_player_game_stats` first makes that
    creation idempotent, so `REFRESH MATERIALIZED VIEW CONCURRENTLY` --
    which requires the matview to have been populated once -- is always
    valid here: `CREATE MATERIALIZED VIEW ... AS SELECT` populates it at
    creation.
    """
    ensure_player_game_stats(db)
    db.execute(REFRESH_PLAYER_GAME_STATS_SQL)
