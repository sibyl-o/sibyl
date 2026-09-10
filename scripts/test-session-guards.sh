#!/usr/bin/env bash
# Regression test for the sibyl session guards (_claude_git_pretool.sh,
# _session-guard.sh, session_start_assert.sh). Runs against a throwaway /tmp
# repo — never touches the real checkout. Run after editing any guard:
#
#   scripts/test-session-guards.sh
#
# Covers the 2026-05-29 hardening: branch-name-agnostic Rule 1 (a renamed
# claude/* → bare feature branch must still be blocked from the main checkout),
# the SIBYL_ALLOW_MAIN_GIT escape, path-checkout allowances, read-only git, and
# that isolated worktrees are unaffected.
set -uo pipefail
# Hermetic: a leaked SIBYL_SESSION_GUARD_DISABLE (or any escape var) in the
# ambient env would short-circuit every guard and turn this whole suite into
# a false-green (exactly the 2026-05-30 footgun). Clear them so the test
# always exercises the guards' real behavior.
unset SIBYL_SESSION_GUARD_DISABLE SIBYL_ALLOW_MAIN_GIT \
      SIBYL_BRANCH_GUARD_DISABLE SIBYL_SESSION_ENTER_GUARD_DISABLE 2>/dev/null || true
GH="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
TMP=$(mktemp -d /tmp/sibyl-guard-test.XXXXXX)
WT="${TMP}-wt"
cd "$TMP"
git init -q
git config user.email t@t; git config user.name t
git config commit.gpgsign false; git config tag.gpgsign false   # throwaway repo: never sign
git commit -q --allow-empty -m init
git branch -M main

pass=0; fail=0
ck() { if [ "$2" = "$3" ]; then echo "  PASS  $1 (exit $3)"; pass=$((pass+1));
       else echo "  FAIL  $1 (expected $2 got $3)"; fail=$((fail+1)); fi; }
pre()  { echo "{\"tool_input\":{\"command\":\"$1\"}}" | bash "$GH/_claude_git_pretool.sh" >/dev/null 2>&1; echo $?; }
prew() { ( cd "$WT" && echo "{\"tool_input\":{\"command\":\"$1\"}}" | bash "$GH/_claude_git_pretool.sh" >/dev/null 2>&1; echo $? ); }
sg()   { ( cd "$1" && bash "$GH/_session-guard.sh" >/dev/null 2>&1; echo $? ); }
ss()   { ( cd "$1" && bash "$GH/session_start_assert.sh" >/dev/null 2>&1; echo $? ); }

echo "== PreToolUse guard: MAIN checkout, on 'main' (read-only for sessions) =="
git checkout -q main
ck "main/main  git commit            BLOCK" 2 "$(pre 'git commit -m x')"
ck "main/main  ESCAPE var commit     ALLOW" 0 "$(pre 'SIBYL_ALLOW_MAIN_GIT=1 git commit -m x')"
ck "main/main  git checkout feature  BLOCK" 2 "$(pre 'git checkout cicd-audit-fixes-2026-05-29')"
ck "main/main  git switch  feature   BLOCK" 2 "$(pre 'git switch other')"
ck "main/main  git checkout main      ALLOW" 0 "$(pre 'git checkout main')"
ck "main/main  git worktree add       ALLOW" 0 "$(pre 'git worktree add ../wt -b x main')"
ck "main/main  git fetch (read)      ALLOW" 0 "$(pre 'git fetch origin')"
ck "main/main  git status (read)     ALLOW" 0 "$(pre 'git status')"

echo "== PreToolUse guard: MAIN checkout, on RENAMED feature branch (prefix-evasion) =="
git checkout -q -b cicd-audit-fixes-2026-05-29
ck "main/feat  git commit            BLOCK" 2 "$(pre 'git commit -m x')"
ck "main/feat  git add -A            BLOCK" 2 "$(pre 'git add -A')"
ck "main/feat  git merge foo         BLOCK" 2 "$(pre 'git merge foo')"
ck "main/feat  git rebase main       BLOCK" 2 "$(pre 'git rebase main')"
ck "main/feat  git checkout -- file  ALLOW" 0 "$(pre 'git checkout -- file.py')"
ck "main/feat  git checkout main     ALLOW" 0 "$(pre 'git checkout main')"
ck "main/feat  ESCAPE var commit     ALLOW" 0 "$(pre 'SIBYL_ALLOW_MAIN_GIT=1 git commit -m x')"
ck "main/feat  git log (read)        ALLOW" 0 "$(pre 'git log --oneline')"

echo "== PreToolUse guard: WORKTREE (isolated, has .claude-session.json) =="
git checkout -q main
git worktree add -q -b claude/test-tag "$WT" main
printf '{"id":"test-tag","worktree":"%s","branch":"claude/test-tag","created_at":"now","pid":0}\n' "$WT" > "$WT/.claude-session.json"
ck "wt    git commit (owned)         ALLOW" 0 "$(prew 'git commit -m x')"
ck "wt    git checkout other-branch  BLOCK" 2 "$(prew 'git checkout some-other')"
ck "wt    git checkout owned-branch  ALLOW" 0 "$(prew 'git checkout claude/test-tag')"
ck "wt    git merge foo (no rule)    ALLOW" 0 "$(prew 'git merge foo')"

echo "== PreToolUse guard: effective-dir resolution (git -C / cd) FROM the main checkout =="
# The guard inspects the tree the command OPERATES on, not the shell's cwd. From
# the main checkout: a worktree commit via `git -C <wt>` or `cd <wt> &&` is
# ALLOWED (kills the SIBYL_ALLOW_MAIN_GIT-on-every-commit tax); a primary-checkout
# commit via `-C`/`cd` is still BLOCKED (no bleed-hole). cwd here is $TMP (main).
git checkout -q main
ck "main  git -C <worktree> commit         ALLOW" 0 "$(pre "git -C $WT commit -m x")"
ck "main  cd <worktree> && git commit       ALLOW" 0 "$(pre "cd $WT && git commit -m x")"
ck "main  git -C <main> commit             BLOCK" 2 "$(pre "git -C $TMP commit -m x")"
ck "main  cd /tmp && git -C <main> commit   BLOCK" 2 "$(pre "cd /tmp && git -C $TMP commit -m x")"

echo "== PreToolUse guard: Rule 0 — never remove the worktree you're standing in =="
ck "wt    remove own worktree (cwd inside)    BLOCK" 2 "$(prew "git worktree remove $WT")"
ck "wt    remove own worktree --force         BLOCK" 2 "$(prew "git worktree remove --force $WT")"
ck "wt    git -C main worktree remove self     BLOCK" 2 "$(prew "git -C $TMP worktree remove --force $WT")"
ck "wt    remove a SIBLING dir (cwd outside)   ALLOW" 0 "$(prew "git worktree remove $TMP")"
ck "main  remove a worktree from outside it    ALLOW" 0 "$(pre "git worktree remove $WT")"

echo "== worktree-gc liveness (never reap harness-managed / live-session worktrees) =="
if command -v gh >/dev/null 2>&1 && command -v jq >/dev/null 2>&1; then
    git -C "$TMP" worktree add -q "$TMP/.claude/worktrees/harness-wt" -b claude/harness-test main 2>/dev/null
    wgc_reg="$TMP/mock-sessions.json"
    printf '{"sessions":[{"id":"x","worktree":"%s","branch":"claude/test-tag"}]}\n' "$WT" > "$wgc_reg"
    wgc_out=$( cd "$TMP" && SIBYL_SESSIONS_REGISTRY="$wgc_reg" bash "$GH/worktree-gc.sh" 2>&1 )
    ck "wgc  harness-managed (.claude/worktrees) SKIPPED" 0 "$(printf '%s' "$wgc_out" | grep -q 'skip (harness-managed)' && echo 0 || echo 1)"
    ck "wgc  registered live session SKIPPED          " 0 "$(printf '%s' "$wgc_out" | grep -q 'skip (live session)' && echo 0 || echo 1)"
    git -C "$TMP" worktree remove --force "$TMP/.claude/worktrees/harness-wt" 2>/dev/null || true
else
    echo "  SKIP worktree-gc liveness tests (gh/jq unavailable)"
fi

echo "== hygiene-sweep reaper liveness (mtime alone must NOT reap — 2026-07-08 near-miss) =="
if command -v jq >/dev/null 2>&1; then
    # Compute the "stale" timestamp relative to now (>24h gate + margin) —
    # a hardcoded absolute date breaks under clock skew. BSD then GNU date.
    OLD_TS=$(date -v-30d +%Y%m%d%H%M 2>/dev/null || date -d '30 days ago' +%Y%m%d%H%M)
    HYG_CASES="stale-clean live-admin stale-dirty live-registry live-cwd"
    for n in $HYG_CASES; do
        git -C "$TMP" worktree add -q "$TMP/.claude/worktrees/$n" -b "claude/hyg-$n" main 2>/dev/null
    done
    echo dirty > "$TMP/.claude/worktrees/stale-dirty/uncommitted.txt"
    # Age every candidate's dir root AND git-admin clock past the 24h gate...
    for n in $HYG_CASES; do
        touch -t "$OLD_TS" "$TMP/.claude/worktrees/$n"
        touch -t "$OLD_TS" "$TMP/.git/worktrees/$n/HEAD" "$TMP/.git/worktrees/$n/index" 2>/dev/null
    done
    # ...then mark live-admin live via a fresh admin index, live-registry via
    # registration, and live-cwd via a real background process cwd'd inside
    # (the gate that stopped the actual 2026-07-08 near-miss).
    touch "$TMP/.git/worktrees/live-admin/index"
    hyg_reg="$TMP/mock-hygiene-sessions.json"
    reg_wt=$(cd "$TMP/.claude/worktrees/live-registry" && pwd -P)
    printf '{"sessions":[{"id":"h","worktree":"%s","branch":"claude/hyg-live-registry"}]}\n' "$reg_wt" > "$hyg_reg"
    hyg_cwd_pid=""
    if command -v lsof >/dev/null 2>&1; then
        ( cd "$TMP/.claude/worktrees/live-cwd" && exec sleep 60 ) & hyg_cwd_pid=$!
    fi

    hyg_dry=$( cd "$TMP" && SIBYL_SESSIONS_REGISTRY="$hyg_reg" bash "$GH/hygiene-sweep.sh" 2>&1 )
    ck "hyg  dry: stale+clean       WOULD REAP" 0 "$(printf '%s' "$hyg_dry" | grep -q 'would reap: .*stale-clean' && echo 0 || echo 1)"
    ck "hyg  dry: recent git-admin  SKIPPED   " 0 "$(printf '%s' "$hyg_dry" | grep -q 'skip (recent git activity): .*live-admin' && echo 0 || echo 1)"
    ck "hyg  dry: dirty tree        SKIPPED   " 0 "$(printf '%s' "$hyg_dry" | grep -q 'skip (DIRTY.*stale-dirty' && echo 0 || echo 1)"
    ck "hyg  dry: registered        SKIPPED   " 0 "$(printf '%s' "$hyg_dry" | grep -q 'skip (live session, registry): .*live-registry' && echo 0 || echo 1)"
    if [[ -n "$hyg_cwd_pid" ]]; then
        ck "hyg  dry: process cwd       SKIPPED   " 0 "$(printf '%s' "$hyg_dry" | grep -q 'skip (live session, process cwd inside): .*live-cwd' && echo 0 || echo 1)"
    else
        echo "  SKIP hyg process-cwd case (lsof unavailable)"
    fi

    ( cd "$TMP" && SIBYL_SESSIONS_REGISTRY="$hyg_reg" bash "$GH/hygiene-sweep.sh" --apply >/dev/null 2>&1 )
    ck "hyg  apply: stale+clean     REAPED    " 0 "$([ ! -d "$TMP/.claude/worktrees/stale-clean" ] && echo 0 || echo 1)"
    ck "hyg  apply: live-admin      SURVIVES  " 0 "$([ -d "$TMP/.claude/worktrees/live-admin" ] && echo 0 || echo 1)"
    ck "hyg  apply: dirty           SURVIVES  " 0 "$([ -d "$TMP/.claude/worktrees/stale-dirty" ] && echo 0 || echo 1)"
    ck "hyg  apply: registered      SURVIVES  " 0 "$([ -d "$TMP/.claude/worktrees/live-registry" ] && echo 0 || echo 1)"
    if [[ -n "$hyg_cwd_pid" ]]; then
        ck "hyg  apply: process cwd     SURVIVES  " 0 "$([ -d "$TMP/.claude/worktrees/live-cwd" ] && echo 0 || echo 1)"
        kill "$hyg_cwd_pid" 2>/dev/null; wait "$hyg_cwd_pid" 2>/dev/null
    fi
    for n in live-admin stale-dirty live-registry live-cwd; do
        git -C "$TMP" worktree remove --force "$TMP/.claude/worktrees/$n" 2>/dev/null || true
    done
else
    echo "  SKIP hygiene-sweep reaper tests (jq unavailable)"
fi

echo "== pre-commit guard (_session-guard.sh) =="
git -C "$TMP" checkout -q main
ck "main/main      pre-commit        ALLOW" 0 "$(sg "$TMP")"
git -C "$TMP" checkout -q cicd-audit-fixes-2026-05-29
ck "main/feat      pre-commit        BLOCK" 1 "$(sg "$TMP")"
ck "main/feat ESC  pre-commit        ALLOW" 0 "$( ( cd "$TMP" && SIBYL_ALLOW_MAIN_GIT=1 bash "$GH/_session-guard.sh" >/dev/null 2>&1; echo $? ) )"
ck "wt/owned       pre-commit        ALLOW" 0 "$(sg "$WT")"
git -C "$TMP" checkout -q main

echo "== session hooks installer (installs BOTH pre-commit + pre-push) =="
bash "$GH/install-session-hook.sh" "$WT" >/dev/null 2>&1
wt_hooks=$(cd "$WT" && git rev-parse --git-path hooks); wt_hooks=$(cd "$WT" && cd "$wt_hooks" && pwd -P)
ck "installer  pre-commit symlink present    OK" 0 "$([ -L "$wt_hooks/pre-commit" ] && echo 0 || echo 1)"
ck "installer  pre-push   symlink present    OK" 0 "$([ -L "$wt_hooks/pre-push" ] && echo 0 || echo 1)"

echo "== pre-push gate (_session-prepush-gate.sh) — fail-open outside the sibyl repo =="
# `</dev/null` is LOAD-BEARING, not tidiness. The gate reads git's ref list from
# stdin and guards that read with `[ ! -t 0 ]` — i.e. it assumes "not a terminal
# ⇒ git piped me refs". These two cases pipe nothing. Run from a terminal that
# is fine (stdin is a tty, the read is skipped); run NON-INTERACTIVELY — CI, an
# agent, `just pre-push >log 2>&1` — stdin is not a tty but never reaches EOF,
# so the read BLOCKS FOREVER and the whole gate hangs. Observed 2026-08-29: six
# orphaned gate processes, one wedged 57 minutes.
# Redirecting from /dev/null models what git actually does — it always pipes,
# possibly an empty list — so the read gets EOF immediately in every context.
ck "prepush  non-sibyl repo (no pyproject)  ALLOW" 0 "$( ( cd "$TMP" && bash "$GH/_session-prepush-gate.sh" </dev/null >/dev/null 2>&1; echo $? ) )"
ck "prepush  GUARD_DISABLE bypass            ALLOW" 0 "$( ( cd "$TMP" && SIBYL_SESSION_GUARD_DISABLE=1 bash "$GH/_session-prepush-gate.sh" </dev/null >/dev/null 2>&1; echo $? ) )"

echo "== pre-push gate — main branch protection (folded-in scripts/git-hooks/pre-push) =="
# git feeds ref updates on stdin: "<local_ref> <local_sha> <remote_ref> <remote_sha>".
_phead=$(git -C "$TMP" rev-parse HEAD)
_pzero='0000000000000000000000000000000000000000'
_pbogus='000000000000000000000000000000000000beef'   # valid-shape sha, absent → not an ancestor
ck "prepush  force-push to main             BLOCK" 1 "$( cd "$TMP" && printf 'refs/heads/main %s refs/heads/main %s\n' "$_phead" "$_pbogus" | bash "$GH/_session-prepush-gate.sh" >/dev/null 2>&1; echo $? )"
ck "prepush  delete main                    BLOCK" 1 "$( cd "$TMP" && printf '(delete) %s refs/heads/main %s\n' "$_pzero" "$_phead" | bash "$GH/_session-prepush-gate.sh" >/dev/null 2>&1; echo $? )"
ck "prepush  push to a claude/* branch      ALLOW" 0 "$( cd "$TMP" && SIBYL_SESSION_GUARD_DISABLE=1 printf 'refs/heads/claude/x %s refs/heads/claude/x %s\n' "$_phead" "$_phead" | bash "$GH/_session-prepush-gate.sh" >/dev/null 2>&1; echo $? )"

echo "== SessionStart banner (session_start_assert.sh) — can't block, signals only =="
ck "main/main      session-start  ALLOW(0)" 0 "$(ss "$TMP")"
git -C "$TMP" checkout -q cicd-audit-fixes-2026-05-29
ck "main/feat      session-start   WARN(2)" 2 "$(ss "$TMP")"
git -C "$TMP" checkout -q main

echo "== Claude Code hook entry points — exec bit, shebang, real-payload smoke (panel #2169 A17) =="
# settings.json invokes these scripts DIRECTLY, and a hook that cannot start
# exits non-2, which Claude Code reads as "allow". A lost exec bit or shebang
# therefore makes every predicate silently vacuous forever. Assert the TRACKED
# mode (what a fresh clone gets), the shebang, and that each entry point runs to
# exit 0 on THREE inputs:
#
#   {}          — starts at all;
#   the FIXTURE — a verbatim capture of what the harness really sends
#                 (tests/unit/scripts/fixtures/). '{}' exercises not one field
#                 the hooks actually read, so it cannot catch a payload-shape
#                 bug; the capture can. It must also leave NO hook_error row —
#                 a real payload that records an instrument failure IS the bug.
#   '{'         — malformed. read_payload treats non-JSON as ABSENT, so this
#                 must allow quietly instead of raising (the 2026-09-10
#                 regression: json.loads raised straight out of read_payload).
REPO_ROOT="$(cd "$GH/.." && pwd -P)"
FIXTURE="$REPO_ROOT/tests/unit/scripts/fixtures/hook_payload_write.json"
ck "hook  real-payload fixture present  " 0 "$([ -s "$FIXTURE" ] && echo 0 || echo 1)"
for hook in _claude_action_predicates.sh _claude_action_predicates.py \
            _claude_memory_write_gate.py _claude_compact_reinject.sh citation_lint.py; do
    mode=$(git -C "$REPO_ROOT" ls-files -s -- "scripts/$hook" 2>/dev/null | awk '{print $1}')
    ck "hook  $hook  tracked mode 100755" 100755 "${mode:-missing}"
    ck "hook  $hook  shebang present     " 0 "$(head -c 2 "$GH/$hook" 2>/dev/null | grep -q '^#!' && echo 0 || echo 1)"
    ck "hook  $hook  {} smoke exit 0     " 0 "$( cd "$REPO_ROOT" && echo '{}' | SIBYL_HOOK_BLOCKS_LOG=/dev/null SIBYL_CITATION_LINT_LOG=/dev/null "$GH/$hook" >/dev/null 2>&1; echo $? )"
    blocks="$TMP/hook_blocks_$hook.log"; : > "$blocks"
    ck "hook  $hook  real payload exit 0 " 0 "$( cd "$REPO_ROOT" && SIBYL_HOOK_BLOCKS_LOG="$blocks" SIBYL_CITATION_LINT_LOG=/dev/null SIBYL_MEMORY_DIR="$TMP/memory" "$GH/$hook" < "$FIXTURE" >/dev/null 2>&1; echo $? )"
    ck "hook  $hook  real payload 0 errs " 0 "$(grep -c 'hook_error' "$blocks" 2>/dev/null || true)"
    ck "hook  $hook  malformed exit 0    " 0 "$( cd "$REPO_ROOT" && printf '{' | SIBYL_HOOK_BLOCKS_LOG=/dev/null SIBYL_CITATION_LINT_LOG=/dev/null "$GH/$hook" >/dev/null 2>&1; echo $? )"
done

# The sourced telemetry helper is NOT an entry point — the shell hooks `.` it,
# so it needs no exec bit, but it must be readable and parse.
ck "hook  _claude_hook_log.sh readable " 0 "$([ -r "$GH/_claude_hook_log.sh" ] && echo 0 || echo 1)"
ck "hook  _claude_hook_log.sh parses   " 0 "$(bash -n "$GH/_claude_hook_log.sh" >/dev/null 2>&1; echo $?)"

# WRAPPER FAIL-CLOSED (panel #2169 round 2, R3). The registered Bash hook is the
# shell PRE-FILTER; with python3 absent it exited 0 and wrote no row, so the one
# predicate that fails closed on its oracle had a fail-OPEN path at the system
# boundary — invisible, because only the layer that never started could log. A
# merge token with no interpreter must exit 2; a non-merge token must still
# allow, but leave a row behind either way.
NOPY="$TMP/nopy"; mkdir -p "$NOPY"
for _t in grep sed tr date dirname mkdir cat git; do
    _src=$(command -v "$_t" 2>/dev/null || true)
    [ -n "$_src" ] && ln -sf "$_src" "$NOPY/$_t"
done
_nopy_log="$TMP/hook_blocks_nopy.log"; : > "$_nopy_log"
_prefilter_nopy() {  # <payload json> -> exit code, with python3 off PATH
    # bash by ABSOLUTE path: `env -i` resolves the command against the NEW PATH,
    # which deliberately holds nothing but the tools the wrapper needs.
    printf '%s' "$1" | env -i PATH="$NOPY" HOME="$HOME" SIBYL_HOOK_BLOCKS_LOG="$_nopy_log" \
        "$(command -v bash)" "$GH/_claude_action_predicates.sh" >/dev/null 2>&1
    echo $?
}
ck "hook  prefilter no-python3 + merge  BLOCK(2)" 2 \
   "$(_prefilter_nopy '{"tool_name":"Bash","tool_input":{"command":"gh pr merge 2112"}}')"
ck "hook  prefilter no-python3 + ssh    ALLOW(0)" 0 \
   "$(_prefilter_nopy '{"tool_name":"Bash","tool_input":{"command":"ssh gmk systemctl stop x"}}')"
ck "hook  prefilter no-python3 rows     2" 2 "$(grep -c 'prefilter' "$_nopy_log" 2>/dev/null || true)"

echo
echo "RESULT: $pass passed, $fail failed"
git -C "$TMP" worktree remove --force "$WT" 2>/dev/null || true
rm -rf "$TMP" "$WT"
[ "$fail" = 0 ]