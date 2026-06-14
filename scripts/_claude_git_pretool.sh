#!/usr/bin/env bash
# PreToolUse(Bash) hook: catch session-coordination errors BEFORE git mutates state.
#
# The pre-commit hook (`_session-guard.sh`) is the final tripwire, but by the
# time it fires the wrong files are already staged on the wrong branch. This
# hook runs *before* the Bash tool executes, so we can refuse:
#
#   - `git checkout <ref>` / `git switch <ref>` that would leave the
#     session's owned branch (per `.claude-session.json`).
#   - any branch switch in the main checkout, or `git add`/`reset`/`commit`/
#     `merge`/`rebase` there on a non-main branch (the shared-tree hijack).
#   - `git commit` that would fail the pre-commit guard anyway — surface
#     the abort here so Claude doesn't run a doomed commit.
#
# Input: PreToolUse passes a JSON document on stdin with `tool_input.command`.
# Output: stdout is ignored by Claude Code; stderr is shown to the model.
# Exit codes:
#   0  allow the command
#   2  block the command (Claude sees stderr and can adjust)
#
# Bypass: SIBYL_SESSION_GUARD_DISABLE=1 (whole hook); SIBYL_ALLOW_MAIN_GIT=1 (Rule 1 only).
set -uo pipefail

if [[ -n "${SIBYL_SESSION_GUARD_DISABLE:-}" ]]; then
    exit 0
fi

# Remote Claude Code container: no parallel-session collision possible.
if [[ "${CLAUDE_CODE_REMOTE:-}" == "true" ]]; then
    exit 0
fi

# Read tool input. PreToolUse always provides JSON on stdin. Fall back to env
# var $CLAUDE_TOOL_INPUT (some test harnesses use this) before giving up.
if ! command -v jq >/dev/null 2>&1; then
    # No jq = can't safely parse. Don't block — let the operator commit and
    # rely on the pre-commit guard's jq-required failure as a clear signal.
    exit 0
fi

payload=""
if [[ ! -t 0 ]]; then
    payload=$(cat)
fi
if [[ -z "$payload" && -n "${CLAUDE_TOOL_INPUT:-}" ]]; then
    payload="$CLAUDE_TOOL_INPUT"
fi
if [[ -z "$payload" ]]; then
    exit 0
fi

command_str=$(printf '%s' "$payload" | jq -r '.tool_input.command // empty' 2>/dev/null || echo "")
if [[ -z "$command_str" ]]; then
    exit 0
fi

# ── Rule 0: never remove the worktree you're standing in ──────────────
# `git worktree remove <path>` of the directory that contains this shell's
# cwd (or $CLAUDE_PROJECT_DIR) deletes the ground under the live session:
# Stop hooks + new shells then fail with `posix_spawn '/bin/sh'` ENOENT —
# that's the MISSING cwd, not a missing shell (2026-06-04 incident). Run
# cleanup from a directory OUTSIDE the target (the main checkout), or use
# scripts/worktree-gc.sh which excludes the current worktree by design.
if [[ "$command_str" =~ worktree[[:space:]]+remove ]] && [[ "$command_str" == *git* ]]; then
    _seg=${command_str#*worktree remove}
    _seg=${_seg%%&&*}; _seg=${_seg%%;*}; _seg=${_seg%%|*}
    _wt_target=""
    for _tok in $_seg; do
        case "$_tok" in
            -*) continue ;;          # skip flags (--force etc.)
            *) _wt_target=$_tok; break ;;
        esac
    done
    if [[ -n "$_wt_target" ]]; then
        _target_abs=$(cd "$_wt_target" 2>/dev/null && pwd -P || true)
        _here=$(pwd -P 2>/dev/null || true)
        _proj=$(cd "${CLAUDE_PROJECT_DIR:-/nonexistent}" 2>/dev/null && pwd -P || true)
        for _inside in "$_here" "$_proj"; do
            if [[ -n "$_target_abs" && -n "$_inside" ]] && \
               [[ "$_inside" == "$_target_abs" || "$_inside" == "$_target_abs"/* ]]; then
                echo "" >&2
                echo "═══════════════════════════════════════════════════════════════" >&2
                echo "  SESSION PRE-TOOL BLOCK: refusing to remove the worktree you're in" >&2
                echo "═══════════════════════════════════════════════════════════════" >&2
                echo "  Target worktree:  $_target_abs" >&2
                echo "  Your cwd / project dir is INSIDE it. Removing it deletes the" >&2
                echo "  ground under this session — Stop hooks + shells then fail with" >&2
                echo "  posix_spawn '/bin/sh' ENOENT (the missing cwd, not the shell)." >&2
                echo "" >&2
                echo "  Fix: run the removal from OUTSIDE the target, e.g. from the main" >&2
                echo "  checkout (git -C <main> worktree remove …), or:" >&2
                echo "    scripts/worktree-gc.sh --apply   # skips the current worktree" >&2
                echo "" >&2
                echo "  Bypass: SIBYL_SESSION_GUARD_DISABLE=1" >&2
                echo "═══════════════════════════════════════════════════════════════" >&2
                exit 2
            fi
        done
    fi
fi

# Per-command escape hatch for deliberate main-checkout git: honor either an
# exported env var or an inline `SIBYL_ALLOW_MAIN_GIT=1 git …` prefix (the
# inline form only lands in the child shell's env, not this hook's, so match
# the command string too).
main_git_allowed=0
if [[ -n "${SIBYL_ALLOW_MAIN_GIT:-}" ]] || \
   [[ "$command_str" =~ (^|[[:space:]])SIBYL_ALLOW_MAIN_GIT=1([[:space:]]|$) ]]; then
    main_git_allowed=1
fi

# Only act when the command actually invokes git. Match `git <verb>` anywhere
# in the command — the user may chain with `&&` or `;`. Limit to verbs that
# mutate branch / index / commit / history state.
if ! [[ "$command_str" =~ (^|[^[:alnum:]_])git[[:space:]]+(-C[[:space:]]+[^[:space:]]+[[:space:]]+)?(checkout|switch|add|reset|commit|merge|rebase|stash|cherry-pick)([[:space:]]|$) ]]; then
    exit 0
fi

# Resolve the EFFECTIVE working tree this git command operates on. `git -C
# <path>` and a leading `cd <path> &&|;` redirect git away from this hook's
# inherited cwd — so the guard must inspect THAT tree. Otherwise it conflates
# "shell cwd is the primary checkout" with "the command mutates the primary
# checkout" and blocks legitimate worktree commits (the daily
# SIBYL_ALLOW_MAIN_GIT tax). A worktree still resolves to git-dir != common-dir
# (allowed); the primary still resolves to git-dir == common-dir (blocked) —
# even under the adversarial `cd /tmp && git -C <primary> commit` (the -C token
# wins, as git itself resolves it). Mirrors Rule 0's path extraction.
_effdir=""
if [[ "$command_str" =~ (^|[^[:alnum:]_])git[[:space:]]+-C[[:space:]]+([^[:space:]]+) ]]; then
    _effdir="${BASH_REMATCH[2]}"                       # git -C <path>
elif [[ "$command_str" =~ ^[[:space:]]*cd[[:space:]]+([^[:space:]]+)[[:space:]]*(\&\&|\;) ]]; then
    _effdir="${BASH_REMATCH[1]}"                       # leading `cd <path> &&`
fi
_ctx="."
if [[ -n "$_effdir" ]]; then
    _abs=$(cd "$_effdir" 2>/dev/null && pwd -P || true)
    [[ -n "$_abs" ]] && _ctx="$_abs"
fi

# Resolve repo context against the effective dir. If not inside a git repo (cwd
# changed by `cd /tmp && git init` etc.), skip — the operator is intentionally
# outside. (Each git below runs AFTER the cd in its subshell, so a relative
# --git-dir resolves against $_ctx, not this hook's cwd.)
if ! ( cd "$_ctx" 2>/dev/null && git rev-parse --git-dir >/dev/null 2>&1 ); then
    exit 0
fi

repo_root=$(cd "$_ctx" && git rev-parse --show-toplevel)
session_file="$repo_root/.claude-session.json"
current_branch=$(cd "$_ctx" && git branch --show-current 2>/dev/null || echo "")

_gitdir=$(cd "$_ctx" 2>/dev/null && cd "$(git rev-parse --git-dir)" 2>/dev/null && pwd -P)
_common=$(cd "$_ctx" 2>/dev/null && cd "$(git rev-parse --git-common-dir)" 2>/dev/null && pwd -P)
is_main_checkout=0
if [[ "$_gitdir" == "$_common" ]]; then
    is_main_checkout=1
fi

block() {
    echo "" >&2
    echo "═══════════════════════════════════════════════════════════════" >&2
    echo "  SESSION PRE-TOOL BLOCK: $1" >&2
    echo "═══════════════════════════════════════════════════════════════" >&2
    shift
    for line in "$@"; do
        echo "  $line" >&2
    done
    echo "" >&2
    echo "  Bypass: SIBYL_SESSION_GUARD_DISABLE=1 (or run the command manually" >&2
    echo "          outside Claude Code if you really know what you're doing)" >&2
    echo "═══════════════════════════════════════════════════════════════" >&2
    exit 2
}

# Rule 1: the MAIN checkout is git-read-only for sessions (the shared tree is
# what every parallel session collides on). Branch-name-agnostic on purpose —
# the 2026-05-29 incident renamed a claude/* branch to a bare name to slip past
# a claude/*-keyed guard. Override with SIBYL_ALLOW_MAIN_GIT=1 for the rare
# deliberate case (e.g. a `git pull` on main).
if [[ $is_main_checkout -eq 1 ]] && [[ $main_git_allowed -eq 0 ]]; then
    # 1a. Block any branch SWITCH off the main checkout. This is the hijack
    #     entry point: `git checkout <feature>` here changes HEAD for every
    #     session sitting in this tree. Allow path checkouts and switching
    #     back to 'main'.
    if [[ "$command_str" =~ git[[:space:]]+(-C[[:space:]]+[^[:space:]]+[[:space:]]+)?(checkout|switch)([[:space:]]|$) ]]; then
        if [[ "$command_str" =~ git[[:space:]]+(checkout|switch)[[:space:]]+(--|\.)([[:space:]]|$) ]] \
           || [[ "$command_str" =~ git[[:space:]]+checkout[[:space:]]+[^[:space:]]+[[:space:]]+--[[:space:]] ]] \
           || [[ "$command_str" =~ git[[:space:]]+(checkout|switch)[[:space:]]+(-[bB][[:space:]]+)?main([[:space:]]|$) ]]; then
            : # path checkout or switch to main — allow
        else
            block "branch switch in the shared MAIN checkout" \
                "Checkout: $repo_root  (main / primary worktree)" \
                "Branch:   $current_branch" \
                "Command:  $command_str" \
                "" \
                "Switching branches here changes HEAD for EVERY session in this" \
                "tree — the parallel-session hijack. Work in your own worktree:" \
                "" \
                "    sibyl <tag>          # or: scripts/new-claude-session.sh <tag>" \
                "" \
                "Override (deliberate main maintenance): SIBYL_ALLOW_MAIN_GIT=1 <cmd>"
        fi
    fi
    # 1b. Block ALL index / commit / history mutation in the main checkout,
    #     branch-agnostic. The shared tree is READ-ONLY for sessions — every
    #     real edit happens in a worktree. Blocking 'main' commits too (not
    #     just non-main) subsumes the now-retired sibyl-branch-guard's
    #     "don't accidentally commit to main" rule and makes `sibyl -m`
    #     genuinely read-only. `git worktree add`, fetch, pull, status, log
    #     are NOT in the verb set, so worktree creation + inspection still
    #     work. Deliberate main maintenance: SIBYL_ALLOW_MAIN_GIT=1 <cmd>.
    if [[ "$command_str" =~ git[[:space:]]+(-C[[:space:]]+[^[:space:]]+[[:space:]]+)?(add|reset|commit|merge|rebase|stash|cherry-pick)([[:space:]]|$) ]]; then
        block "git mutation in the shared MAIN checkout (read-only for sessions)" \
            "Checkout: $repo_root  (main / primary worktree)" \
            "Branch:   $current_branch" \
            "Command:  $command_str" \
            "" \
            "The shared checkout is read-only — all work happens in worktrees" \
            "(one session = one worktree = one branch):" \
            "" \
            "    sibyl <tag>          # or: scripts/new-claude-session.sh <tag>" \
            "" \
            "Override (deliberate main maintenance): SIBYL_ALLOW_MAIN_GIT=1 <cmd>"
    fi
fi

# Rule 2: if this is a session-owned worktree, refuse checkout/switch off the
# owned branch — that's how staging-on-the-wrong-branch starts.
if [[ -f "$session_file" ]]; then
    session_id=$(jq -r '.id // "<unknown>"' "$session_file")
    session_branch=$(jq -r '.branch // empty' "$session_file")
    if [[ -n "$session_branch" ]] && [[ "$command_str" =~ git[[:space:]]+(checkout|switch)([[:space:]]|$) ]]; then
        # Allow harmless forms: `git checkout -- <file>` (pathspec restore),
        # `git checkout .`, and explicit checkout BACK to session_branch.
        if [[ "$command_str" =~ git[[:space:]]+(checkout|switch)[[:space:]]+(--|\.)[[:space:]]* ]]; then
            : # path-only restore, allow
        elif [[ "$command_str" =~ git[[:space:]]+(checkout|switch)[[:space:]]+(-[bB][[:space:]]+)?${session_branch}([[:space:]]|$) ]]; then
            : # checking out the owned branch itself, allow
        else
            block "checkout would leave session-owned branch" \
                "Session:        $session_id" \
                "Owned branch:   $session_branch" \
                "Command:        $command_str" \
                "" \
                "Leaving the owned branch mid-session is the 2026-05-14 bug-class" \
                "precursor. If you genuinely need to inspect another branch:" \
                "" \
                "    git worktree add /tmp/inspect-<n> <ref>     # cheap, isolated" \
                "    git show <ref>:path/to/file                 # one-shot read" \
                "" \
                "Or start a fresh session for the other branch:" \
                "    scripts/new-claude-session.sh <other-tag>"
        fi
    fi
fi

exit 0
