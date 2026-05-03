#!/usr/bin/env python3
"""Mac-side Claude Code SessionStart context preamble writer.

The complement to ``mac_session_debrief.py`` (Stop hook): instead of
writing what the session learned, this writes what was learned *since
the last session* — gmk-side routine outcomes, recent EXPLAIN
consumer findings, and the last few mac-side session_debriefs.

The output is a Markdown file dropped into the session dir. The
operator can read it manually, or paste it into a first-prompt
context, or wire a SessionStart hook that auto-prepends it.

Hook config (paste into ``~/.claude/settings.json``):

    {
      "hooks": {
        "SessionStart": [
          {
            "command": "/Users/dro/rice/sibyl/scripts/mac_session_start.py",
            "timeout_ms": 5000
          }
        ]
      }
    }

Sub-1s, synchronous, silent on success. Network calls only — no Claude
CLI subprocess (this is itself the start of the session, so there's
nothing to ask yet).

Why this matters: closes the cross-side knowledge gap. Mac sessions
and gmk routines previously didn't see each other's recent work, so
the operator would re-discover something the gmk synthesizer or
EXPLAIN consumer already wrote up.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("mac_session_start")

PORTAL_BASE = os.environ.get("SIBYL_DASHBOARD_BASE_URL", "https://sibyl.oldham.io")
SESSIONS_ROOT = Path.home() / ".claude/projects/-Users-dro-rice-sibyl/sessions"
TOKEN_FILE = Path.home() / ".config/sibyl/dashboard_token"

REQUEST_TIMEOUT_S = 4
WINDOW_DAYS = 2


def _resolve_token() -> tuple[str | None, str | None]:
    """Same shape as mac_session_debrief._resolve_token (env first, file fallback)."""
    bearer = os.environ.get("SIBYL_DASHBOARD_TOKEN")
    api_key = os.environ.get("SIBYL_DASHBOARD_OPENCLAW_KEY") or os.environ.get(
        "SIBYL_DASHBOARD_ADMIN_KEY"
    )
    if (bearer and api_key) or not TOKEN_FILE.is_file():
        return bearer, api_key
    try:
        for line in TOKEN_FILE.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip().strip("'\"")
            if key == "SIBYL_DASHBOARD_TOKEN" and not bearer:
                bearer = val
            elif (
                key in ("SIBYL_DASHBOARD_OPENCLAW_KEY", "SIBYL_DASHBOARD_ADMIN_KEY") and not api_key
            ):
                api_key = val
    except OSError:
        pass
    return bearer, api_key


def _get_lessons(
    *,
    bearer: str,
    api_key: str,
    days: int,
    kind: str | None = None,
    source: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """GET /api/portal/lessons with the given filter; returns at most `limit` rows."""
    params: dict[str, Any] = {"days": days, "limit": limit}
    if kind:
        params["kind"] = kind
    if source:
        params["source"] = source
    url = f"{PORTAL_BASE}/api/portal/lessons?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {bearer}",
            "X-API-Key": api_key,
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as resp:
            data = json.load(resp)
    except (urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError, TimeoutError):
        return []
    return list(data.get("lessons", []))[:limit]


def _format_section(title: str, rows: list[dict[str, Any]], cap: int = 5) -> str:
    """Format ``rows`` as a tidy markdown bullet list. Empty if no rows."""
    if not rows:
        return ""
    lines = [f"### {title}", ""]
    for r in rows[:cap]:
        ts = (r.get("created_at") or "")[:16].replace("T", " ")
        domain = r.get("domain") or "?"
        summary = (r.get("summary") or "")[:140]
        conf = r.get("confidence")
        conf_s = f" (conf={conf:.2f})" if isinstance(conf, (int, float)) else ""
        lines.append(f"- `{ts}` [{domain}]{conf_s} {summary}")
    if len(rows) > cap:
        lines.append(f"- … +{len(rows) - cap} more")
    lines.append("")
    return "\n".join(lines)


def build_preamble() -> str:
    """Compose the markdown preamble. Empty string when portal unreachable / no token."""
    bearer, api_key = _resolve_token()
    if not bearer or not api_key:
        return ""

    # 1. gmk-side routine outcomes (last 2 days, "what the gmk side learned")
    gmk_outcomes = _get_lessons(
        bearer=bearer,
        api_key=api_key,
        days=WINDOW_DAYS,
        kind="routine_outcome",
        source="gmk:%",
        limit=10,
    )

    # 2. EXPLAIN consumer findings (last 2 days, "what auto-RCAed our losses")
    explain_lessons = _get_lessons(
        bearer=bearer,
        api_key=api_key,
        days=WINDOW_DAYS,
        source="auto:explain-consumer",
        limit=10,
    )

    # 3. Recent synthesis lessons (cross-side aggregation, last 7 days)
    synth = _get_lessons(
        bearer=bearer,
        api_key=api_key,
        days=7,
        kind="synthesis",
        limit=3,
    )

    # 4. Anomalies that escalated to research_queue tickets (last 2 days,
    #    triage agent output — what the autopilot wants the operator to know)
    anomaly_triage = _get_lessons(
        bearer=bearer,
        api_key=api_key,
        days=WINDOW_DAYS,
        source="gmk:anomaly-triage",
        limit=10,
    )

    # 5. Last mac session_debriefs (continuity from prior sessions)
    prior_mac = _get_lessons(
        bearer=bearer,
        api_key=api_key,
        days=WINDOW_DAYS,
        kind="session_debrief",
        source="mac:%",
        limit=5,
    )

    # No content at all → return empty preamble; SessionStart hook should
    # not produce noise when there's nothing to share.
    if not any([gmk_outcomes, explain_lessons, synth, anomaly_triage, prior_mac]):
        return ""

    parts: list[str] = []
    parts.append(f"# Cross-side context — {datetime.now(UTC).strftime('%Y-%m-%d %H:%M UTC')}")
    parts.append("")
    parts.append(
        "*Sibyl flywheel updates from the gmk side and auto-actors since your last session. "
        "Read top-down to seed your mental model before diving in.*"
    )
    parts.append("")

    parts.append(_format_section("Recent synthesis (7d)", synth, cap=3))
    parts.append(
        _format_section("Auto-RCA findings (EXPLAIN consumer, 2d)", explain_lessons, cap=5)
    )
    parts.append(_format_section("Anomaly triage verdicts (2d)", anomaly_triage, cap=5))
    parts.append(_format_section("gmk routine outcomes (2d)", gmk_outcomes, cap=5))
    parts.append(_format_section("Prior Mac sessions (2d)", prior_mac, cap=3))

    return "\n".join(p for p in parts if p)


def _latest_session_id() -> str | None:
    if not SESSIONS_ROOT.is_dir():
        return None
    try:
        entries = [p for p in SESSIONS_ROOT.iterdir() if p.is_dir() and not p.name.startswith(".")]
        if not entries:
            return None
        entries.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return entries[0].name
    except OSError:
        return None


def write_preamble(preamble: str) -> Path | None:
    """Write to <session>/preamble.md. Returns the path or None if no session dir."""
    if not preamble:
        return None
    session_id = _latest_session_id()
    if session_id is None:
        # Hook fired before the session dir exists; write to a known fallback.
        fallback = SESSIONS_ROOT / ".latest-preamble.md"
        fallback.parent.mkdir(parents=True, exist_ok=True)
        fallback.write_text(preamble)
        return fallback
    target = SESSIONS_ROOT / session_id / "preamble.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(preamble)
    return target


def main() -> int:
    try:
        preamble = build_preamble()
    except Exception:  # noqa: BLE001 — Stop-hook-style: never block session start
        return 0
    if not preamble:
        return 0
    try:
        write_preamble(preamble)
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
