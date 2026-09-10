#!/usr/bin/env bash
# Print recent archived plans from .serena/memories/_archive/plans/
# (the legacy pre-SDD plan archive; moved under Serena's ignored
# `_archive/` pattern 2026-09-09 so it never auto-loads — live
# implementation plans are docs/superpowers/plans/).
#
# Reads `.serena/memories/_archive/plans/_index.md` (maintained by the global
# `~/.claude/hooks/archive-plan.sh` hook on PostToolUse(ExitPlanMode))
# and surfaces the rolling history that's otherwise invisible to a
# fresh Claude Code session.
#
# Usage:
#   show_recent_plans.sh                      → 5 most recent, title + date
#   show_recent_plans.sh --n 10               → 10 most recent
#   show_recent_plans.sh --titles-only [...]  → 1 line per plan, no extras
#   show_recent_plans.sh --body <slug>        → full markdown body of one plan
#   show_recent_plans.sh --index              → raw tail of _index.md (last N lines)
#
# `<slug>` matching is fuzzy: accepts either the bare slug
# (`lets-take-a-look-happy-alpaca`) or the full archive name
# (`2026-05-14_lets-take-a-look-happy-alpaca`). Date prefix may be
# omitted; latest match wins.
#
# Pure read script — no writes, no side-effects beyond stdout. Designed
# for use as a SessionStart hook + a /plans slash-command helper.

set -uo pipefail

script_dir=$(cd "$(dirname "$0")" && pwd -P)
repo_root=$(cd "$script_dir/.." && pwd -P)
plans_dir="$repo_root/.serena/memories/_archive/plans"
index="$plans_dir/_index.md"

n=5
mode=full        # full | titles-only | body | index
body_slug=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --n)
            n="$2"
            shift 2
            ;;
        --titles-only)
            mode=titles-only
            shift
            ;;
        --body)
            mode=body
            body_slug="${2:-}"
            shift 2
            ;;
        --index)
            mode=index
            shift
            ;;
        -h|--help)
            sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "show_recent_plans: unknown flag: $1" >&2
            exit 2
            ;;
    esac
done

# Silently no-op when not in a Sibyl checkout (e.g. SessionStart in a
# subagent worktree that hasn't been initialized with plan archive).
if [[ ! -d "$plans_dir" ]]; then
    exit 0
fi
if [[ ! -f "$index" ]]; then
    exit 0
fi

case "$mode" in
    index)
        # Raw tail of _index.md — most recent N lines verbatim.
        tail -n "$n" "$index"
        ;;
    titles-only)
        # One line per plan: just the date + first-header text.
        # _index.md line shape:
        #   - 2026-05-14 2149Z — [`slug`](FILE) — TITLE
        # Output:
        #   2026-05-14 2149Z  TITLE
        tail -n "$n" "$index" \
            | sed -E 's/^- ([0-9-]+) ([0-9]+Z) — \[`[^`]+`\]\([^)]+\) — (.*)$/\1 \2  \3/'
        ;;
    body)
        if [[ -z "$body_slug" ]]; then
            echo "show_recent_plans --body: slug required" >&2
            exit 2
        fi
        # Match either bare slug or date-prefixed name. Latest match wins.
        match=$(ls "$plans_dir"/*"$body_slug"*.md 2>/dev/null \
            | grep -v -E '_index\.md$' \
            | sort | tail -1)
        if [[ -z "$match" ]]; then
            echo "show_recent_plans --body: no plan matched '$body_slug'" >&2
            exit 1
        fi
        echo "=== $(basename "$match") ==="
        echo
        cat "$match"
        ;;
    full)
        # Human-readable: each entry as a small block — date, slug, title,
        # file path. Operator can copy-paste a slug into `/plans --body`.
        echo "Recent Sibyl plans (.serena/memories/_archive/plans/, legacy archive, most recent first):"
        echo
        tail -n "$n" "$index" | tac 2>/dev/null || tail -n "$n" "$index" | tail -r
        echo
        echo "Browse:  /plans --body <slug>   (or run scripts/show_recent_plans.sh --body <slug>)"
        ;;
esac
