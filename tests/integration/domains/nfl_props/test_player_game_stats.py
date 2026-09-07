"""Real Postgres tests for `player_game_stats_v` / `player_game_stats` (migration 065).

The box-score CTEs in the view (spike/kneel/sack/two-point handling — see the
migration's SQL comment) only PARSE and RESOLVE against a live server; a fake
DB taught the shape of the query could not catch a wrong FILTER clause or a
column-name typo. Two things are covered:

1. A synthetic fixture (one spike, one kneel, one sack, one two-point try)
   inserted into `games`/`plays` and cleaned up afterward, asserting the
   documented official-box-score semantics directly.
2. A production-data sanity check (Mahomes... no, Purdy: gsis_id
   '00-0037834') that SKIPS with a clear reason when the local DB has no play
   data (true of this Mac — nflfastR ingestion only runs on gmk/prod).
"""

from __future__ import annotations

import uuid

import pytest

from sibyl.db import SibylDatabase, SibylDatabaseConfig
from sibyl.domains.nfl_props.box_score_ddl import PLAYER_GAME_STATS_VIEW_SQL

pytestmark = pytest.mark.integration

_PURDY_GSIS_ID = "00-0037834"


@pytest.fixture(scope="module")
def sibyl_db() -> SibylDatabase:
    """Session-scoped pool; skips when devdb01 or migration 065 is unavailable."""
    cfg = SibylDatabaseConfig.from_env()
    db = SibylDatabase(cfg)
    try:
        with db.get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.player_game_stats_v')")
            if (cur.fetchone() or [None])[0] is None:
                pytest.skip("migration 065 not applied on this database")
    except Exception as exc:  # noqa: BLE001 — the skip path needs a broad catch
        pytest.skip(f"devdb01 not available: {exc}")
    # Pin the view to THIS checkout's DDL before asserting on it. Without this the
    # test grades whatever definition the database happens to be holding — which is
    # how a stale view can keep a green integration test while the repo's DDL is
    # wrong (or right, as with Ruling 20's kneel/spike fix). CREATE OR REPLACE VIEW
    # is idempotent and column-compatible here.
    db.execute(PLAYER_GAME_STATS_VIEW_SQL)
    return db


@pytest.fixture
def fixture_game(sibyl_db: SibylDatabase):
    """One synthetic game covering spike / kneel / sack / two-point-try, cleaned up after.

    Official semantics under test (see migration 065's SQL comment):
      * spikes ARE pass attempts (kept)
      * kneels ARE rushes with negative yards (kept)
      * sacks carry NULL passing_yards and are NOT pass attempts
      * two-point tries are EXCLUDED entirely

    The kneel and the spike carry their REAL nflfastR play_types ('qb_kneel',
    'qb_spike') — neither is 'run'/'pass', and a kneel is not a dropback either, so
    a fixture that spelled them 'run'/'pass' could not see the class of bug the
    final review found (Ruling 20: the base CTE excluded both while its own comment
    said "keep").
    """
    game_id = f"__itest_pgs_{uuid.uuid4().hex[:10]}"
    gsis_id = "__itest_qb"
    with sibyl_db.transaction() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO games (game_id, season, week, home_team, away_team) "
            "VALUES (%s, 2099, 1, 'AAA', 'BBB')",
            (game_id,),
        )
        # 1) Ordinary incomplete pass: real attempt, 0 yards, a dropback.
        cur.execute(
            """
            INSERT INTO plays (
                game_id, play_id, posteam, defteam, play_type,
                passer_player_id, passing_yards, pass_attempt, complete_pass,
                sack, qb_dropback, two_point_attempt
            ) VALUES (%s, 1, 'AAA', 'BBB', 'pass', %s, 0, TRUE, FALSE, FALSE, TRUE, FALSE)
            """,
            (game_id, gsis_id),
        )
        # 2) Kneel: rush attempt with negative yardage. nflfastR play_type is
        #    'qb_kneel' (NOT 'run') and qb_dropback is false — the two facts that
        #    together made the pre-Ruling-20 WHERE clause drop it.
        cur.execute(
            """
            INSERT INTO plays (
                game_id, play_id, posteam, defteam, play_type,
                rusher_player_id, rushing_yards, rush_attempt, qb_dropback,
                two_point_attempt
            ) VALUES (%s, 2, 'AAA', 'BBB', 'qb_kneel', %s, -3, TRUE, FALSE, FALSE)
            """,
            (game_id, gsis_id),
        )
        # 3) Sack: NULL passing_yards, NOT a pass attempt, but IS a dropback.
        cur.execute(
            """
            INSERT INTO plays (
                game_id, play_id, posteam, defteam, play_type,
                passer_player_id, passing_yards, pass_attempt, sack, qb_dropback,
                two_point_attempt
            ) VALUES (%s, 3, 'AAA', 'BBB', 'pass', %s, NULL, FALSE, TRUE, TRUE, FALSE)
            """,
            (game_id, gsis_id),
        )
        # 4) Two-point try: looks like a real completed pass attempt (2 yds) but
        #    must be excluded entirely by the base CTE's WHERE clause.
        cur.execute(
            """
            INSERT INTO plays (
                game_id, play_id, posteam, defteam, play_type,
                passer_player_id, passing_yards, pass_attempt, complete_pass,
                two_point_attempt
            ) VALUES (%s, 4, 'AAA', 'BBB', 'pass', %s, 2, TRUE, TRUE, TRUE)
            """,
            (game_id, gsis_id),
        )
        # 5) Spike: nflfastR play_type 'qb_spike' (NOT 'pass'), a real pass attempt,
        #    incomplete, 0 yards — the official box score counts it as an attempt.
        cur.execute(
            """
            INSERT INTO plays (
                game_id, play_id, posteam, defteam, play_type,
                passer_player_id, passing_yards, pass_attempt, complete_pass,
                sack, qb_dropback, two_point_attempt
            ) VALUES (%s, 5, 'AAA', 'BBB', 'qb_spike', %s, 0, TRUE, FALSE, FALSE, FALSE, FALSE)
            """,
            (game_id, gsis_id),
        )
    yield game_id, gsis_id
    with sibyl_db.transaction() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM plays WHERE game_id = %s", (game_id,))
        cur.execute("DELETE FROM games WHERE game_id = %s", (game_id,))


def test_box_score_semantics_spike_kneel_sack_two_point(sibyl_db: SibylDatabase, fixture_game):
    game_id, gsis_id = fixture_game
    rows = sibyl_db.fetch_all(
        "SELECT pass_attempts, completions, rushing_yards, passing_yards, dropbacks "
        "FROM player_game_stats_v WHERE game_id = %s AND gsis_id = %s",
        (game_id, gsis_id),
    )
    assert len(rows) == 1, f"expected exactly one aggregated row for the fixture QB, got {rows}"
    pass_attempts, completions, rushing_yards, passing_yards, dropbacks = rows[0]

    assert pass_attempts == 2, (
        "the plain incomplete pass AND the qb_spike are attempts; the sack and the 2pt try are not"
    )
    assert completions == 0, (
        "both attempts are incomplete and the 2pt try is excluded, so completions is 0"
    )
    assert rushing_yards == -3, (
        "the qb_kneel's negative yardage must be included, not dropped or zeroed"
    )
    assert passing_yards == 0, (
        "the sack's NULL passing_yards must SUM to nothing, and the 2pt try's 2 "
        "yards must never be counted at all"
    )
    assert dropbacks == 2, (
        "qb_dropback is true on the plain pass and the sack row only — the spike and "
        "the kneel are kept by play_type, not by the dropback fallback"
    )


def test_purdy_2025_passing_yards_present_when_data_exists(sibyl_db: SibylDatabase):
    """Sanity check against real 2025 data — SKIPS when this DB has no play data.

    Production (gmk) has nflfastR-ingested 2025 plays; this Mac's local dev DB
    does not (nflfastR ingestion is a scheduled R job, not run here). A zero
    row count means "no data to check", not "the view is broken".
    """
    (total,) = sibyl_db.fetch_all("SELECT count(*) FROM player_game_stats")[0]
    if total == 0:
        pytest.skip("no play data in this DB")

    rows = sibyl_db.fetch_all(
        "SELECT passing_yards FROM player_game_stats WHERE gsis_id = %s AND game_id LIKE '2025_%%'",
        (_PURDY_GSIS_ID,),
    )
    assert rows, f"expected 2025 player_game_stats rows for Purdy ({_PURDY_GSIS_ID}), got none"
