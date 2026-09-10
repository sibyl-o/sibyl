#!/usr/bin/env bash
# SessionStart(matcher: compact) hook: re-inject MEMORY.md + today's handoff after a compaction.
#
# WHY (transcript forensics 2026-09-08/09): one auto-compaction at 15:28:57Z
# evicted MEMORY.md; it was never re-Read; every later `Edit` on it returned
# "file state is current in your context — no need to Read it back", which was
# FALSE — the Read had been dropped. Four lessons were written into a file the
# session could no longer see. The panel's verdict: that is a tool bug, and a
# tool bug is fixed with a hook that performs the Read, not a paragraph asking
# for one. This hook IS that Read.
#
# Emits (plain-text stdout → added to Claude's context by SessionStart):
#   1. one RE-INJECTED line, first, so it survives even if the rest is skimmed;
#   2. the FULL MEMORY.md (first 25 KB + a truncation line if larger);
#   3. the newest .md under <project>/.claude/handoff/<today>/ (first 4 KB).
#
# Resolution (derived, never hardcoded): MEMORY.md lives at
# ~/.claude/projects/<slug>/memory/MEMORY.md where <slug> is the project dir
# with every non-alphanumeric byte → "-". A worktree's slug is tried first,
# then the MAIN checkout's (that is where auto-memory actually lives).
# Overrides for tests: SIBYL_MEMORY_DIR, SIBYL_HANDOFF_ROOT, SIBYL_TODAY.
#
# Fails OPEN: any error → exit 0 with a one-line stderr note. Never blocks.
# Bypass: SIBYL_COMPACT_REINJECT_DISABLE=1.
set -uo pipefail

if [[ -n "${SIBYL_COMPACT_REINJECT_DISABLE:-}" ]]; then
    exit 0
fi

MEMORY_CAP=25600     # 25 KB
HANDOFF_CAP=4096     # 4 KB

payload=""
if [[ ! -t 0 ]]; then
    payload=$(cat 2>/dev/null || true)
fi
# Defensive: if the payload names a source and it is not the compaction
# event, do nothing (the matcher already scopes us; this survives a
# misregistration without a matcher).
if [[ -n "$payload" ]] && command -v jq >/dev/null 2>&1; then
    src=$(printf '%s' "$payload" | jq -r '.source // empty' 2>/dev/null || true)
    if [[ -n "$src" && "$src" != "compact" ]]; then
        exit 0
    fi
fi

slug() { printf '%s' "$1" | sed -E 's/[^A-Za-z0-9]/-/g'; }

proj="${CLAUDE_PROJECT_DIR:-$(pwd -P)}"
config_dir="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"

main_checkout=""
if command -v git >/dev/null 2>&1; then
    _common=$(git -C "$proj" rev-parse --git-common-dir 2>/dev/null || true)
    if [[ -n "$_common" ]]; then
        [[ "$_common" != /* ]] && _common="$proj/$_common"
        main_checkout=$(cd "$_common" 2>/dev/null && cd .. && pwd -P || true)
    fi
fi

# ── MEMORY.md ──────────────────────────────────────────────────────
memory_file=""
if [[ -n "${SIBYL_MEMORY_DIR:-}" ]]; then
    memory_file="$SIBYL_MEMORY_DIR/MEMORY.md"
else
    for root in "$proj" "$main_checkout"; do
        [[ -z "$root" ]] && continue
        cand="$config_dir/projects/$(slug "$root")/memory/MEMORY.md"
        if [[ -f "$cand" ]]; then memory_file="$cand"; break; fi
    done
fi

now_iso=$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date)
echo "RE-INJECTED AFTER COMPACTION at ${now_iso} — the harness's \"file state is current\" claim after an Edit is FALSE for files whose Read was evicted; Read before Edit."
echo ""

if [[ -n "$memory_file" && -f "$memory_file" ]]; then
    size=$(wc -c < "$memory_file" 2>/dev/null | tr -d ' ' || echo 0)
    echo "--- MEMORY.md (${memory_file}, ${size} bytes) ---"
    head -c "$MEMORY_CAP" "$memory_file" 2>/dev/null || true
    echo ""
    if [[ "${size:-0}" -gt "$MEMORY_CAP" ]]; then
        echo "[TRUNCATED: showed the first ${MEMORY_CAP} of ${size} bytes — Read the file for the rest]"
    fi
    echo "--- end MEMORY.md ---"
else
    echo "[compact-reinject] MEMORY.md not found (looked under $config_dir/projects/<slug>/memory/)" >&2
fi

# ── today's newest handoff record ──────────────────────────────────
today="${SIBYL_TODAY:-$(date +%F)}"
handoff_dir=""
if [[ -n "${SIBYL_HANDOFF_ROOT:-}" ]]; then
    handoff_dir="$SIBYL_HANDOFF_ROOT/$today"
else
    for root in "$proj" "$main_checkout"; do
        [[ -z "$root" ]] && continue
        if [[ -d "$root/.claude/handoff/$today" ]]; then handoff_dir="$root/.claude/handoff/$today"; break; fi
    done
fi

if [[ -n "$handoff_dir" && -d "$handoff_dir" ]]; then
    # Newest .md by mtime (ls -t is portable across BSD/GNU; names have no newlines here).
    newest=$(ls -t "$handoff_dir"/*.md 2>/dev/null | head -n 1 || true)
    if [[ -n "$newest" && -f "$newest" ]]; then
        hsize=$(wc -c < "$newest" 2>/dev/null | tr -d ' ' || echo 0)
        echo ""
        echo "--- newest handoff: ${newest} (first ${HANDOFF_CAP} of ${hsize} bytes) ---"
        head -c "$HANDOFF_CAP" "$newest" 2>/dev/null || true
        echo ""
        echo "--- end handoff ---"
    fi
fi

exit 0
