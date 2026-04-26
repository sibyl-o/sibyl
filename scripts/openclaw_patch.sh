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

TARGET="$OPENCLAW_PKG/dist/extensions/anthropic/cli-backend.js"

if [[ ! -f "$TARGET" ]]; then
  echo "openclaw-patch: target not found: $TARGET" >&2
  echo "openclaw-patch: set OPENCLAW_PKG to the openclaw package root if non-default." >&2
  exit 1
fi

if grep -q '"mcp__openclaw__\*"' "$TARGET"; then
  cp "$TARGET" "$TARGET.bak.$(date +%s)"
  sed -i 's|"mcp__openclaw__\*"|"mcp__*"|g' "$TARGET"
  echo "openclaw-patch: patched $TARGET (backup written)."
elif grep -q '"mcp__\*"' "$TARGET"; then
  echo "openclaw-patch: already patched, nothing to do."
else
  echo "openclaw-patch: WARNING — neither original nor patched glob found in $TARGET." >&2
  echo "openclaw-patch: OpenClaw may have changed its allowedTools handling." >&2
  echo "openclaw-patch: file head:" >&2
  head -50 "$TARGET" >&2
  exit 2
fi

echo "openclaw-patch: verifying..."
grep -nE 'allowedTools|mcp__' "$TARGET" | head -10
echo "openclaw-patch: now restart the gateway to pick up: systemctl --user restart openclaw-gateway"
