#!/usr/bin/env bash
# Stress test: 4 concurrent Claude Code sessions on the parallel-session guard.
#
# Verifies all three guard layers fire correctly under conditions that would
# have hit the 2026-05-14 branch-hijack bug:
#
#   Test A — claude/* branch in main checkout → guard refuses (check 0)
#   Test B — session 2 commits on session 1's branch → guard refuses (check 1)
#   Test C — wrong cwd vs .claude-session.json → guard refuses (check 2)
#   Test D — dual-session registry claim on same branch → guard refuses (check 3)
#   Test E — clean session in its own worktree → guard passes
#   Test F — SIBYL_SESSION_GUARD_DISABLE=1 → guard skips
#   Test G — CLAUDE_CODE_REMOTE=true → guard skips (cloud mode)
#
# Runs against a throwaway temp git repo — does NOT touch the live worktree
# layout or ~/.claude/plans/active-sessions.json (uses HOME overrides).
#
# Exit 0 on full pass, non-zero on first failure.
#
# Usage:
#   bash scripts/test_parallel_sessions.sh
#
# Designed for CI nightly + local pre-merge sanity.
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)
GUARD="$SCRIPT_DIR/_session-guard.sh"

if [[ ! -x "$GUARD" ]]; then
    echo "FAIL: guard not found or not executable: $GUARD" >&2
    exit 2
fi

if ! command -v jq >/dev/null 2>&1; then
    echo "SKIP: jq not installed — guard requires jq, can't stress-test" >&2
    exit 77   # autotools convention for "skip"
fi

# Isolated state — never pollute the real registry or worktrees
TMP_ROOT=$(mktemp -d -t sibyl-parallel-test-XXXXXX)
trap 'rm -rf "$TMP_ROOT"' EXIT

export HOME="$TMP_ROOT/home"
mkdir -p "$HOME/.claude/plans"
unset SIBYL_SESSION_GUARD_DISABLE
unset CLAUDE_CODE_REMOTE

REPO="$TMP_ROOT/repo"
mkdir -p "$REPO"
cd "$REPO"
git init -q -b main
git config user.email test@example.com
git config user.name test
git config commit.gpgsign false
echo seed > README.md
git add README.md
git commit -q -m seed

pass=0
fail=0

run_test() {
    local name="$1"
    local expected_exit="$2"
    shift 2
    local actual_exit=0
    "$@" >/dev/null 2>&1 || actual_exit=$?
    if [[ "$actual_exit" -eq "$expected_exit" ]]; then
        echo "  PASS  $name (exit $actual_exit)"
        pass=$((pass + 1))
    else
        echo "  FAIL  $name (expected exit $expected_exit, got $actual_exit)" >&2
        # Re-run with output for debugging
        echo "  --- output of failing run ---" >&2
        "$@" >&2 2>&1 || true
        echo "  -----------------------------" >&2
        fail=$((fail + 1))
    fi
}

guard_in() {
    # Run the guard with cwd = $1, ignore extra args
    local dir="$1"
    shift
    (cd "$dir" && "$GUARD" "$@")
}

# ────────────────────────────────────────────────────────────────────────
# Test A — claude/* branch in main checkout → guard refuses
# ────────────────────────────────────────────────────────────────────────
echo "─── Test A: claude/* in main checkout"
git checkout -q -b claude/test-mainco
run_test "guard refuses claude/* commit from main checkout" 1 \
    guard_in "$REPO"
git checkout -q main
git branch -q -D claude/test-mainco

# ────────────────────────────────────────────────────────────────────────
# Set up 4 worktrees + claim them in the global registry
# ────────────────────────────────────────────────────────────────────────
echo "─── Setup: 4 worktrees test1..test4 on branches claude/test{1..4}"
for i in 1 2 3 4; do
    git worktree add -q -b "claude/test$i" "$TMP_ROOT/wt$i" main
    cat > "$TMP_ROOT/wt$i/.claude-session.json" <<EOF
{
  "id": "test$i",
  "worktree": "$TMP_ROOT/wt$i",
  "branch": "claude/test$i"
}
EOF
done

# Populate the registry with all 4 sessions
cat > "$HOME/.claude/plans/active-sessions.json" <<EOF
{
  "sessions": [
    {"id": "test1", "worktree": "$TMP_ROOT/wt1", "branch": "claude/test1"},
    {"id": "test2", "worktree": "$TMP_ROOT/wt2", "branch": "claude/test2"},
    {"id": "test3", "worktree": "$TMP_ROOT/wt3", "branch": "claude/test3"},
    {"id": "test4", "worktree": "$TMP_ROOT/wt4", "branch": "claude/test4"}
  ]
}
EOF

# ────────────────────────────────────────────────────────────────────────
# Test E — clean session in its own worktree → guard passes
# ────────────────────────────────────────────────────────────────────────
echo "─── Test E: clean session commits from own worktree"
for i in 1 2 3 4; do
    run_test "session test$i happy path" 0 guard_in "$TMP_ROOT/wt$i"
done

# ────────────────────────────────────────────────────────────────────────
# Test B — session 2's branch drifts away from session metadata
# Git refuses two worktrees on the same branch (good!), so we simulate the
# 2026-05-14 class by switching wt2 to a *new* branch its .claude-session.json
# doesn't claim — the guard's check 1 (branch mismatch) catches it.
# ────────────────────────────────────────────────────────────────────────
echo "─── Test B: session 2 checked out branch ≠ session metadata"
(cd "$TMP_ROOT/wt2" && git checkout -q -b claude/test2-impostor)
run_test "guard refuses branch ≠ session.branch" 1 \
    guard_in "$TMP_ROOT/wt2"
(cd "$TMP_ROOT/wt2" && git checkout -q claude/test2)
(cd "$TMP_ROOT/wt2" && git branch -q -D claude/test2-impostor)

# ────────────────────────────────────────────────────────────────────────
# Test C — corrupted .claude-session.json points to wrong worktree
# ────────────────────────────────────────────────────────────────────────
echo "─── Test C: wrong cwd vs session.worktree"
cat > "$TMP_ROOT/wt3/.claude-session.json" <<EOF
{
  "id": "test3",
  "worktree": "/nonexistent/path",
  "branch": "claude/test3"
}
EOF
run_test "guard refuses wrong cwd vs session.worktree" 1 \
    guard_in "$TMP_ROOT/wt3"
# Restore
cat > "$TMP_ROOT/wt3/.claude-session.json" <<EOF
{"id":"test3","worktree":"$TMP_ROOT/wt3","branch":"claude/test3"}
EOF

# ────────────────────────────────────────────────────────────────────────
# Test D — dual claim on same branch in registry
# ────────────────────────────────────────────────────────────────────────
echo "─── Test D: dual claim on claude/test4 (test4 + test5)"
cat > "$HOME/.claude/plans/active-sessions.json" <<EOF
{
  "sessions": [
    {"id": "test4", "worktree": "$TMP_ROOT/wt4", "branch": "claude/test4"},
    {"id": "test5_intruder", "worktree": "$TMP_ROOT/wt5_intruder", "branch": "claude/test4"}
  ]
}
EOF
run_test "guard refuses dual registry claim" 1 \
    guard_in "$TMP_ROOT/wt4"

# Restore single-claim registry for remaining tests
cat > "$HOME/.claude/plans/active-sessions.json" <<EOF
{
  "sessions": [
    {"id": "test4", "worktree": "$TMP_ROOT/wt4", "branch": "claude/test4"}
  ]
}
EOF

# ────────────────────────────────────────────────────────────────────────
# Test F — SIBYL_SESSION_GUARD_DISABLE=1 bypass on a known-bad state
# Switch wt1 to an impostor branch (its .claude-session.json claims test1)
# then verify the env-var override lets the commit through.
# ────────────────────────────────────────────────────────────────────────
echo "─── Test F: SIBYL_SESSION_GUARD_DISABLE=1 bypass on bad state"
(cd "$TMP_ROOT/wt1" && git checkout -q -b claude/test1-impostor)
run_test "explicit disable bypasses guard" 0 \
    bash -c "cd $TMP_ROOT/wt1 && SIBYL_SESSION_GUARD_DISABLE=1 $GUARD"
(cd "$TMP_ROOT/wt1" && git checkout -q claude/test1)
(cd "$TMP_ROOT/wt1" && git branch -q -D claude/test1-impostor)

# ────────────────────────────────────────────────────────────────────────
# Test G — CLAUDE_CODE_REMOTE=true (cloud mode) bypass
# ────────────────────────────────────────────────────────────────────────
echo "─── Test G: CLAUDE_CODE_REMOTE=true bypass (cloud mode)"
(cd "$TMP_ROOT/wt1" && git checkout -q -b claude/test1-impostor)
run_test "cloud-remote bypasses guard" 0 \
    bash -c "cd $TMP_ROOT/wt1 && CLAUDE_CODE_REMOTE=true $GUARD"
(cd "$TMP_ROOT/wt1" && git checkout -q claude/test1)
(cd "$TMP_ROOT/wt1" && git branch -q -D claude/test1-impostor)

# ────────────────────────────────────────────────────────────────────────
# Summary
# ────────────────────────────────────────────────────────────────────────
echo ""
echo "════════════════════════════════════════════"
echo "  parallel-session stress test"
echo "    passed: $pass"
echo "    failed: $fail"
echo "════════════════════════════════════════════"

[[ "$fail" -eq 0 ]]
