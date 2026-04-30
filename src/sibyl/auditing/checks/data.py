"""Data-layer checks — PG disk, DuckDB staleness, research queue, audit trail.

These catch the white-space failures from the audit:
- PG could quietly grow until disk-full (caused the 2026-04-30 PG PANIC)
- DuckDB analytics archive rotation isn't monitored
- A research_queue ticket stuck `claimed` blocks tournament progress
- audit_trail.jsonl could fill /var or rotate silently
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
