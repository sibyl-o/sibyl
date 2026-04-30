#!/usr/bin/env bash
# Telegram delivery helper for sibyl routines.
#
# Usage (sourced):
#     source /home/sibyl/sibyl/scripts/lib/telegram_notify.sh
#     telegram_notify "Subject" "Body line 1\nBody line 2"
#
# Usage (executed):
#     scripts/lib/telegram_notify.sh "Subject" "Body"
#
# By default tries OpenClaw gateway first (cleaner — gets logged in the
# chat), then falls back to direct Telegram Bot API. The OpenClaw CLI
# path spawns a 1.6 GB Node process and burns ~28s of CPU per send,
# which is fine for low-frequency routines (research digest etc.) but
# catastrophic for high-frequency alert crons. Set SIBYL_TELEGRAM_FAST=1
# in the caller's environment to skip OpenClaw and use only the direct
# Bot API path (~50ms, no memory cost).

telegram_notify() {
    local subject="$1"
    local body="$2"
    local user_id="${SIBYL_TELEGRAM_USER_ID:-5528870359}"
    local message
    message="*${subject}*"$'\n'"${body}"

    local bot_token="${TELEGRAM_BOT_TOKEN:-}"
    if [ -z "$bot_token" ] && [ -r /home/sibyl/.openclaw/openclaw.json ]; then
        bot_token=$(jq -r '.channels.telegram.botToken // empty' \
            /home/sibyl/.openclaw/openclaw.json 2>/dev/null || true)
    fi

    # Fast path for alert/maintenance scripts: skip the OpenClaw CLI
    # (1.6 GB Node spawn) and go straight to Bot API.
    if [ "${SIBYL_TELEGRAM_FAST:-0}" != "1" ]; then
        if curl -sS --max-time 5 "http://127.0.0.1:18789/health" >/dev/null 2>&1; then
            if timeout 10 env \
                PATH=/home/sibyl/.nvm/versions/node/v24.15.0/bin:$PATH \
                /home/sibyl/.nvm/versions/node/v24.15.0/bin/openclaw message send \
                --channel telegram --target "$user_id" \
                --message "$message" --json >/dev/null 2>&1; then
                return 0
            fi
        fi
    fi

    if [ -n "$bot_token" ]; then
        local http
        http=$(curl -sS --max-time 10 -o /dev/null -w '%{http_code}' \
            -X POST "https://api.telegram.org/bot${bot_token}/sendMessage" \
            --data-urlencode "chat_id=$user_id" \
            --data-urlencode "text=$message" \
            --data-urlencode "parse_mode=Markdown" 2>/dev/null || echo "000")
        [ "$http" = "200" ] && return 0
    fi

    return 1
}

# When executed directly (not sourced), forward CLI args.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    if [ $# -lt 2 ]; then
        echo "usage: $0 <subject> <body>" >&2
        exit 2
    fi
    telegram_notify "$1" "$2"
fi
