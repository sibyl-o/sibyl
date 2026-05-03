#!/usr/bin/env bash
# 15-cross-side-digest — daily summary of what mac:% sessions learned.
#
# Read-only on mac sessions; writes one kind=manual lesson per run with
# source=auto:cross-side-digest summarizing the last 24h of mac-side
# session_debriefs. The next morning's gmk routines + the daily ops
# digest both pick up this lesson via list_recent.
#
# Why: completes the cross-side knowledge loop. mac_session_start.py
# brings gmk learnings TO the mac side; this brings mac session work
# BACK to the gmk side, so the synthesizer + agents have full context.
#
# Cron: daily 07:00 UTC (before the daily ops digest at 13:00 UTC, so
# the digest itself can reference the cross-side summary).

set -euo pipefail
export PATH="$HOME/.local/bin:/home/sibyl/.nvm/versions/node/v24.15.0/bin:$PATH"
export ROUTINE=15-cross-side-digest

LOGDIR=/home/sibyl/claude-routines/logs
mkdir -p "$LOGDIR"
LOG="$LOGDIR/$ROUTINE-$(date -u +%FT%H).log"

cd /home/sibyl/sibyl
log() { printf '[%s] %s\n' "$(date -u +%FT%T)" "$*" >> "$LOG"; }
log "starting cross-side digest"

# Pull mac session_debrief lessons from the last 24h via the LessonsStore
# (server-side; no portal HTTP hop needed since we're already on the gmk
# side). 100-row cap is plenty — typical day produces 1-5 mac sessions.
DIGEST_OUT=$(/home/sibyl/sibyl/.venv/bin/python <<'PYEOF'
import json
import sys

from sibyl.learning.lessons import LessonsStore

store = LessonsStore()
rows = store.list_recent(
    kinds=["session_debrief"],
    sources=["mac:%"],
    days=1,
    limit=100,
)
if not rows:
    print(json.dumps({"empty": True}))
    sys.exit(0)

# Compose a summary structure.
sessions = []
for r in rows:
    d = r.to_dict()
    detail = d.get("detail") or {}
    sessions.append(
        {
            "id": d["id"],
            "ts": d["created_at"],
            "summary": (d.get("summary") or "")[:200],
            "branch": detail.get("branch"),
            "commit_count": detail.get("commit_count", 0),
            "files_touched": len(detail.get("files_touched_sample") or []),
        }
    )

# Headline: the most-recent commit subject if present.
top = sessions[0]
headline = top["summary"] or "mac session activity recorded"

# One-line aggregate stats.
total_commits = sum(s["commit_count"] or 0 for s in sessions)
total_files = sum(s["files_touched"] or 0 for s in sessions)
branches = sorted({s["branch"] for s in sessions if s["branch"]})

result = {
    "empty": False,
    "headline": headline,
    "n_sessions": len(sessions),
    "total_commits": total_commits,
    "total_files_touched": total_files,
    "branches": branches[:8],
    "session_ids": [s["id"] for s in sessions[:10]],
    "session_summaries": [s["summary"] for s in sessions[:10]],
}
print(json.dumps(result))
PYEOF
)

EMPTY=$(echo "$DIGEST_OUT" | /home/sibyl/sibyl/.venv/bin/python -c "import json,sys; print(json.load(sys.stdin).get('empty', True))")
if [ "$EMPTY" = "True" ]; then
    log "no mac sessions in last 24h; skipping"
    ROUTINE_SUMMARY=""  # silent skip via _lib_lessons
else
    HEADLINE=$(echo "$DIGEST_OUT" | /home/sibyl/sibyl/.venv/bin/python -c "import json,sys; print(json.load(sys.stdin)['headline'])")
    N_SESS=$(echo "$DIGEST_OUT" | /home/sibyl/sibyl/.venv/bin/python -c "import json,sys; print(json.load(sys.stdin)['n_sessions'])")
    N_COMMITS=$(echo "$DIGEST_OUT" | /home/sibyl/sibyl/.venv/bin/python -c "import json,sys; print(json.load(sys.stdin)['total_commits'])")
    ROUTINE_SUMMARY="cross-side: $N_SESS mac sessions / $N_COMMITS commits / latest: ${HEADLINE:0:100}"
    ROUTINE_DETAIL_JSON="$DIGEST_OUT"
    LESSON_DOMAIN="infra"
    log "summary: $ROUTINE_SUMMARY"
fi

# Override the lesson source so it's clearly auto-actor, not a routine_outcome.
# Use the generic emitter instead of routine_outcome.
if [ -n "$ROUTINE_SUMMARY" ]; then
    /home/sibyl/sibyl/.venv/bin/python <<PYEOF || log "lesson write failed"
import json
from sibyl.learning.lessons import LessonsStore

LessonsStore().write(
    source="auto:cross-side-digest",
    kind="manual",
    domain="infra",
    summary="""$ROUTINE_SUMMARY""",
    detail=json.loads("""$ROUTINE_DETAIL_JSON"""),
)
PYEOF
    log "wrote lesson"
fi

log "done"
