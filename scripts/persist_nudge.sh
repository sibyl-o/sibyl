#!/usr/bin/env bash
# persist-nudge (Hermes booster H) — flag unrecorded learnings at session end.
#
# Hermes nudges itself to persist knowledge it picked up during a session.
# Sibyl's analog: at Stop, surface two cheap signals that something worth
# recording happened but wasn't captured:
#
#   1. Recent kill-switch investigations (KSI response artifacts touched in
#      the last 24h) with no fresher playbook export → suggest running the
#      playbook synthesizer so the resolution becomes reusable procedure.
#   2. Commits since the last lessons write → suggest a session debrief.
#
# Advisory only: prints a short nudge to stdout and ALWAYS exits 0 (a Stop
# hook must never block the session). Pure shell + git/find — no DB needed.

set -u
ROOT="${CLAUDE_PROJECT_DIR:-$(git rev-parse --show-toplevel 2>/dev/null || pwd)}"
cd "$ROOT" 2>/dev/null || exit 0

KSI_DIR="data/kill_switch_investigations"
SKILLS_DIR="skills"
nudges=()

# 1. Recent KSI investigations without a fresher playbook export.
if [ -d "$KSI_DIR" ]; then
    recent_ksi=$(find "$KSI_DIR" -name '*.response.md' -mtime -1 2>/dev/null | wc -l | tr -d ' ')
    if [ "${recent_ksi:-0}" -gt 0 ]; then
        newest_ksi=$(find "$KSI_DIR" -name '*.response.md' -mtime -1 -printf '%T@\n' 2>/dev/null | sort -nr | head -1)
        newest_skill=$(find "$SKILLS_DIR" -path '*playbook-*/SKILL.md' -printf '%T@\n' 2>/dev/null | sort -nr | head -1)
        if [ -z "${newest_skill:-}" ] || awk "BEGIN{exit !(${newest_ksi:-0} > ${newest_skill:-0})}"; then
            nudges+=("• ${recent_ksi} kill-switch investigation(s) in the last 24h with no fresher playbook — run: python scripts/playbook_synthesis.py")
        fi
    fi
fi

# 2. Commits in the last 24h (suggest a session debrief lesson).
if git rev-parse --git-dir >/dev/null 2>&1; then
    recent_commits=$(git log --since='24 hours ago' --oneline 2>/dev/null | wc -l | tr -d ' ')
    if [ "${recent_commits:-0}" -ge 3 ]; then
        nudges+=("• ${recent_commits} commits in the last 24h — consider recording a session_debrief lesson (LessonsStore / POST /api/portal/lessons)")
    fi
fi

if [ "${#nudges[@]}" -gt 0 ]; then
    echo "persist-nudge: unrecorded learnings detected —"
    printf '%s\n' "${nudges[@]}"
fi
exit 0
