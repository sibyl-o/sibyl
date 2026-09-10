#!/usr/bin/env bash
# Native git pre-push hook: the fast ruff gate, run before a push reaches CI.
#
# Two-layer model (see CLAUDE.md "Before pushing"):
#   - PROACTIVE: you run `just pre-push` (the full local CI mirror) yourself.
#   - ENFORCED (this hook): the un-missable backstop for the *fast* reds —
#     ruff lint + format, the single most common reason a PR goes red —
#     caught in ~seconds, before the ~25-min CI cycle and before a red push
#     burns runner time.
#
# Deliberately NOT the full gate (no pytest/mypy/OCaml — those stay in
# `just pre-push` + CI): a multi-minute blocking push hook would be
# intolerable, and it would double-run the autonomous dev worker, which
# already gates before it pushes.
#
# Fail-OPEN: any infra hiccup (no ruff, no venv, not the sibyl repo) ALLOWS
# the push — CI is the complete backstop, and a flaky hook must never wedge a
# push. Bypass: `git push --no-verify`  (or SIBYL_SESSION_GUARD_DISABLE=1).
set -uo pipefail

# ── Branch protection for `main` ────────────────────────────────────────────
# GitHub branch protection is Pro-gated on private repos, so this is the
# client-side stand-in. Runs FIRST and is NOT disabled by
# SIBYL_SESSION_GUARD_DISABLE — only `git push --no-verify` bypasses. Mirrors
# scripts/git-hooks/pre-push (the classic-install path), folded in here so the
# protection is live under the WORKTREE workflow too (new-claude-session.sh
# installs THIS hook as .git/hooks/pre-push, shadowing the classic one).
#
# git feeds pre-push the ref updates on stdin: "<local_ref> <local_sha>
# <remote_ref> <remote_sha>". The `[ -t 0 ]` guard skips the read when stdin
# is a terminal (manual/test invocation with no piped refs) so `read` never
# blocks; a real `git push` always pipes the ref list (possibly empty).
if [ ! -t 0 ]; then
    _zero='0000000000000000000000000000000000000000'
    while IFS=' ' read -r _lref _lsha _rref _rsha; do
        [[ "$_rref" != "refs/heads/main" ]] && continue
        if [[ "$_lsha" == "$_zero" ]]; then
            echo "PRE-PUSH REFUSED: deletion of main is blocked. Bypass: git push --no-verify." >&2
            exit 1
        fi
        if [[ "$_rsha" != "$_zero" ]] && ! git merge-base --is-ancestor "$_rsha" "$_lsha" 2>/dev/null; then
            echo "PRE-PUSH REFUSED: non-fast-forward (force) push to main — it would rewrite main's history. Open a PR; bypass: git push --no-verify." >&2
            exit 1
        fi
        if [[ "$(git symbolic-ref --short HEAD 2>/dev/null || echo)" == "main" ]] \
            && [[ -n "$(git status --porcelain --untracked-files=no 2>/dev/null)" ]] \
            && [[ "${SIBYL_ALLOW_DIRTY_PUSH:-0}" != "1" ]]; then
            echo "PRE-PUSH REFUSED: pushing main with uncommitted changes (forgot to commit?). Bypass: SIBYL_ALLOW_DIRTY_PUSH=1 git push  (or git push --no-verify)." >&2
            exit 1
        fi
    done
fi

[[ -n "${SIBYL_SESSION_GUARD_DISABLE:-}" ]] && exit 0

root=$(git rev-parse --show-toplevel 2>/dev/null) || exit 0
cd "$root" 2>/dev/null || exit 0

# Only act in the sibyl project; fail open anywhere else.
[[ -f pyproject.toml ]] || exit 0
grep -q '^name = "sibyl"' pyproject.toml 2>/dev/null || exit 0

# Legacy Serena plans/ guard (PR #2168): instant, machine-local, fails CLOSED on a
# real finding, fails OPEN if the script itself is missing (infra, not a finding).
if [[ -f scripts/check_legacy_plans_dir.sh ]]; then
    bash scripts/check_legacy_plans_dir.sh >/dev/null || {
        bash scripts/check_legacy_plans_dir.sh >&2 || true
        echo "pre-push: blocked by check_legacy_plans_dir.sh (see above); bypass: SIBYL_SKIP_LEGACY_PLANS_CHECK=1 git push" >&2
        exit 1
    }
fi

# Prefer the worktree venv's ruff (no uv cold-start); else a PATH ruff; else
# fail open (CI catches it — don't block a push because ruff isn't installed).
if [[ -x .venv/bin/ruff ]]; then
    ruff_cmd=".venv/bin/ruff"
elif command -v ruff >/dev/null 2>&1; then
    ruff_cmd="ruff"
else
    exit 0
fi

failed=0
lint_report=""
fmt_report=""
if ! lint_report=$("$ruff_cmd" check src/ tests/ 2>&1); then failed=1; fi
if ! fmt_report=$("$ruff_cmd" format --check src/ tests/ 2>&1); then failed=1; fi

if [[ $failed -eq 1 ]]; then
    {
        echo ""
        echo "═══════════════════════════════════════════════════════════════"
        echo "  PRE-PUSH GATE: ruff failed — fix before pushing"
        echo "═══════════════════════════════════════════════════════════════"
        printf '%s\n' "$lint_report" | tail -15
        printf '%s\n' "$fmt_report" | tail -8
        echo ""
        echo "  Fast fix:  ruff check --fix src/ tests/ && ruff format src/ tests/"
        echo "  Full gate: just pre-push"
        echo "  Bypass:    git push --no-verify   (or SIBYL_SESSION_GUARD_DISABLE=1)"
        echo "═══════════════════════════════════════════════════════════════"
    } >&2
    exit 1
fi

exit 0
