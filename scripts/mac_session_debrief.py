#!/usr/bin/env python3
"""Mac-side Claude Code session-end debrief writer.

Invoked from a ``Stop`` hook in ``~/.claude/settings.json`` at the end
of each session. Captures a structured snapshot of what the session
worked on, posts it to the cross-side ``lessons`` store via the
portal write endpoint, and falls back to a local ``debrief.md`` if
the portal is unreachable.

Why portal-write rather than direct PG: Mac doesn't have devdb01
credentials by default. The portal endpoint requires only the
dashboard bearer token + API key, both of which sit in
``~/.config/sibyl/dashboard_token`` (mode 600) or env vars.

Hook config (paste into ``~/.claude/settings.json``):

    {
      "hooks": {
        "Stop": [
          {
            "command": "/Users/dro/rice/sibyl/scripts/mac_session_debrief.py",
            "timeout_ms": 5000
          }
        ]
      }
    }

The script is intentionally synchronous, sub-1s (no LLM calls), and
silent on success — the Stop hook fires after the session is already
done, so verbose output would just clutter the Claude Code UI.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("mac_session_debrief")

PORTAL_BASE = os.environ.get("SIBYL_DASHBOARD_BASE_URL", "https://sibyl.oldham.io")
PROJECT_ROOT = Path("/Users/dro/rice/sibyl")
SESSIONS_ROOT = Path.home() / ".claude/projects/-Users-dro-rice-sibyl/sessions"
TOKEN_FILE = Path.home() / ".config/sibyl/dashboard_token"

# Window-of-interest: how far back to consider commits "this session's"
SESSION_WINDOW_HOURS = 6


def _resolve_token() -> tuple[str | None, str | None]:
    """Read bearer + X-API-Key from env or the mode-600 token file.

    Token file format (one per line):
        SIBYL_DASHBOARD_TOKEN=...
        SIBYL_DASHBOARD_OPENCLAW_KEY=...

    Returns (bearer, api_key). Either may be None if unconfigured.
    """
    bearer = os.environ.get("SIBYL_DASHBOARD_TOKEN")
    api_key = os.environ.get("SIBYL_DASHBOARD_OPENCLAW_KEY") or os.environ.get(
        "SIBYL_DASHBOARD_ADMIN_KEY"
    )
    if (bearer and api_key) or not TOKEN_FILE.is_file():
        return bearer, api_key
    try:
        for line in TOKEN_FILE.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip().strip("'\"")
            if key == "SIBYL_DASHBOARD_TOKEN" and not bearer:
                bearer = val
            elif (
                key
                in (
                    "SIBYL_DASHBOARD_OPENCLAW_KEY",
                    "SIBYL_DASHBOARD_ADMIN_KEY",
                )
                and not api_key
            ):
                api_key = val
    except OSError:
        pass
    return bearer, api_key


def _git(args: list[str]) -> str:
    """Run a git command in the project root, return stdout (or ''). Best-effort."""
    try:
        out = subprocess.run(
            ["git", *args],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        return out.stdout.strip() if out.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _recent_commits(hours: int = SESSION_WINDOW_HOURS) -> list[dict[str, str]]:
    """Last N hours of commits as ``[{sha, subject}, ...]``."""
    out = _git(["log", f"--since={hours} hours ago", "--pretty=%h%x09%s"])
    commits: list[dict[str, str]] = []
    for line in out.splitlines():
        if "\t" in line:
            sha, subject = line.split("\t", 1)
            commits.append({"sha": sha, "subject": subject})
    return commits


def _files_touched(hours: int = SESSION_WINDOW_HOURS) -> list[str]:
    """Files modified in the recent commit window (deduped)."""
    out = _git(
        [
            "log",
            f"--since={hours} hours ago",
            "--name-only",
            "--pretty=format:",
        ]
    )
    seen = set()
    files: list[str] = []
    for line in out.splitlines():
        line = line.strip()
        if not line or line in seen:
            continue
        seen.add(line)
        files.append(line)
    return files[:50]  # cap so the JSONB stays reasonable


def _branch() -> str:
    return _git(["rev-parse", "--abbrev-ref", "HEAD"]) or "(detached)"


def _git_status_summary() -> dict[str, int]:
    """Untracked + modified counts via ``git status --porcelain``."""
    out = _git(["status", "--porcelain"])
    counts = {"modified": 0, "added": 0, "untracked": 0}
    for line in out.splitlines():
        if not line:
            continue
        prefix = line[:2]
        if prefix.startswith("??"):
            counts["untracked"] += 1
        elif "M" in prefix:
            counts["modified"] += 1
        elif "A" in prefix:
            counts["added"] += 1
    return counts


def _latest_session_id() -> str | None:
    """Find the newest session dir under ~/.claude/projects/.../sessions/."""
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


def build_debrief() -> dict[str, Any]:
    """Assemble the lesson row payload."""
    commits = _recent_commits()
    files = _files_touched()
    branch = _branch()
    status = _git_status_summary()
    session_id = _latest_session_id()

    if commits:
        # Headline = subject of most recent commit, truncated
        first = commits[0]["subject"]
        summary = (first[:120] + "…") if len(first) > 120 else first
    elif files:
        summary = f"session touched {len(files)} files (no commits)"
    else:
        summary = "session ended (no commits, no working-tree changes)"

    return {
        "source": "mac:claude-code",
        "kind": "session_debrief",
        "domain": "infra",  # default; future versions can infer from files_touched
        "summary": summary,
        "detail": {
            "branch": branch,
            "commit_count": len(commits),
            "commits": commits[:20],
            "files_touched_count": len(files),
            "files_touched_sample": files[:20],
            "git_status": status,
            "host": socket.gethostname(),
            "ended_at": datetime.now(UTC).isoformat(),
        },
        "links": {
            "session_id": session_id,
            "branch": branch,
        },
    }


def post_to_portal(payload: dict[str, Any]) -> int | None:
    """POST the debrief to the portal lessons endpoint. Returns lesson_id."""
    try:
        import urllib.error
        import urllib.request
    except ImportError:
        return None
    bearer, api_key = _resolve_token()
    if not bearer or not api_key:
        return None
    url = f"{PORTAL_BASE.rstrip('/')}/api/portal/lessons"
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"Bearer {bearer}")
    req.add_header("X-API-Key", api_key)
    try:
        with urllib.request.urlopen(req, timeout=4) as resp:  # noqa: S310 — known URL
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError):
        return None
    return data.get("lesson_id") if data.get("ok") else None


def write_local_fallback(payload: dict[str, Any], session_id: str | None) -> Path:
    """Append the debrief as JSON to a session-scoped file."""
    sid = session_id or "unknown"
    out_dir = SESSIONS_ROOT / sid
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "debrief.jsonl"
    with out_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(payload, default=str) + "\n")
    return out_path


def main() -> int:
    payload = build_debrief()
    lesson_id = post_to_portal(payload)
    if lesson_id is not None:
        # Silent on success — Stop hooks should be quiet.
        return 0
    # Fallback: local file. Print one stderr line so the operator can
    # tail it if they want.
    fallback = write_local_fallback(payload, payload["links"]["session_id"])
    print(f"[mac-session-debrief] portal unreachable, wrote {fallback}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
