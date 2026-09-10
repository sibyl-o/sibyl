#!/usr/bin/env bash
# Fail if the LEGACY Serena plans folder has been recreated.
#
# 2026-09-09 (PR #2168) moved `.serena/memories/plans/` under Serena's ignored
# `_archive/` pattern so 33 legacy plan files stop loading into every session.
# The WRITER that used to fill that folder is a MACHINE-LOCAL hook
# (`~/.claude/hooks/_archive_plan_lib.sh`, fired on PostToolUse(ExitPlanMode)),
# which the repo cannot update. On any machine whose hook still points at the
# old path, the next plan exit silently recreates the un-ignored folder and the
# context-size win reverts — per machine, with nothing to notice it.
#
# This guard turns that silent regression into a loud one at push time.
# It is deliberately strict (a non-empty legacy folder is a FAIL), because the
# fix is one line in the hook and the cost of the regression is every session.
#
# Exit 0: folder absent or empty.  Exit 1: folder holds files → fix the hook,
# move the files under `_archive/plans/`, push again.

set -uo pipefail

repo_root=$(cd "$(dirname "$0")/.." && pwd -P)
legacy="$repo_root/.serena/memories/plans"

if [ ! -d "$legacy" ]; then
    echo "check-legacy-plans-dir: ok (no legacy .serena/memories/plans/)"
    exit 0
fi

count=$(find "$legacy" -type f -name '*.md' 2>/dev/null | wc -l | tr -d ' ')
if [ "$count" -eq 0 ]; then
    echo "check-legacy-plans-dir: ok (legacy folder exists but is empty — safe to rmdir)"
    exit 0
fi

cat >&2 <<EOF
check-legacy-plans-dir: FAIL — $count plan file(s) in the LEGACY .serena/memories/plans/

  That folder was archived to .serena/memories/_archive/plans/ (PR #2168) so it stops
  loading into every session. Something recreated it — almost always a machine-local
  hook still writing to the old path:

    ~/.claude/hooks/_archive_plan_lib.sh   (look for: serena_plans=".../.serena/memories/plans")

  Fix: point the hook at .serena/memories/_archive/plans/ (keep a legacy fallback),
  then:  git mv .serena/memories/plans/*.md .serena/memories/_archive/plans/ && rmdir .serena/memories/plans
EOF
exit 1
