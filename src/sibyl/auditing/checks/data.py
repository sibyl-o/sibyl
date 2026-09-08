"""Data-layer checks — PG disk, DuckDB staleness, research queue, audit trail.

These catch the white-space failures from the audit:
- PG could quietly grow until disk-full (caused the 2026-04-30 PG PANIC)
- DuckDB analytics archive rotation isn't monitored
- A research_queue ticket stuck `claimed` blocks tournament progress
- audit_trail.jsonl could fill /var or rotate silently
- NFL opening lines could stop arriving with nothing asserting they exist
  (2026-09-08: season 2026 had 0/272 games covered for ~7 months because the
  weekly in-season backfill `market_features.py` names as its producer had no
  timer at all — see `check_nfl_opening_odds_coverage`)
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sibyl.auditing.framework import Finding, register_check


def _load_audit_config() -> dict[str, Any]:
    try:
        import yaml
    except ImportError:
        return {}
    p = Path("configs/audit.yml")
    if not p.is_file():
        return {}
    try:
        return yaml.safe_load(p.read_text()) or {}
    except Exception:
        return {}


@register_check(
    surface="db/pg_disk",
    check_id="pg_database_size",
    description="sibyl database disk footprint stays under threshold",
)
def check_pg_database_size() -> Finding:
    cfg = _load_audit_config().get("db", {}) or {}
    max_gb = float(cfg.get("pg_disk_max_gb", 50.0))

    try:
        from sibyl.db import SibylDatabaseConfig, get_db
    except Exception as exc:
        return Finding(
            surface="db/pg_disk",
            check_id="pg_database_size",
            severity="warn",
            ok=False,
            summary=f"sibyl.db import failed: {type(exc).__name__}",
            actual=str(exc)[:200],
        )

    try:
        dbname = SibylDatabaseConfig.from_env().dbname
        with get_db().get_connection() as c, c.cursor() as cur:
            cur.execute("SELECT pg_database_size(%s)", (dbname,))
            size_bytes = cur.fetchone()[0]
    except Exception as exc:
        return Finding(
            surface="db/pg_disk",
            check_id="pg_database_size",
            severity="warn",
            ok=False,
            summary=f"pg_database_size query failed: {type(exc).__name__}",
            actual=str(exc)[:200],
        )

    size_gb = size_bytes / (1024**3)
    if size_gb > max_gb:
        return Finding(
            surface="db/pg_disk",
            check_id="pg_database_size",
            severity="warn",
            ok=False,
            summary=f"PG db {dbname} is {size_gb:.1f} GB (threshold {max_gb} GB)",
            expected=f"size < {max_gb} GB",
            actual=f"{size_gb:.1f} GB",
            remediation=(
                "investigate which tables are largest: "
                "`SELECT relname, pg_size_pretty(pg_total_relation_size(relid)) "
                "FROM pg_catalog.pg_statio_user_tables "
                "ORDER BY pg_total_relation_size(relid) DESC LIMIT 10`"
            ),
        )

    return Finding(
        surface="db/pg_disk",
        check_id="pg_database_size",
        severity="info",
        ok=True,
        summary=f"PG db {dbname} = {size_gb:.2f} GB (threshold {max_gb} GB)",
        detail={"size_gb": round(size_gb, 3), "max_gb": max_gb},
    )


@register_check(
    surface="db/duckdb_staleness",
    check_id="duckdb_max_age",
    description="data/*.duckdb files updated within configured window",
)
def check_duckdb_staleness() -> Finding | list[Finding]:
    cfg = _load_audit_config().get("db", {}) or {}
    max_age_h = float(cfg.get("duckdb_max_age_h", 48.0))

    base = Path(os.environ.get("SIBYL_AUDIT_DUCKDB_DIR", "data"))
    if not base.is_dir():
        return Finding(
            surface="db/duckdb_staleness",
            check_id="duckdb_max_age",
            severity="info",
            ok=True,
            summary=f"data dir {base} not present (probably running off-host)",
        )

    duckdbs = list(base.glob("*.duckdb"))
    if not duckdbs:
        return Finding(
            surface="db/duckdb_staleness",
            check_id="duckdb_max_age",
            severity="info",
            ok=True,
            summary=f"no *.duckdb in {base} — DuckDB analytics not in use here",
        )

    findings: list[Finding] = []
    now = datetime.now(UTC).timestamp()
    for f in duckdbs:
        age_h = (now - f.stat().st_mtime) / 3600
        ok = age_h <= max_age_h
        findings.append(
            Finding(
                surface="db/duckdb_staleness",
                check_id=f"duckdb_max_age.{f.name}",
                severity="info" if ok else "warn",
                ok=ok,
                summary=f"{f.name} age={age_h:.1f}h (threshold {max_age_h}h)",
                detail={"age_h": round(age_h, 2)},
                remediation=(
                    "run analytics ingestion or check the timer that updates it" if not ok else ""
                ),
            )
        )
    return findings


@register_check(
    surface="research/queue_deadlock",
    check_id="research_queue_no_long_claimed",
    description="no research_queue ticket stuck claimed > 2h",
)
def check_research_queue_deadlock() -> Finding:
    cfg = _load_audit_config().get("research", {}) or {}
    max_age_h = float(cfg.get("queue_claimed_max_age_h", 2.0))

    try:
        from sibyl.db import get_db
    except Exception as exc:
        return Finding(
            surface="research/queue_deadlock",
            check_id="research_queue_no_long_claimed",
            severity="warn",
            ok=False,
            summary=f"sibyl.db import failed: {type(exc).__name__}",
            actual=str(exc)[:200],
        )

    try:
        with get_db().get_connection() as c, c.cursor() as cur:
            # Schema may vary — research_queue could use 'claimed_at' or
            # 'updated_at' or a status enum. Try a couple of shapes; the
            # quickest is: anything not 'pending' or 'done' with old timestamp.
            cur.execute(
                "SELECT count(*) FROM information_schema.tables WHERE table_name = 'research_queue'"
            )
            if cur.fetchone()[0] == 0:
                return Finding(
                    surface="research/queue_deadlock",
                    check_id="research_queue_no_long_claimed",
                    severity="info",
                    ok=True,
                    summary="research_queue table absent (research-loop not deployed here)",
                )
            cur.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'research_queue'"
            )
            cols = {row[0] for row in cur.fetchall()}
            ts_col = (
                "claimed_at"
                if "claimed_at" in cols
                else ("updated_at" if "updated_at" in cols else "created_at")
            )
            status_col = "status" if "status" in cols else None
            if status_col is None:
                return Finding(
                    surface="research/queue_deadlock",
                    check_id="research_queue_no_long_claimed",
                    severity="info",
                    ok=True,
                    summary="research_queue has no status column (unexpected schema)",
                )
            cur.execute(
                f"SELECT count(*) FROM research_queue "
                f"WHERE {status_col} IN ('claimed', 'in_progress', 'running') "
                f"AND {ts_col} < %s",
                (datetime.now(UTC) - timedelta(hours=max_age_h),),
            )
            stuck = cur.fetchone()[0]
    except Exception as exc:
        return Finding(
            surface="research/queue_deadlock",
            check_id="research_queue_no_long_claimed",
            severity="warn",
            ok=False,
            summary=f"queue probe failed: {type(exc).__name__}",
            actual=str(exc)[:300],
        )

    if stuck > 0:
        return Finding(
            surface="research/queue_deadlock",
            check_id="research_queue_no_long_claimed",
            severity="warn",
            ok=False,
            summary=f"{stuck} research_queue row(s) stuck > {max_age_h}h",
            expected="0 long-claimed rows",
            actual=f"{stuck} rows",
            remediation=(
                "investigate which routine claimed but didn't release; reset "
                "stuck rows to 'pending' so the next tournament tick picks them up"
            ),
        )

    return Finding(
        surface="research/queue_deadlock",
        check_id="research_queue_no_long_claimed",
        severity="info",
        ok=True,
        summary=f"research_queue clean (no rows stuck > {max_age_h}h)",
    )


# An opening line IS the kickoff−7d snapshot: `get_missing_snapshot_dates` in
# domains/nfl/ingestion/backfill_odds.py derives the date as `(gameday - 7)`,
# and `run_backfill` refuses to ask the historical endpoint for a date in the
# future. So a game can only be EXPECTED to carry an opening row once that
# snapshot instant has already elapsed.
OPENING_SNAPSHOT_LEAD_DAYS = 7


def _current_nfl_season(now: datetime | None = None) -> int:
    """NFL seasons are labeled by START year: Sep-Dec = this calendar year,
    Jan-Feb (playoffs + Super Bowl) = the previous one.

    Mirrors ``src/sibyl/domains/nfl_props/parser.py`` (``season = cal_year - 1
    if month <= 2 else cal_year``). Mar-Aug resolves to the season about to
    start, which is what an off-season COVERAGE question means.

    Deliberately NOT the same as ``deploy/scripts/nfl-odds-backfill.sh``, which
    branches on ``month >= 9`` and so resolves March to the season that just
    ENDED — its March window exists precisely to drain that season's February
    tail. The two rules agree on every real game date (no NFL game falls in
    Mar-Aug) and diverge only when fed a clock, where they answer different
    questions.
    """
    now = now or datetime.now(UTC)
    return now.year - 1 if now.month <= 2 else now.year


def _unmeasured_opening_odds(summary: str, actual: str = "") -> Finding:
    """An explicit 'could not measure' finding.

    A coverage check that returns ok=True when it could not reach the DB is
    exactly the silent pass that let 2026 sit at 0/272 for seven months.
    """
    return Finding(
        surface="nfl/opening_odds_coverage",
        check_id="nfl_opening_odds_upcoming_coverage",
        severity="warn",
        ok=False,
        summary=f"UNMEASURED — {summary}",
        expected="a coverage measurement",
        actual=actual[:300] or "no measurement taken",
        detail={"measured": False},
        remediation=(
            "restore DB access, then re-run `sibyl audit run` — an unmeasured "
            "coverage check proves nothing about opening-line freshness"
        ),
    )


@register_check(
    surface="nfl/opening_odds_coverage",
    check_id="nfl_opening_odds_upcoming_coverage",
    description=(
        "games whose kickoff−7d opening snapshot has elapsed have "
        "odds_history market_type='opening' rows"
    ),
)
def check_nfl_opening_odds_coverage(now: datetime | None = None) -> Finding:
    """Upcoming NFL games that are DUE an opening line have one.

    ``domains/nfl/features/market_features.py`` reads five features from
    ``odds_history`` rows with ``market_type = 'opening'``, produced ONLY by
    the weekly in-season backfill (``deploy/scripts/nfl-odds-backfill.sh``, its
    timer added 2026-09-08). Nothing previously asserted those rows existed, so
    a missing timer was invisible until someone looked: season 2026 stood at
    0 of 272 games covered on the morning of 2026-09-08.

    **Why the window is 7 days and must not be widened back to 14.** An
    opening line IS the kickoff−7d snapshot (``OPENING_SNAPSHOT_LEAD_DAYS``),
    and the producer correctly refuses to ask the historical endpoint for a
    date that has not happened yet. A game 8-14 days out therefore has its
    opening snapshot still in the FUTURE — it is *supposed* to have no row.
    The first cut of this check counted those games as missing, so it would
    have warned about correct behaviour every single day, on the producer's
    normal operating point, which is how a real 0/272 gets ignored. The
    counted window is the intersection of "still upcoming" and "its opening
    snapshot instant has passed", and the config can only narrow it.

    Deliberately ``warn``, never ``block_deploy``: a game inside T−7d whose
    book simply has not posted yet (a late schedule change, a flexed kickoff)
    is a real miss to look at, not a reason to red the pipeline.
    """
    cfg = _load_audit_config().get("nfl_odds", {}) or {}
    configured_horizon = int(cfg.get("opening_coverage_horizon_days", OPENING_SNAPSHOT_LEAD_DAYS))
    # min(), not the raw config: widening past the lead time cannot find a
    # real defect, it can only re-import the false alarm.
    horizon_days = min(configured_horizon, OPENING_SNAPSHOT_LEAD_DAYS)

    try:
        from sibyl.db import get_db
    except Exception as exc:
        return _unmeasured_opening_odds(f"sibyl.db import failed: {type(exc).__name__}", str(exc))

    now = now or datetime.now(UTC)
    season = _current_nfl_season(now)
    # The window is bound as timestamps rather than computed in SQL with
    # now() + make_interval, so the derivation above lives where it can be
    # read and tested, and the season rule and the window share one clock.
    window_start = now
    window_end = now + timedelta(days=horizon_days)
    try:
        with get_db().get_connection() as c, c.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM information_schema.tables "
                "WHERE table_name IN ('games', 'odds_history')"
            )
            if cur.fetchone()[0] < 2:
                return _unmeasured_opening_odds(
                    "games/odds_history table(s) absent — NFL schema not deployed here",
                    "table lookup returned < 2",
                )
            cur.execute(
                """
                SELECT
                    count(*) AS upcoming,
                    count(*) FILTER (WHERE o.game_id IS NULL) AS missing
                FROM games g
                LEFT JOIN (
                    SELECT DISTINCT game_id
                    FROM odds_history
                    WHERE market_type = 'opening'
                ) o ON g.game_id = o.game_id
                WHERE g.season = %s
                  AND g.kickoff IS NOT NULL
                  AND g.kickoff >= %s
                  AND g.kickoff < %s
                """,
                (season, window_start, window_end),
            )
            row = cur.fetchone()
    except Exception as exc:
        return _unmeasured_opening_odds(f"coverage query failed: {type(exc).__name__}", str(exc))

    if row is None:
        return _unmeasured_opening_odds("coverage query returned no row")

    upcoming = int(row[0])
    missing = int(row[1])
    covered = upcoming - missing
    # Raw numbers the verdict was reasoned from travel with the finding.
    measured = {
        "measured": True,
        "season": season,
        "horizon_days": horizon_days,
        "configured_horizon_days": configured_horizon,
        "opening_lead_days": OPENING_SNAPSHOT_LEAD_DAYS,
        "upcoming_games": upcoming,
        "games_with_opening": covered,
        "games_missing_opening": missing,
    }

    if upcoming == 0:
        return Finding(
            surface="nfl/opening_odds_coverage",
            check_id="nfl_opening_odds_upcoming_coverage",
            severity="info",
            ok=True,
            summary=(
                f"no season-{season} game is yet DUE an opening line "
                f"(none kicks off within {horizon_days}d) — nothing to cover"
            ),
            detail=measured,
        )

    if missing > 0:
        return Finding(
            surface="nfl/opening_odds_coverage",
            check_id="nfl_opening_odds_upcoming_coverage",
            severity="warn",
            ok=False,
            summary=(
                f"{missing}/{upcoming} season-{season} games DUE an opening line "
                f"(kickoff within {horizon_days}d) have NONE"
            ),
            expected=f"0 of {upcoming} due games missing market_type='opening'",
            actual=f"{missing} missing, {covered} covered",
            detail=measured,
            remediation=(
                "run `systemctl --user start sibyl-nfl-odds-backfill.service` "
                "(or `sibyl ingest nfl odds-backfill --start-season "
                f"{season} --end-season {season}`) and check the timer is "
                "enabled; every game counted here is already past its "
                "kickoff-7d snapshot, so a book that has not posted is the "
                "only innocent explanation"
            ),
        )

    return Finding(
        surface="nfl/opening_odds_coverage",
        check_id="nfl_opening_odds_upcoming_coverage",
        severity="info",
        ok=True,
        summary=(
            f"all {upcoming} season-{season} games DUE an opening line "
            f"(kickoff within {horizon_days}d) have one"
        ),
        detail=measured,
    )


@register_check(
    surface="audit_trail/rotation",
    check_id="audit_trail_size_within_bounds",
    description="data/audit/trading_audit.jsonl size + age in bounds",
)
def check_audit_trail_rotation() -> Finding:
    cfg = _load_audit_config().get("audit_trail", {}) or {}
    max_size_mb = float(cfg.get("max_size_mb", 500.0))

    base = Path(os.environ.get("SIBYL_AUDIT_TRAIL_PATH", "data/audit/trading_audit.jsonl"))
    if not base.is_file():
        return Finding(
            surface="audit_trail/rotation",
            check_id="audit_trail_size_within_bounds",
            severity="info",
            ok=True,
            summary=f"audit trail not at {base} (probably off-host)",
        )

    size_mb = base.stat().st_size / (1024**2)
    if size_mb > max_size_mb:
        return Finding(
            surface="audit_trail/rotation",
            check_id="audit_trail_size_within_bounds",
            severity="warn",
            ok=False,
            summary=f"audit_trail.jsonl is {size_mb:.0f} MB (threshold {max_size_mb} MB)",
            expected=f"size < {max_size_mb} MB",
            actual=f"{size_mb:.0f} MB",
            remediation=(
                "rotate the audit trail: "
                "`mv trading_audit.jsonl trading_audit.jsonl.<date> && touch trading_audit.jsonl`"
            ),
        )

    return Finding(
        surface="audit_trail/rotation",
        check_id="audit_trail_size_within_bounds",
        severity="info",
        ok=True,
        summary=f"audit trail {size_mb:.1f} MB / threshold {max_size_mb} MB",
    )
