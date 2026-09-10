#!/usr/bin/env bash
# Fail if the LEGACY Serena plans folder has been recreated on THIS machine.
#
# 2026-09-09 (PR #2168) moved `.serena/memories/plans/` under Serena's ignored
# `_archive/` pattern so 33 legacy plan files stop loading into every session.
# The WRITER that used to fill that folder is a MACHINE-LOCAL hook
# (`~/.claude/hooks/_archive_plan_lib.sh`, fired on PostToolUse(ExitPlanMode)),
# which the repo cannot update. On any machine whose hook still points at the
# old path, the next plan exit silently recreates the un-ignored folder and the
# context-size win reverts — per machine, with nothing to notice it.
#
# SCOPE: this is a developer push-time guard over the WORKING TREE (the harm is
# local: untracked files under that path load into every session on this
# machine, whether or not they are ever committed). It runs from `just pre-push`
# and from the installed native pre-push hook. gmk never runs pre-push and has
# no plan-writing hook (verified 2026-09-10); it is out of scope here.
#
# Exit 0: folder absent, or a directory holding no files.
# Exit 1: files present → read the message; it distinguishes the cases.
# Bypass for a DELIBERATE local folder (per command, never exported):
#   SIBYL_SKIP_LEGACY_PLANS_CHECK=1 just pre-push

set -uo pipefail

if [ "${SIBYL_SKIP_LEGACY_PLANS_CHECK:-0}" = "1" ]; then
    echo "check-legacy-plans-dir: skipped (SIBYL_SKIP_LEGACY_PLANS_CHECK=1)"
    exit 0
fi

repo_root=$(cd "$(dirname "$0")/.." && pwd -P)
legacy="$repo_root/.serena/memories/plans"
archive="$repo_root/.serena/memories/_archive/plans"

if [ -L "$legacy" ]; then
    target=$(readlink "$legacy")
    cat >&2 <<EOF
check-legacy-plans-dir: FAIL — .serena/memories/plans is a SYMLINK (→ $target)

  A symlink keeps an old hook "working" but also keeps every plan it points at
  loading into every session. Do NOT git mv or rm -rf through it (that would move
  or delete the target). Remove the link itself:   rm .serena/memories/plans
  then point ~/.claude/hooks/_archive_plan_lib.sh at .serena/memories/_archive/plans/.
EOF
    exit 1
fi

if [ ! -e "$legacy" ]; then
    echo "check-legacy-plans-dir: ok (no legacy .serena/memories/plans/)"
    exit 0
fi

if [ ! -d "$legacy" ]; then
    echo "check-legacy-plans-dir: FAIL — .serena/memories/plans exists but is not a directory" >&2
    exit 1
fi

# Do NOT silence find: an unreadable folder must not read as "empty → ok".
if ! listing=$(find "$legacy" -type f 2>&1); then
    echo "check-legacy-plans-dir: FAIL — cannot inspect $legacy:" >&2
    echo "$listing" >&2
    exit 1
fi
count=$(printf '%s\n' "$listing" | sed '/^$/d' | wc -l | tr -d ' ')
if [ "$count" -eq 0 ]; then
    echo "check-legacy-plans-dir: ok (legacy folder exists but holds no files — safe to rmdir)"
    exit 0
fi

tracked=$(git -C "$repo_root" ls-files -- .serena/memories/plans 2>/dev/null | wc -l | tr -d ' ')
cat >&2 <<EOF
check-legacy-plans-dir: FAIL — $count file(s) in the LEGACY .serena/memories/plans/ ($tracked tracked by git)

  That folder was archived to .serena/memories/_archive/plans/ (PR #2168) so it stops
  loading into every session. Something recreated it. Pick the case that applies:

  1. A machine-local hook still writes there (the usual cause). Point
       ~/.claude/hooks/_archive_plan_lib.sh   (serena_plans=".../.serena/memories/plans")
     at .serena/memories/_archive/plans/ — writes go to _archive only.
     Then move the recreated files. They are almost always UNTRACKED, so use mv, not git mv:
       mv -n .serena/memories/plans/*.md .serena/memories/_archive/plans/ && rmdir .serena/memories/plans
     (-n refuses to overwrite an archived plan of the same name; resolve those by hand.
      Only \`git add .serena/memories/_archive/plans\` if you actually want them committed.)

  2. The files are duplicates of ones already under _archive/plans/:
       rm -rf .serena/memories/plans

  3. You keep local notes there on purpose. This path is reserved repo-wide; use another
     (e.g. .serena/memories/notes/), or for this one push:
       SIBYL_SKIP_LEGACY_PLANS_CHECK=1 just pre-push

  Live implementation plans live in docs/superpowers/plans/ — never under _archive/.
EOF
exit 1
