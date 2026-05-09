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
#   4.5) Re-pin agents.defaults.model.primary to claude-cli/claude-opus-4-7
#      — doctor --fix tends to drift this back to anthropic/claude-opus-4-7
#      (API tier) because both providers are configured and OpenClaw picks
#      the first available. Caused the 2026-04-29 billing-spam incident
#      AND the 2026-05-09 weekly_pm_letter ollama 404 chain (because the
#      pipeline-audit block_deploy on this drift went unfixed for days).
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

# --- 4.5) Re-pin model.primary to claude-cli ---
# `doctor --fix` re-derives agents.defaults.model.primary based on
# configured providers; with both `anthropic` (API tier) and `claude-cli`
# (Max plan) listed, it picks anthropic/claude-opus-4-7 — billing!
# Force back to claude-cli before restart so the gateway boots with
# the correct provider. Idempotent.
OPENCLAW_JSON="$HOME/.openclaw/openclaw.json"
DESIRED_PRIMARY="claude-cli/claude-opus-4-7"
if [[ -f "$OPENCLAW_JSON" ]]; then
  CURRENT_PRIMARY="$(jq -r '.agents.defaults.model.primary // ""' "$OPENCLAW_JSON")"
  if [[ "$CURRENT_PRIMARY" != "$DESIRED_PRIMARY" ]]; then
    log "drift detected: model.primary='$CURRENT_PRIMARY' — re-pinning to $DESIRED_PRIMARY"
    tmp="${OPENCLAW_JSON}.tmp"
    if jq --arg p "$DESIRED_PRIMARY" '.agents.defaults.model.primary = $p' "$OPENCLAW_JSON" > "$tmp"; then
      mv "$tmp" "$OPENCLAW_JSON"
      chmod 600 "$OPENCLAW_JSON"
      log "model.primary re-pinned"
    else
      rm -f "$tmp"
      log "warn: jq re-pin failed, leaving config alone"
    fi
  else
    log "model.primary already $DESIRED_PRIMARY (no drift this cycle)"
  fi
fi

# --- 5) Restart gateway ---
log "restarting openclaw-gateway"
systemctl --user reset-failed openclaw-gateway.service 2>/dev/null || true
systemctl --user restart openclaw-gateway.service

log "done"
