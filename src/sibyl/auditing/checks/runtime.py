"""Runtime checks — chat_actions, lessons store, IPC heartbeat.

These three are the "is the live system actually working" checks. They
hit PG + the filesystem + run the same code paths the production traders
use, so an audit failure here is real.
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.auditing.framework import Finding, register_check

logger = logging.getLogger(__name__)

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


# ─── mcp/server ──────────────────────────────────────────────────────────


@register_check(
    surface="mcp/server",
    check_id="mcp_tools_enumerate",
    description="MCP server module imports + exposes the expected tool count",
)
def check_mcp_tools() -> Finding:
    try:
        from sibyl.mcp import server as mcp_server  # noqa: F401
    except Exception as exc:
        return Finding(
            surface="mcp/server",
            check_id="mcp_tools_enumerate",
            severity="block_deploy",
            ok=False,
            summary=f"sibyl.mcp.server import failed: {type(exc).__name__}",
            actual=str(exc)[:300],
            remediation="investigate the import failure — agents can't read sibyl state",
        )

    # FastMCP-registered tools live on the mcp instance. Count them.
    try:
        mcp = getattr(mcp_server, "mcp")
        tools = list(mcp._tool_manager._tools)  # FastMCP private API; stable in 1.x
        n = len(tools)
    except Exception as exc:
        return Finding(
            surface="mcp/server",
            check_id="mcp_tools_enumerate",
            severity="warn",
            ok=False,
            summary=f"could not enumerate mcp tools: {type(exc).__name__}",
            actual=str(exc)[:200],
        )

    if n < 20:
        return Finding(
            surface="mcp/server",
            check_id="mcp_tools_enumerate",
            severity="warn",
            ok=False,
            summary=f"only {n} MCP tools registered; expected 20+",
            expected=">= 20 tools",
            actual=str(n),
            detail={"tool_names": list(tools)[:10]},
        )

    return Finding(
        surface="mcp/server",
        check_id="mcp_tools_enumerate",
        severity="info",
        ok=True,
        summary=f"{n} MCP tools registered",
        detail={"n_tools": n},
    )


# ─── pg/listen_notify ────────────────────────────────────────────────────


@register_check(
    surface="pg/listen_notify",
    check_id="chat_actions_channel_listening",
    description="PG has a backend listening on chat_actions_channel",
)
def check_pg_listen_notify() -> Finding:
    try:
        from sibyl.db import get_db
    except Exception as exc:
        return Finding(
            surface="pg/listen_notify",
            check_id="chat_actions_channel_listening",
            severity="warn",
            ok=False,
            summary=f"sibyl.db import failed: {type(exc).__name__}",
            actual=str(exc)[:200],
        )

    try:
        with get_db().get_connection() as c, c.cursor() as cur:
            cur.execute(
                "SELECT pid, query FROM pg_stat_activity "
                "WHERE state = 'idle' AND query LIKE 'LISTEN%'"
            )
            listeners = cur.fetchall()
    except Exception as exc:
        return Finding(
            surface="pg/listen_notify",
            check_id="chat_actions_channel_listening",
            severity="warn",
            ok=False,
            summary=f"pg_stat_activity probe failed: {type(exc).__name__}",
            actual=str(exc)[:200],
        )

    # Real channel names per source-of-truth:
    #   - "chat_actions" — ChatActionsListener (notify_listener.py)
    #   - "sibyl_settlement" + "sibyl_cross_domain" — PgEventBus listener
    # The audit pre-fix expected "sibyl_events" which never existed as
    # a channel name; the actual NOTIFY-on-INSERT trigger may write to
    # a column-named channel but the listener subscribes to the two above.
    expected_channels = ["chat_actions", "sibyl_settlement", "sibyl_cross_domain"]
    found: list[str] = []
    for _, query in listeners:
        for ch in expected_channels:
            if ch in (query or ""):
                found.append(ch)

    missing = [c for c in expected_channels if c not in found]
    if missing:
        return Finding(
            surface="pg/listen_notify",
            check_id="chat_actions_channel_listening",
            severity="warn",
            ok=False,
            summary=f"{len(missing)} expected LISTEN channel(s) absent",
            expected=f"backends listening on: {expected_channels}",
            actual=f"found: {sorted(set(found))}",
            detail={"missing_channels": missing},
            remediation=(
                "restart sibyl-dashboard.service (the listener thread runs in "
                "the dashboard process) and check ChatActionsListener / PgEventBus init"
            ),
        )

    return Finding(
        surface="pg/listen_notify",
        check_id="chat_actions_channel_listening",
        severity="info",
        ok=True,
        summary=f"all {len(expected_channels)} expected LISTEN channels active",
    )


# ─── cron/consumer ───────────────────────────────────────────────────────


@register_check(
    surface="cron/consumer",
    check_id="chatops_consumer_recent_log",
    description="12-chatops-consumer.sh log mtime is recent (<5min)",
)
def check_chatops_consumer_log() -> Finding:
    log_path = Path("/home/sibyl/claude-routines/logs")
    log_path = Path(os.environ.get("SIBYL_AUDIT_CHATOPS_LOG_DIR", str(log_path)))
    if not log_path.is_dir():
        return Finding(
            surface="cron/consumer",
            check_id="chatops_consumer_recent_log",
            severity="info",
            ok=True,
            summary=f"{log_path} not present (off-host)",
        )

    candidates = sorted(log_path.glob("*chatops-consumer*.log"))
    if not candidates:
        return Finding(
            surface="cron/consumer",
            check_id="chatops_consumer_recent_log",
            severity="warn",
            ok=False,
            summary="no chatops-consumer logs in log dir",
            expected=f"at least one *chatops-consumer*.log in {log_path}",
            actual="0 files",
            remediation=(
                "verify `12-chatops-consumer.sh` is firing via cron/timer "
                "(it should run every minute)"
            ),
        )

    latest = max(candidates, key=lambda p: p.stat().st_mtime)
    age_s = datetime.now(UTC).timestamp() - latest.stat().st_mtime
    if age_s > 300:  # 5 min
        return Finding(
            surface="cron/consumer",
            check_id="chatops_consumer_recent_log",
            severity="warn",
            ok=False,
            summary=f"latest chatops-consumer log {age_s/60:.1f}min old",
            expected="< 5 min",
            actual=f"{age_s/60:.1f} min ({latest.name})",
            remediation="cron/timer for 12-chatops-consumer.sh has stalled",
        )

    return Finding(
        surface="cron/consumer",
        check_id="chatops_consumer_recent_log",
        severity="info",
        ok=True,
        summary=f"chatops-consumer fresh ({age_s:.0f}s ago)",
    )


# ─── monitoring/heartbeat (re-uses DashboardDataReader) ──────────────────


@register_check(
    surface="monitoring/heartbeat",
    check_id="process_health_no_stale",
    description="DashboardDataReader.read_process_health reports no STALE services",
)
def check_process_health_no_stale() -> Finding:
    try:
        from sibyl.monitoring.ops_dashboard import DashboardDataReader
    except Exception as exc:
        return Finding(
            surface="monitoring/heartbeat",
            check_id="process_health_no_stale",
            severity="warn",
            ok=False,
            summary=f"DashboardDataReader import failed: {type(exc).__name__}",
            actual=str(exc)[:300],
        )

    try:
        reader = DashboardDataReader(project_root=Path("."))
        health = reader.read_process_health()
    except Exception as exc:
        return Finding(
            surface="monitoring/heartbeat",
            check_id="process_health_no_stale",
            severity="warn",
            ok=False,
            summary=f"read_process_health raised: {type(exc).__name__}",
            actual=str(exc)[:300],
        )

    services = health.get("services") or []
    stale = [
        s.get("name", "?") for s in services
        if s.get("active_state") == "failed" or s.get("sub_state") in ("failed", "dead")
    ]
    if stale:
        return Finding(
            surface="monitoring/heartbeat",
            check_id="process_health_no_stale",
            severity="warn",
            ok=False,
            summary=f"{len(stale)} sibyl service(s) in failed/dead state",
            expected="no failed services",
            actual=", ".join(stale[:5]),
            detail={"failed_services": stale},
            remediation="investigate via `systemctl --user status <unit>` + `journalctl --user -u <unit>`",
        )

    return Finding(
        surface="monitoring/heartbeat",
        check_id="process_health_no_stale",
        severity="info",
        ok=True,
        summary=f"all {len(services)} sibyl-* services healthy",
    )


# ─── monitoring/anomaly_ratelimit ────────────────────────────────────────


@register_check(
    surface="monitoring/anomaly_ratelimit",
    check_id="anomaly_subscriber_ratelimit_persisted",
    description=(
        "anomaly subscriber rate-limit state is persisted (not lost on restart). "
        "Without persistence, a dashboard restart clears the 50/day cap, allowing "
        "a burst of 50 tickets after recovery."
    ),
)
def check_anomaly_ratelimit_persisted() -> Finding:
    # Walk for any state file the anomaly subscriber writes; this is a
    # best-effort heuristic search since the implementation may use any
    # of: PG, sqlite, jsonl, or in-memory only.
    candidates = [
        Path("data/anomaly_ratelimit.json"),
        Path("data/anomaly_ratelimit.sqlite"),
        Path("/tmp/sibyl-anomaly-ratelimit.state"),
    ]
    for c in candidates:
        if c.exists():
            return Finding(
                surface="monitoring/anomaly_ratelimit",
                check_id="anomaly_subscriber_ratelimit_persisted",
                severity="info",
                ok=True,
                summary=f"rate-limit state persisted at {c}",
            )

    # Fallback: check that the source code references a persistence path at all.
    try:
        src = Path("src/sibyl/learning/anomaly_to_ticket.py").read_text()
    except Exception:
        return Finding(
            surface="monitoring/anomaly_ratelimit",
            check_id="anomaly_subscriber_ratelimit_persisted",
            severity="info",
            ok=True,
            summary="anomaly_to_ticket source not on disk (off-host)",
        )

    has_persistence = any(
        kw in src for kw in ("ratelimit_path", "ratelimit_state", "ratelimit.json", "_load_state", "_save_state")
    )
    if has_persistence:
        return Finding(
            surface="monitoring/anomaly_ratelimit",
            check_id="anomaly_subscriber_ratelimit_persisted",
            severity="info",
            ok=True,
            summary="anomaly subscriber appears to persist rate-limit state (heuristic match)",
        )

    return Finding(
        surface="monitoring/anomaly_ratelimit",
        check_id="anomaly_subscriber_ratelimit_persisted",
        severity="warn",
        ok=False,
        summary="anomaly subscriber rate-limit appears in-memory-only",
        expected="rate-limit counter persisted across restarts",
        actual="no persistence keyword found in anomaly_to_ticket.py",
        remediation=(
            "add a JSON state file or PG-backed counter so a dashboard "
            "restart doesn't reset the 50/day cap"
        ),
    )
