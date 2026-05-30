#!/usr/bin/env bash
# Retire the two LEGACY global session guards, leaving _claude_git_pretool.sh
# (PreToolUse, project-scoped) as the single enforcement layer.
#
# WHY: by 2026-05-30 the protection split across three overlapping hooks with
# three different escape vars — confusing and partly redundant:
#   - ~/.claude/hooks/sibyl-branch-guard.sh   (PreToolUse, SIBYL_BRANCH_GUARD_DISABLE)
#       session-pin sentinel + "don't commit to main". SUBSUMED by the
#       hardened _claude_git_pretool.sh (main checkout is now fully read-only,
#       branch-agnostic) + the worktree-default `sibyl` alias.
#   - ~/.claude/hooks/sibyl-session-enter-guard.sh (SessionStart, SIBYL_SESSION_ENTER_GUARD_DISABLE)
#       soft main-checkout claim. SessionStart can't block; the PreToolUse
#       guard makes the main checkout read-only regardless.
# After this, the model is: ONE guard (_claude_git_pretool.sh) + TWO vars
# (SIBYL_SESSION_GUARD_DISABLE master kill, SIBYL_ALLOW_MAIN_GIT targeted).
#
# RUN THIS ONLY AFTER the session-isolation PR merges to main and your main
# checkout has pulled it (so the hardened pretool is live first — no gap).
#
# Idempotent + reversible: backs up settings.json and archives (not deletes)
# the scripts.
set -euo pipefail

SETTINGS="$HOME/.claude/settings.json"
HOOKS="$HOME/.claude/hooks"
ts="$(date -u +%Y%m%dT%H%M%SZ)"

command -v jq >/dev/null 2>&1 || { echo "retire: jq required" >&2; exit 1; }
[ -f "$SETTINGS" ] || { echo "retire: $SETTINGS not found" >&2; exit 1; }

echo "── retiring legacy sibyl session guards ──"

# 1. Remove the two registrations from settings.json (keep all others).
backup="$SETTINGS.bak-$ts"
cp "$SETTINGS" "$backup"
new=$(jq '
  .hooks.PreToolUse  = [ (.hooks.PreToolUse  // [])[] | select( any(.hooks[]?; (.command // "") | test("sibyl-branch-guard"))        | not ) ]
| .hooks.SessionStart = [ (.hooks.SessionStart // [])[] | select( any(.hooks[]?; (.command // "") | test("sibyl-session-enter-guard")) | not ) ]
' "$SETTINGS")

if printf '%s' "$new" | jq empty 2>/dev/null; then
    printf '%s\n' "$new" > "$SETTINGS"
    echo "  ✓ settings.json: removed branch-guard + enter-guard registrations (backup: $backup)"
else
    echo "  ✗ jq produced invalid JSON — settings.json untouched (backup kept at $backup)" >&2
    exit 1
fi

# 2. Archive the scripts (reversible — rename, don't delete).
for s in sibyl-branch-guard.sh sibyl-session-enter-guard.sh; do
    if [ -f "$HOOKS/$s" ]; then
        mv "$HOOKS/$s" "$HOOKS/$s.retired-$ts"
        echo "  ✓ archived $s → $s.retired-$ts"
    else
        echo "  · $s already absent (idempotent)"
    fi
done

# 3. Sweep orphaned per-session branch sentinels the branch-guard left behind.
sentinels="$HOME/.claude/sessions"
if [ -d "$sentinels" ]; then
    n=$(find "$sentinels" -name '*.branch' 2>/dev/null | wc -l | tr -d ' ')
    [ "$n" -gt 0 ] && rm -f "$sentinels"/*.branch && echo "  ✓ swept $n orphaned branch sentinel(s)"
fi

echo ""
echo "Done. Single enforcement layer is now _claude_git_pretool.sh (PreToolUse)."
echo "Escape vars: SIBYL_SESSION_GUARD_DISABLE (master), SIBYL_ALLOW_MAIN_GIT (targeted)."
echo "Restart any running Claude sessions for the settings change to take effect."
