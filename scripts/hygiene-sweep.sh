#!/usr/bin/env bash
# One-command repo hygiene sweep — the "stays pristine" automation.
#
# The recurring problem (2026-06-30 audit): cleanup is opt-in
# (end-claude-session.sh), so across many concurrent AI sessions the repo
# accumulates merged worktrees, dead local branches, stale registry entries,
# orphaned subagent worktrees, and drifted doc stats. Each has a purpose-built
# fixer already; nothing RAN them on a schedule. This composes them into one
# safe, idempotent sweep — wire it to a timer (see scripts/com.sibyl.hygiene
# .plist) and the sprawl never comes back.
#
# Every destructive step delegates to a tool that is already live-session
# aware (worktree-gc.sh skips registered/cwd'd sessions + harness-managed
# .claude/worktrees/*; gc-claude-sessions.sh only prunes branches whose
# origin copy is the durable record). This wrapper adds two things those
# don't cover: pruning STANDALONE gone-upstream local branches, and a
# conservative (age-gated) reap of LEAKED subagent worktrees.
#
# Usage:
#   scripts/hygiene-sweep.sh            # dry-run (default): print the plan
#   scripts/hygiene-sweep.sh --apply    # actually act
#   AGENT_WT_MAX_AGE_HOURS=48 scripts/hygiene-sweep.sh --apply
#
# Safe to run from cron/launchd; never wedges (set -uo pipefail, not -e).
set -uo pipefail

APPLY=0
[[ "${1:-}" == "--apply" ]] && APPLY=1

# Leaked subagent worktrees younger than this are left alone (an agent may
# still be running). Agents finish in minutes; 24h is a wide safety margin.
AGENT_WT_MAX_AGE_HOURS="${AGENT_WT_MAX_AGE_HOURS:-24}"

if ! git rev-parse --git-dir >/dev/null 2>&1; then
    echo "hygiene-sweep: not inside a git repo" >&2
    exit 1
fi
common=$(cd "$(git rev-parse --git-common-dir)" 2>/dev/null && pwd -P)
MAIN=$(dirname "$common")
SCRIPTS="$MAIN/scripts"

mode="DRY-RUN (pass --apply to act)"
[[ $APPLY -eq 1 ]] && mode="APPLY"
echo "═══════════════════════════════════════════════════════════════"
echo "  sibyl hygiene-sweep — $mode"
echo "  repo: $MAIN"
echo "═══════════════════════════════════════════════════════════════"

# ── 1. Prune stale remote-tracking refs ─────────────────────────────
# GitHub auto-deletes head branches on merge; without --prune the local
# tracking refs (and the 'gone' markers other steps key on) go stale.
echo
echo "── [1/6] git fetch --prune ──"
if [[ $APPLY -eq 1 ]]; then
    git -C "$MAIN" fetch --prune 2>&1 | grep -E 'deleted|\[pruned\]' || echo "  (nothing pruned)"
else
    echo "  would: git fetch --prune"
fi

# ── 2. Remove merged-PR worktrees (live-session aware) ──────────────
echo
echo "── [2/6] worktree-gc (merged-PR worktrees) ──"
if [[ -x "$SCRIPTS/worktree-gc.sh" ]]; then
    [[ $APPLY -eq 1 ]] && "$SCRIPTS/worktree-gc.sh" --apply || "$SCRIPTS/worktree-gc.sh"
else
    echo "  (worktree-gc.sh missing — skipped)"
fi

# ── 3. Sweep stale session-registry entries + their dead local branches ──
echo
echo "── [3/6] gc-claude-sessions (registry + stale local branches) ──"
if [[ -x "$SCRIPTS/gc-claude-sessions.sh" ]]; then
    if [[ $APPLY -eq 1 ]]; then
        "$SCRIPTS/gc-claude-sessions.sh" --apply --prune-stale-branches
    else
        "$SCRIPTS/gc-claude-sessions.sh"
    fi
else
    echo "  (gc-claude-sessions.sh missing — skipped)"
fi

# ── 4. Prune STANDALONE gone-upstream local claude/* branches ───────
# (Origin copy / merge is the durable record; worktree-attached branches
#  error harmlessly under -D and are left for steps 2-3.)
echo
echo "── [4/6] prune gone-upstream local claude/* branches ──"
gone=$(git -C "$MAIN" branch -vv 2>/dev/null | grep ': gone]' | awk '{print $1}' | grep '^claude/' || true)
if [[ -z "$gone" ]]; then
    echo "  (none)"
else
    while IFS= read -r b; do
        [[ -z "$b" ]] && continue
        if [[ $APPLY -eq 1 ]]; then
            git -C "$MAIN" branch -D "$b" 2>/dev/null && echo "  deleted: $b" || echo "  kept (in worktree): $b"
        else
            echo "  would delete: $b"
        fi
    done <<< "$gone"
fi

# ── 5. Reap LEAKED subagent worktrees (.claude/worktrees/*) ─────────
# The Claude Code harness creates these and is meant to GC them, but the
# cleanup hook can leak them. worktree-gc.sh deliberately skips them (the
# harness owns them), so reap the clearly-abandoned ones here. "Abandoned"
# takes more than directory mtime — a worktree ROOT keeps its creation
# mtime forever, so a multi-day LIVE session looks stale by that clock
# (2026-07-08 near-miss: the sweep almost reaped the session running it).
# A candidate is reaped only if it clears ALL of:
#   * dir mtime older than the age gate (the cheap pre-filter, as before)
#   * not in the active-sessions registry (same source as worktree-gc.sh)
#   * no running process cwd'd inside it (lsof ground truth, ditto)
#   * no recent git-admin activity — a live session touches the per-worktree
#     HEAD/index on every prompt, even when the dir mtime never moves
#   * a CLEAN tree — a cron sweep must never --force away uncommitted work;
#     dirty leaks are surfaced loudly for manual rescue instead
echo
echo "── [5/6] reap leaked subagent worktrees (>${AGENT_WT_MAX_AGE_HOURS}h old) ──"
wt_root="$MAIN/.claude/worktrees"
registry="${SIBYL_SESSIONS_REGISTRY:-$HOME/.claude/plans/active-sessions.json}"
age_min=$((AGENT_WT_MAX_AGE_HOURS*60))
if [[ -d "$wt_root" ]]; then
    reaped=0
    # One system-wide cwd snapshot for the whole loop (lsof is slow). -F n
    # emits bare 'n<path>' NAME lines — machine-readable, so the match below
    # can be exact-path-or-descendant instead of a substring grep over
    # columned output. Snapshot semantics: a process cd'ing in AFTER this
    # line is missed (TOCTOU) — the registry + git-admin gates are the
    # backstop for that window.
    cwd_snapshot=""
    if command -v lsof >/dev/null 2>&1; then
        cwd_snapshot=$(lsof -F n -d cwd 2>/dev/null | sed -n 's/^n//p' || true)
    else
        echo "  WARNING: lsof unavailable — process-cwd liveness gate disabled"
    fi
    while IFS= read -r d; do
        [[ -z "$d" ]] && continue
        # Canonicalize once: every comparison below (registry equality, lsof
        # paths, git dirs) is against resolved paths; a symlinked segment in
        # $MAIN would otherwise silently miss all of them.
        d=$(cd "$d" && pwd -P) || { echo "  could not resolve (skipped): $d"; continue; }
        if [[ -f "$registry" ]] && command -v jq >/dev/null 2>&1 \
           && jq -e --arg wt "$d" '.sessions[]? | select(.worktree == $wt)' "$registry" >/dev/null 2>&1; then
            echo "  skip (live session, registry): $d"; continue
        fi
        # Live iff some process's cwd IS the worktree or is UNDER it — never
        # a bare substring (a live /x/foo-bar must not shield a dead /x/foo).
        if [[ -n "$cwd_snapshot" ]] \
           && { grep -qxF "$d" <<< "$cwd_snapshot" || grep -qF "$d/" <<< "$cwd_snapshot"; }; then
            echo "  skip (live session, process cwd inside): $d"; continue
        fi
        # Recent git-admin activity: a live session touches the per-worktree
        # HEAD/index constantly. Capture-then-test (NOT `| grep -q`): under
        # pipefail a SIGPIPE'd find would fail the pipeline and silently
        # fall through this safety gate.
        admin=$(git -C "$d" rev-parse --absolute-git-dir 2>/dev/null)
        if [[ -n "$admin" && -d "$admin" ]]; then
            recent=$(find "$admin" -maxdepth 1 \( -name HEAD -o -name index \) -mmin "-$age_min" 2>/dev/null)
            if [[ -n "$recent" ]]; then
                echo "  skip (recent git activity): $d"; continue
            fi
        fi
        # --no-optional-locks: plain `git status` opportunistically REWRITES
        # the index (stat-cache refresh), which would freshen the admin clock
        # we just checked — a dry-run would inoculate every candidate against
        # the next apply for another AGE window. A FAILING status (held
        # index.lock, corrupt worktree) is treated as live/unknown, never as
        # clean — fail closed.
        if ! dirty=$(git --no-optional-locks -C "$d" status --porcelain 2>/dev/null); then
            echo "  skip (git status failed — possibly active): $d"; continue
        fi
        if [[ -n "$dirty" ]]; then
            echo "  skip (DIRTY — rescue or remove manually): $d"; continue
        fi
        if [[ $APPLY -eq 1 ]]; then
            if git -C "$MAIN" worktree remove --force "$d" 2>/dev/null; then
                echo "  reaped: $d"; reaped=$((reaped+1))
            else
                echo "  could not reap (skipped): $d"
            fi
        else
            echo "  would reap: $d"
        fi
    done < <(find "$wt_root" -mindepth 1 -maxdepth 1 -type d -mmin "+$age_min" 2>/dev/null)
    [[ $APPLY -eq 1 ]] && git -C "$MAIN" worktree prune 2>/dev/null
    [[ $reaped -eq 0 && $APPLY -eq 1 ]] && echo "  (none stale)"
else
    echo "  (no .claude/worktrees — skipped)"
fi

# ── 6. Doc-stats drift check (advisory) ─────────────────────────────
echo
echo "── [6/6] doc-stats drift (advisory) ──"
if [[ -f "$MAIN/scripts/sync_stats.py" ]]; then
    if python3 "$MAIN/scripts/sync_stats.py" --check >/dev/null 2>&1; then
        echo "  ✓ CLAUDE.md + README.md stats in sync"
    else
        echo "  ⚠ stat drift detected — run: just stats-fix  (scripts/sync_stats.py --apply)"
    fi
else
    echo "  (sync_stats.py missing — skipped)"
fi

echo
echo "═══════════════════════════════════════════════════════════════"
echo "  hygiene-sweep done ($mode)"
[[ $APPLY -eq 0 ]] && echo "  re-run with --apply to act"
echo "═══════════════════════════════════════════════════════════════"
