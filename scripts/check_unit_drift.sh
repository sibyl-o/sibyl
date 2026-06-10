#!/usr/bin/env bash
# Detect drift between repo systemd units and what's installed on this box.
#
# Background: sync_user_units.sh copies repo files INTO ~/.config/systemd/user/
# in a forward-only direction. If an operator hand-edits a unit on the box
# (e.g. ad-hoc `sed -i` during an incident), the repo never sees the change.
# Next `git pull` either silently overwrites it (drift fixes itself, but
# the operator's local intent is lost) or — if the unit isn't in the repo
# at all — the local copy persists forever as an orphan.
#
# This check emits two categories of drift to data/unit_drift.json:
#   1. ``modified`` — repo file and installed file differ (operator
#      edited the live unit, OR a sync hadn't run)
#   2. ``orphan_installed`` — installed file has no corresponding repo
#      source (manual install never committed to the repo)
#   3. ``orphan_repo`` — repo file with no installed counterpart (operator
#      removed it from disk; sync hasn't run since)
#
# Exits 0 unconditionally. Output is JSON so a dashboard / alerting
# layer can consume it. Driven by sibyl-unit-drift.timer (daily).
#
# Tier-2 audit follow-up (2026-05-21). Memory entry:
#   feedback_branch_switch_hook_collision.md — class of "fix landed on
#   gmk only, repo doesn't know" maps to category 2 above.

set -uo pipefail

SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)/deploy/systemd-user"
DST_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
OUTPUT="$(cd "$(dirname "$0")/.." && pwd)/data/unit_drift.json"
NOW=$(date -u +%FT%TZ)

mkdir -p "$(dirname "$OUTPUT")"

# Tools we need.
if ! command -v jq >/dev/null 2>&1; then
    cat > "$OUTPUT" <<EOF
{"ts": "$NOW", "error": "jq not installed", "modified": [], "orphan_installed": [], "orphan_repo": []}
EOF
    exit 0
fi

# Patterns we consider in-scope. Conservative: only unit files we
# actually manage (gh-runner-*, sibyl-*, sibyl-ci.slice, plus the
# un-prefixed ibgateway.service — checked into deploy/systemd-user/
# after the 2026-06-09 audit so it stops rotting as a gmk-only orphan).
# Avoids false-positive drift on user-installed things like
# vscode-tunnels.
MANAGED_GLOB='@(gh-runner*|sibyl-*|ibgateway).@(service|timer|slice)'

# ── Pass 1: walk repo files, check each against installed copy ──
modified=()
orphan_repo=()
shopt -s nullglob extglob
for src in "$SRC_DIR"/*.service "$SRC_DIR"/*.timer "$SRC_DIR"/*.slice; do
    name=$(basename "$src")
    [[ "$name" == $MANAGED_GLOB ]] || continue
    dst="$DST_DIR/$name"
    if [ ! -e "$dst" ]; then
        orphan_repo+=("$name")
    elif ! cmp -s "$src" "$dst"; then
        # Compute a small diff summary — first 3 changed lines.
        diff_summary=$(diff -u "$dst" "$src" 2>/dev/null \
                       | grep -E '^[+-][^+-]' \
                       | head -3 \
                       | tr '\n' '|' \
                       | sed 's/|$//')
        modified+=("$(printf '{"name":"%s","installed_path":"%s","repo_path":"%s","diff_head":"%s"}' \
                      "$name" "$dst" "$src" "${diff_summary//\"/\\\"}")")
    fi
done

# ── Pass 2: walk installed files, find orphans ──
orphan_installed=()
for dst in "$DST_DIR"/*.service "$DST_DIR"/*.timer "$DST_DIR"/*.slice; do
    [ -e "$dst" ] || continue
    name=$(basename "$dst")
    [[ "$name" == $MANAGED_GLOB ]] || continue
    src="$SRC_DIR/$name"
    if [ ! -e "$src" ]; then
        orphan_installed+=("$name")
    fi
done

# ── Emit JSON ──
mod_json="[$(IFS=,; echo "${modified[*]:-}")]"
orphan_inst_json=$(printf '%s\n' "${orphan_installed[@]:-}" | jq -R . | jq -cs .)
orphan_repo_json=$(printf '%s\n' "${orphan_repo[@]:-}" | jq -R . | jq -cs .)

# jq -R . on an empty stdin emits [""] not []; filter empty strings out.
orphan_inst_json=$(echo "$orphan_inst_json" | jq -c '[.[] | select(. != "")]')
orphan_repo_json=$(echo "$orphan_repo_json" | jq -c '[.[] | select(. != "")]')

total=$(( ${#modified[@]} + ${#orphan_installed[@]} + ${#orphan_repo[@]} ))

cat > "$OUTPUT" <<EOF
{
  "ts": "$NOW",
  "src_dir": "$SRC_DIR",
  "dst_dir": "$DST_DIR",
  "drift_count": $total,
  "modified": $mod_json,
  "orphan_installed": $orphan_inst_json,
  "orphan_repo": $orphan_repo_json
}
EOF

# Human summary on stderr so a CLI run gives feedback too.
if [ "$total" -gt 0 ]; then
    echo "unit-drift: $total drift item(s)" >&2
    [ "${#modified[@]}" -gt 0 ] && echo "  modified:         ${#modified[@]}" >&2
    [ "${#orphan_installed[@]}" -gt 0 ] && echo "  orphan installed: ${#orphan_installed[@]} (${orphan_installed[*]})" >&2
    [ "${#orphan_repo[@]}" -gt 0 ] && echo "  orphan in repo:   ${#orphan_repo[@]} (${orphan_repo[*]})" >&2
else
    echo "unit-drift: clean" >&2
fi
exit 0
