#!/usr/bin/env bash
# Chat-ops consumer + expirer.
#
# Cron: every minute. Two passes per invocation:
#   1. expire_pending — sweeps actions past their expires_at
#   2. consume — processes confirmed/denied actions and applies side effects
#
# Currently handles HALT only. Future PRs add GATE/TRADE/PROMOTE/DEPRECATE
# consumers (each is a small function in its own module under sibyl.<area>;
# this routine just dispatches them).
#
# Pure shell + Python; zero LLM cost.

set -euo pipefail

export PATH="$HOME/.local/bin:/home/sibyl/.nvm/versions/node/v24.15.0/bin:$PATH"
export ROUTINE=12-chatops-consumer

LOGDIR=/home/sibyl/claude-routines/logs
mkdir -p "$LOGDIR"
LOG="$LOGDIR/$ROUTINE-$(date -u +%FT%H).log"   # hourly rollover (this fires every minute)

cd /home/sibyl/sibyl

log() { printf '[%s] %s\n' "$(date -u +%FT%T)" "$*" >> "$LOG"; }

# ─── 1. Expire pending past their window ──────────────────────────────
EXP_OUT=$(uv run sibyl chatops expire 2>&1) || true
log "expire: $EXP_OUT"

# ─── 2. Consume confirmed/denied actions ──────────────────────────────
CONS_OUT=$(uv run sibyl chatops consume 2>&1) || true
log "consume: $CONS_OUT"
