#!/usr/bin/env bash
# Research-loop daily digest — posts last-24h summary to Telegram.
#
# Cron: 08:00 ET daily (12:00 UTC, EDT). Pure shell + Python; zero LLM cost.
# The digest itself uses NO claude calls — it just summarizes what the
# audit/hypothesis/tournament routines already produced.

set -euo pipefail

export PATH="$HOME/.local/bin:/home/sibyl/.nvm/versions/node/v24.15.0/bin:$PATH"
export ROUTINE=11-research-digest

LOGDIR=/home/sibyl/claude-routines/logs
mkdir -p "$LOGDIR"
LOG="$LOGDIR/$ROUTINE-$(date -u +%FT%H%M%S).log"

cd /home/sibyl/sibyl

log() { printf '[%s] %s\n' "$(date -u +%FT%T)" "$*" | tee -a "$LOG"; }

# Source the lessons helper so we can emit a routine_outcome row at the
# bottom. Best-effort — broken helper never aborts the digest.
# shellcheck disable=SC1091
source "$(dirname "$0")/_lib_lessons.sh"

# ─── 1. Generate the digest markdown ─────────────────────────────────
log "rendering digest"
DIGEST_OUT="$LOGDIR/digest-$(date -u +%F).md"
if ! uv run python scripts/research_digest.py --window-hours 24 > "$DIGEST_OUT" 2>>"$LOG"; then
    log "ERROR: digest generation failed"
    exit 1
fi
SIZE=$(wc -c < "$DIGEST_OUT")
log "digest written ($SIZE bytes) to $DIGEST_OUT"

# ─── 2. Post to Telegram via the @sibyl_gmk_bot ──────────────────────
# Two delivery paths — try OpenClaw's send-message API first (cleaner),
# fall back to direct Telegram Bot API curl if OpenClaw isn't reachable.
TELEGRAM_USER_ID="${SIBYL_TELEGRAM_USER_ID:-5528870359}"
DELIVERED=0

# Extract bot token from OpenClaw config (already configured + chmod 600 there).
TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-$(jq -r '.channels.telegram.botToken // empty' /home/sibyl/.openclaw/openclaw.json 2>/dev/null)}"

if curl -sS --max-time 5 "http://127.0.0.1:18789/health" >/dev/null 2>&1; then
    log "delivering via OpenClaw gateway"
    # NOTE: openclaw message send needs node on PATH explicitly under cron
    if PATH=/home/sibyl/.nvm/versions/node/v24.15.0/bin:$PATH \
        /home/sibyl/.nvm/versions/node/v24.15.0/bin/openclaw message send \
        --channel telegram --target "$TELEGRAM_USER_ID" \
        --message "$(cat "$DIGEST_OUT")" \
        --json >>"$LOG" 2>&1; then
        DELIVERED=1
        log "delivered via OpenClaw"
    fi
fi

if [ "$DELIVERED" = "0" ] && [ -n "$TELEGRAM_BOT_TOKEN" ]; then
    log "fallback: direct Telegram Bot API"
    HTTP=$(curl -sS -o "$LOG.tg-resp" -w '%{http_code}' \
        -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
        --data-urlencode "chat_id=$TELEGRAM_USER_ID" \
        --data-urlencode "text=$(cat "$DIGEST_OUT")" \
        --data-urlencode "parse_mode=Markdown" 2>&1 || echo "000")
    if [ "$HTTP" = "200" ]; then
        DELIVERED=1
        log "delivered via direct Bot API"
    else
        log "WARN: Telegram delivery failed (HTTP $HTTP); response: $(head -c 200 "$LOG.tg-resp" 2>/dev/null)"
    fi
fi

if [ "$DELIVERED" = "0" ]; then
    log "WARN: digest NOT delivered to Telegram (saved at $DIGEST_OUT)"
fi

# ─── Emit lesson row (cross-side knowledge surface) ───────────────────
# Mac sessions can query "what was in yesterday's digest" via
# `sibyl status lessons --kind routine_outcome --source gmk:11-research-digest`
# or sibyl_lessons() MCP tool. Failure never aborts the routine.
ROUTINE_SUMMARY="research-digest delivered=$DELIVERED size=${SIZE}b"
ROUTINE_DETAIL_JSON=$(jq -nc \
    --arg path "$DIGEST_OUT" \
    --argjson size "${SIZE:-0}" \
    --argjson delivered "$DELIVERED" \
    '{digest_path: $path, size_bytes: $size, delivered_to_telegram: ($delivered == 1)}')
LESSON_DOMAIN="meta"
LESSON_LINKS_JSON=$(jq -nc --arg log "$LOG" --arg digest "$DIGEST_OUT" \
    '{log_path: $log, digest_path: $digest}')
emit_lesson_routine_outcome

log "done"
