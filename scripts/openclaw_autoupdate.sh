#!/usr/bin/env bash
# OpenClaw daily auto-update.
#
# Sequence:
#   1) npm install -g openclaw@latest (idempotent)
#   2) Prune stage dirs for old versions only
#   3) Re-apply mcp__* allowedTools patch (scripts/openclaw_patch.sh)
#   4) openclaw doctor --fix to migrate config schema (skills.entries,
#      plugins.slots) so the gateway doesn't crash-loop and self-clobber
#      ~/.openclaw/openclaw.json on the next restart
#   5) Restart openclaw-gateway.service
#
# Wired up by:
#   ~/.config/systemd/user/openclaw-autoupdate.service (Type=oneshot)
#   ~/.config/systemd/user/openclaw-autoupdate.timer   (daily 05:00)

set -euo pipefail

LOG_PREFIX="openclaw-autoupdate"
log() { printf "[%s] %s\n" "$LOG_PREFIX" "$*"; }

# --- 1) npm install -g openclaw@latest ---
NPM_BIN="$(command -v npm || true)"
if [[ -z "$NPM_BIN" ]]; then
  log "npm not on PATH; sourcing nvm"
  # shellcheck disable=SC1091
  [[ -s "$HOME/.nvm/nvm.sh" ]] && . "$HOME/.nvm/nvm.sh"
fi

# `openclaw --version` outputs "OpenClaw 2026.5.2 (hash)"; pull the bare semver.
get_version() { openclaw --version 2>/dev/null | head -1 | awk '{print $2}'; }

BEFORE_VERSION="$(get_version || echo unknown)"
log "before: openclaw=$BEFORE_VERSION"

npm install -g openclaw@latest --no-audit --no-fund 2>&1 | tail -5

AFTER_VERSION="$(get_version || echo unknown)"
log "after:  openclaw=$AFTER_VERSION"

# --- 2) Prune stale older-version stage dirs ---
# OpenClaw keeps a node_modules stage per version under
# plugin-runtime-deps/openclaw-<ver>-<hash>. Old versions are dead weight.
# Do NOT wipe the current version's stage — that triggers the npm-11
# dedup-walker bug ("Invalid Version:" on @aws-sdk/client-bedrock dedup)
# if any plugin loads before the reinstall completes.
RUNTIME_DEPS_DIR="$HOME/.openclaw/plugin-runtime-deps"
if [[ -d "$RUNTIME_DEPS_DIR" && -n "$AFTER_VERSION" ]]; then
  for stage in "$RUNTIME_DEPS_DIR"/openclaw-*-*; do
    [[ -d "$stage" ]] || continue
    base="$(basename "$stage")"
    if [[ "$base" != openclaw-${AFTER_VERSION}-* ]]; then
      log "removing stale stage dir: $stage"
      rm -rf "$stage"
    fi
  done
fi

# --- 3) Re-apply MCP allowedTools patch ---
PATCH_SCRIPT="/home/sibyl/sibyl/scripts/openclaw_patch.sh"
if [[ -x "$PATCH_SCRIPT" ]]; then
  log "applying mcp__* patch"
  "$PATCH_SCRIPT" || log "patch returned non-zero (continuing)"
else
  log "warn: $PATCH_SCRIPT missing or not executable"
fi

# --- 4) Run doctor --fix to migrate config schema before restart ---
# Each OpenClaw release tweaks the config schema (new skills.entries,
# new plugin slots). Without this, the gateway crash-loops on
# "Invalid config" and self-clobbers ~/.openclaw/openclaw.json.
log "running openclaw doctor --fix"
openclaw doctor --fix 2>&1 | tail -5 || log "doctor --fix returned non-zero (continuing)"

# --- 5) Restart gateway ---
log "restarting openclaw-gateway"
systemctl --user reset-failed openclaw-gateway.service 2>/dev/null || true
systemctl --user restart openclaw-gateway.service

log "done"
