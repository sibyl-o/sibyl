#!/usr/bin/env bash
# Branch-guard PreToolUse hook for Bash.
#
# Refuses `git commit` when the local branch state suggests the commit
# would land in the wrong place. Designed to catch the recurring
# branch-switch hook collision documented at
#   ~/.claude/projects/-Users-dro-rice-sibyl/memory/feedback_branch_switch_hook_collision.md
# (4 known incidents by 2026-05-18 — including F1 OCaml mkdtemp landing
# on main instead of the feature branch).
#
# Block conditions (any one is enough):
#   1. cwd is under $SIBYL_REPO_PATH (default $HOME/rice/sibyl) AND
#      current branch == main AND
#      no open PR with head==main (rare; guards against the silent
#      "commit landed on main" failure).
#   2. cwd is under $SIBYL_REPO_PATH AND
#      current branch starts with `claude/` AND
#      there is an open PR with that headRefName, AND
#      the local branch HEAD differs from the open PR's tip in a way
#      that suggests the commit will go to the wrong branch. (We
#      currently SKIP this check — too noisy without a stronger signal.)
#
# Skip cases (allow silently):
#   - Not a `git commit` command (any other Bash command passes).
#   - Variants of commit that are safe: `git commit --amend` of a
#     known PR head, `git commit -m` with explicit `--no-verify`
#     escape, etc. (Currently treated the same — no special exemption.)
#   - cwd not under $SIBYL_REPO_PATH (default $HOME/rice/sibyl; override
#     via env). This hook only guards the sibyl repo; other projects
#     should add their own guard.
#   - Env override `SIBYL_BRANCH_GUARD_DISABLE=1`.
#   - `jq` or `gh` not on PATH (degrade gracefully — log but don't block).
#
# Protocol:
#   stdin  → Claude Code tool-call JSON, includes tool_name + tool_input.
#   stdout → empty on allow; JSON `{"continue": false, "reason": "..."}` on block.
#   exit 0 = allow; exit non-zero = block (with reason on stderr).
#
# Verify locally:
#   echo '{"tool_name":"Bash","tool_input":{"command":"git commit -m foo","cwd":"/Users/dro/rice/sibyl"}}' \
#     | bash /Users/dro/.claude/hooks/sibyl-branch-guard.sh

set -uo pipefail

# ─── 0. Read input ─────────────────────────────────────────────────────────
INPUT=$(cat)
TOOL_NAME=$(echo "$INPUT" | jq -r '.tool_name // empty' 2>/dev/null)
CMD=$(echo "$INPUT" | jq -r '.tool_input.command // empty' 2>/dev/null)
CWD=$(echo "$INPUT" | jq -r '.tool_input.cwd // empty' 2>/dev/null)

# ─── 1. Skip non-Bash tools ────────────────────────────────────────────────
[ "$TOOL_NAME" != "Bash" ] && exit 0

# ─── 2. Skip non-commit commands ───────────────────────────────────────────
# Match `git commit ...` but NOT `git commit-tree`, `git commit-graph`, etc.
# Also tolerate leading env-var assignments (`FOO=1 git commit ...`).
# Drained, never `| grep -q` (#2492): grep -q exits at its first match, the producer
# then takes SIGPIPE (141), and under pipefail the pipeline reads FALSE on a large input.
# A long command (a big heredoc) with the commit early read as "not a commit", and the
# guard was skipped.
if ! printf '%s\n' "$CMD" | grep -E '(^|[;&|(])\s*([A-Za-z_][A-Za-z0-9_]*=\S+\s+)*git\s+commit(\s|$)' >/dev/null; then
    exit 0
fi

# ─── 3. Skip if escape var set ─────────────────────────────────────────────
# Two paths: (a) env exported into Claude Code's parent shell, or
# (b) inline prefix in the command string itself
# (e.g. `SIBYL_BRANCH_GUARD_DISABLE=1 git commit ...`). Path (b) is the
# common case but the env var only takes effect in the eventual child
# shell — not in this hook's process. So we also pattern-match the
# command string for an inline assignment before git.
[ "${SIBYL_BRANCH_GUARD_DISABLE:-}" = "1" ] && exit 0
if printf '%s\n' "$CMD" | grep -E '(^|[;&|(])\s*SIBYL_BRANCH_GUARD_DISABLE=1\s+' >/dev/null; then
    exit 0
fi

# ─── 4. Skip if not in the sibyl repo ──────────────────────────────────────
# cwd may be empty in some hook invocations; fall back to pwd of the hook.
CWD=${CWD:-$(pwd)}
# SIBYL_REPO_PATH env override (set in ~/.zshrc / ~/.bashrc) lets multiple
# operators run the same hook against their own checkout location. Default
# matches the canonical Mac dev layout per docs/DEV_SETUP.md.
SIBYL_REPO_PATH=${SIBYL_REPO_PATH:-$HOME/rice/sibyl}
case "$CWD" in
    "$SIBYL_REPO_PATH"|"$SIBYL_REPO_PATH"/*) ;;  # in scope
    *) exit 0 ;;
esac

# ─── 5. Skip if required tools missing (degrade gracefully) ────────────────
if ! command -v jq >/dev/null 2>&1; then
    echo "sibyl-branch-guard: jq not installed; skipping" >&2
    exit 0
fi
if ! command -v gh >/dev/null 2>&1; then
    # gh missing means we can't cross-check PR heads; allow with warning.
    echo "sibyl-branch-guard: gh not on PATH; cannot verify branch matches PR" >&2
    # Fall through — we can still check the "main" guard without gh.
fi

# ─── 6. Get current branch from inside the cwd ─────────────────────────────
BRANCH=$(cd "$CWD" && git branch --show-current 2>/dev/null)
if [ -z "$BRANCH" ]; then
    # Detached HEAD or not a git repo — allow (could be a `git commit` in
    # a subdir of a non-git tree, in which case git itself will error).
    exit 0
fi

# ─── 7. RULE 1: refuse commits to main without an open PR head=main ────────
if [ "$BRANCH" = "main" ]; then
    HAS_MAIN_PR=$(gh pr list --head main --state open --json number --jq 'length' 2>/dev/null || echo "0")
    if [ "$HAS_MAIN_PR" = "0" ]; then
        cat >&2 <<EOF
sibyl-branch-guard: REFUSING git commit on local branch 'main'.

This guards the branch-switch hook collision documented at
  ~/.claude/projects/-Users-dro-rice-sibyl/memory/feedback_branch_switch_hook_collision.md
(4 known incidents; F1 OCaml mkdtemp fix on 2026-05-18 was the latest).

If you intended to commit to main:
  SIBYL_BRANCH_GUARD_DISABLE=1 git commit ...

If you intended to commit to a feature branch, you're on the wrong branch:
  git status              # check working-tree state
  git branch --show-current
  git stash               # save current edits
  git checkout <feature-branch>
  git stash pop
  git commit ...

Cmd that triggered the guard:
  $CMD
EOF
        # Hook protocol: exit non-zero blocks the tool call. Also emit
        # the structured JSON so newer Claude Code versions render the
        # block reason in the UI.
        printf '{"continue": false, "reason": "branch-guard refused git commit on local main"}\n'
        exit 2
    fi
fi

# RULE 2 (cross-check current branch matches an open PR) is currently
# unimplemented — needs a stronger signal than just "branch exists as PR
# head" because feature branches are valid pre-PR. Revisit if the failure
# mode shifts.

exit 0
