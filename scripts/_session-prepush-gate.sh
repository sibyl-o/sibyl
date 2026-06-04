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

[[ -n "${SIBYL_SESSION_GUARD_DISABLE:-}" ]] && exit 0

root=$(git rev-parse --show-toplevel 2>/dev/null) || exit 0
cd "$root" 2>/dev/null || exit 0

# Only act in the sibyl project; fail open anywhere else.
[[ -f pyproject.toml ]] || exit 0
grep -q '^name = "sibyl"' pyproject.toml 2>/dev/null || exit 0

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
