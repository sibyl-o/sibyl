"""Runtime checks — chat_actions, lessons store, IPC heartbeat.

These three are the "is the live system actually working" checks. They
hit PG + the filesystem + run the same code paths the production traders
use, so an audit failure here is real.
"""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.auditing.framework import Finding, register_check

_DEFAULT_HEARTBEAT_PATH = "/tmp/sibyl-dx/heartbeat.json"
_DEFAULT_HEARTBEAT_MAX_AGE_S = 240  # matches openclaw_alert_ipc_stale.sh threshold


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


# ─── chat_actions/queue ──────────────────────────────────────────────────


@register_check(
    surface="chat_actions/queue",
    check_id="chat_actions_pg_reachable",
    description="PG reachable + chat_actions table queryable",
)
def check_chat_actions_pg() -> Finding:
    try:
        from sibyl.db import get_db
    except Exception as exc:
        return Finding(
            surface="chat_actions/queue",
            check_id="chat_actions_pg_reachable",
            severity="warn",
            ok=False,
            summary=f"sibyl.db import failed: {type(exc).__name__}",
            actual=str(exc)[:200],
        )
    try:
        with get_db().get_connection() as c, c.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM chat_actions WHERE status = 'pending' "
                "AND expires_at < now()"
            )
            stuck = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM chat_actions")
            total = cur.fetchone()[0]
    except Exception as exc:
        return Finding(
            surface="chat_actions/queue",
            check_id="chat_actions_pg_reachable",
            severity="warn",
            ok=False,
            summary=f"chat_actions query failed: {type(exc).__name__}",
            actual=str(exc)[:300],
            remediation=(
                "verify PG up + chat_actions table exists "
                "(migration 010); check DB_PASSWORD in /etc/sibyl/env"
            ),
        )

    if stuck > 0:
        return Finding(
            surface="chat_actions/queue",
            check_id="chat_actions_pg_reachable",
            severity="warn",
            ok=False,
            summary=f"{stuck} chat_actions row(s) stuck pending past expires_at",
            expected="0 stuck rows (consumer cron sweeps them every minute)",
            actual=f"{stuck} stuck / {total} total",
            remediation=(
                "check 12-chatops-consumer.sh logs; manually expire stuck "
                "rows via `sibyl chatops expire` if needed"
            ),
        )

    return Finding(
        surface="chat_actions/queue",
        check_id="chat_actions_pg_reachable",
        severity="info",
        ok=True,
        summary=f"chat_actions queue healthy ({total} total rows, 0 stuck)",
    )


# ─── lessons/store ───────────────────────────────────────────────────────


@register_check(
    surface="lessons/store",
    check_id="lessons_store_round_trip",
    description="LessonsStore.write + read-back probe",
)
def check_lessons_round_trip() -> Finding:
    try:
        from sibyl.learning.lessons import LessonsStore
    except Exception as exc:
        return Finding(
            surface="lessons/store",
            check_id="lessons_store_round_trip",
            severity="block_deploy",
            ok=False,
            summary=f"LessonsStore import failed: {type(exc).__name__}",
            actual=str(exc)[:200],
        )
    try:
        store = LessonsStore()
    except Exception as exc:
        return Finding(
            surface="lessons/store",
            check_id="lessons_store_round_trip",
            severity="block_deploy",
            ok=False,
            summary=f"LessonsStore() init failed: {type(exc).__name__}",
            actual=str(exc)[:300],
            remediation="verify PG up + lessons table exists (migration 011)",
        )

    probe_summary = f"audit-probe-{int(time.time())}"
    try:
        lid = store.write(
            source="auto:pipeline_audit_probe",
            kind="manual",
            summary=probe_summary,
            detail={"probe": True, "ts": datetime.now(UTC).isoformat()},
            domain="infra",
        )
    except Exception as exc:
        return Finding(
            surface="lessons/store",
            check_id="lessons_store_round_trip",
            severity="block_deploy",
            ok=False,
            summary=f"LessonsStore.write failed: {type(exc).__name__}",
            actual=str(exc)[:300],
            remediation=(
                "verify PG up, lessons table CHECK constraint allows kind='manual', "
                "and DB_PASSWORD env is set for the calling shell"
            ),
        )

    try:
        rows = store.list_recent(
            sources=["auto:pipeline_audit_probe"], days=1, limit=5
        )
    except Exception as exc:
        return Finding(
            surface="lessons/store",
            check_id="lessons_store_round_trip",
            severity="warn",
            ok=False,
            summary=f"write ok ({lid}) but read-back failed: {type(exc).__name__}",
            actual=str(exc)[:300],
        )

    if not any(r.id == lid for r in rows):
        return Finding(
            surface="lessons/store",
            check_id="lessons_store_round_trip",
            severity="warn",
            ok=False,
            summary=f"wrote lesson_id={lid} but couldn't read it back",
            expected=f"row with id={lid} in list_recent results",
            actual=f"{len(rows)} rows returned, none with id={lid}",
        )

    return Finding(
        surface="lessons/store",
        check_id="lessons_store_round_trip",
        severity="info",
        ok=True,
        summary=f"lessons store round-trip ok (probe lesson_id={lid})",
        detail={"probe_lesson_id": lid},
    )


# ─── ipc/heartbeat ───────────────────────────────────────────────────────


@register_check(
    surface="ipc/heartbeat",
    check_id="ipc_heartbeat_freshness",
    description="/tmp/sibyl-dx/heartbeat.json sibyl_last_seen freshness",
)
def check_ipc_heartbeat() -> Finding:
    cfg = _load_audit_config()
    ipc_section = cfg.get("ipc", {}) if isinstance(cfg, dict) else {}
    path_str = ipc_section.get("heartbeat_path") or _DEFAULT_HEARTBEAT_PATH
    max_age_s = int(
        ipc_section.get("sibyl_last_seen_max_age_s") or _DEFAULT_HEARTBEAT_MAX_AGE_S
    )
    path_str = os.environ.get("SIBYL_AUDIT_HEARTBEAT_PATH", path_str)
    path = Path(path_str)

    if not path.is_file():
        return Finding(
            surface="ipc/heartbeat",
            check_id="ipc_heartbeat_freshness",
            severity="info",
            ok=True,
            summary=f"heartbeat.json not present at {path} (off-host or DX not running)",
            actual="missing file",
        )

    try:
        data = json.loads(path.read_text())
    except Exception as exc:
        return Finding(
            surface="ipc/heartbeat",
            check_id="ipc_heartbeat_freshness",
            severity="warn",
            ok=False,
            summary=f"heartbeat.json unreadable: {type(exc).__name__}",
            actual=str(exc)[:200],
        )

    sibyl_last_seen = data.get("sibyl_last_seen")
    if not sibyl_last_seen:
        return Finding(
            surface="ipc/heartbeat",
            check_id="ipc_heartbeat_freshness",
            severity="warn",
            ok=False,
            summary="heartbeat.json missing sibyl_last_seen field",
            expected="sibyl_last_seen ISO8601 string",
            actual=f"keys={sorted(data.keys())}",
        )

    try:
        ts = datetime.fromisoformat(str(sibyl_last_seen).replace("Z", "+00:00"))
    except Exception:
        return Finding(
            surface="ipc/heartbeat",
            check_id="ipc_heartbeat_freshness",
            severity="warn",
            ok=False,
            summary="sibyl_last_seen not parseable as ISO8601",
            actual=repr(sibyl_last_seen),
        )

    age_s = (datetime.now(UTC) - ts).total_seconds()
    if age_s > max_age_s:
        return Finding(
            surface="ipc/heartbeat",
            check_id="ipc_heartbeat_freshness",
            severity="warn",
            ok=False,
            summary=f"sibyl_last_seen aged {age_s:.0f}s (threshold {max_age_s}s)",
            expected=f"age < {max_age_s}s",
            actual=f"{age_s:.0f}s",
            detail={"sibyl_last_seen": sibyl_last_seen, "max_age_s": max_age_s},
            remediation=(
                "investigate the Python heartbeat writer — sibyl_dx_paper / "
                "DX-paper IPC bridge. DX is operating blind to liveness."
            ),
        )

    return Finding(
        surface="ipc/heartbeat",
        check_id="ipc_heartbeat_freshness",
        severity="info",
        ok=True,
        summary=f"heartbeat fresh ({age_s:.0f}s old, threshold {max_age_s}s)",
        detail={"age_s": int(age_s), "max_age_s": max_age_s},
    )
