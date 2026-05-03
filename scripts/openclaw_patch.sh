#!/usr/bin/env bash
# Patch OpenClaw's anthropic cli-backend to broaden the --allowedTools glob from
# `mcp__openclaw__*` to `mcp__*` so tools from third-party MCP servers (notably
# the Sibyl ops-portal MCP server registered via ~/.openclaw/extensions/sibyl/)
# are callable from the inner claude CLI subprocess.
#
# IDEMPOTENT. Run after every `npm install -g openclaw` upgrade.
#
# Why this is needed:
#   OpenClaw 2026.4.x hardcodes `--allowedTools mcp__openclaw__*` in
#   dist/extensions/anthropic/cli-backend.js. There is no public config knob
#   that broadens it without redefining the entire args array, which would
#   couple Sibyl to OpenClaw's internal arg list.
#
# What this does:
#   sed-replaces the literal "mcp__openclaw__*" with "mcp__*" in the two
#   occurrences (fresh + resume args). Verifies after.
#
# Reverting:
#   `npm install -g openclaw` reinstalls the package and reverts the patch.
#   No explicit revert is needed — just don't re-run this script.

set -euo pipefail

OPENCLAW_PKG="${OPENCLAW_PKG:-}"
if [[ -z "$OPENCLAW_PKG" ]]; then
  if command -v npm >/dev/null 2>&1; then
    OPENCLAW_PKG="$(npm root -g 2>/dev/null)/openclaw"
  fi
fi

# OpenClaw moved the literal across releases. Search the entire dist tree
# for any file containing "mcp__openclaw__*" and patch each one. Idempotent.
DIST_ROOT="$OPENCLAW_PKG/dist"
if [[ ! -d "$DIST_ROOT" ]]; then
  echo "openclaw-patch: dist dir not found: $DIST_ROOT" >&2
  exit 1
fi

mapfile -t TARGETS < <(grep -rl '"mcp__openclaw__\*"' "$DIST_ROOT" 2>/dev/null || true)

if [[ ${#TARGETS[@]} -eq 0 ]]; then
  if grep -rq '"mcp__\*"' "$DIST_ROOT" 2>/dev/null; then
    echo "openclaw-patch: already patched, nothing to do."
    exit 0
  fi
  echo "openclaw-patch: WARNING — neither original nor patched glob found in $DIST_ROOT." >&2
  echo "openclaw-patch: OpenClaw may have changed its allowedTools handling." >&2
  exit 2
fi

for TARGET in "${TARGETS[@]}"; do
  cp "$TARGET" "$TARGET.bak.$(date +%s)"
  sed -i 's|"mcp__openclaw__\*"|"mcp__*"|g' "$TARGET"
  echo "openclaw-patch: patched $TARGET"
done

echo "openclaw-patch: verifying..."
grep -rnE 'mcp__\*|mcp__openclaw__\*' "$DIST_ROOT" 2>/dev/null | head -10
echo "openclaw-patch: now restart the gateway to pick up: systemctl --user restart openclaw-gateway"
