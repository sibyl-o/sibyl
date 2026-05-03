#!/usr/bin/env bash
# OpenClaw gateway healthcheck.
#
# Pings the gateway and the doctor's plugin-loaded count, alerts via
# Sibyl's native telegram path on failure (uses scripts/lib/telegram_notify.sh
# with SIBYL_TELEGRAM_FAST=1 to skip the OpenClaw CLI — we'd be alerting
# *because* the gateway is down).
#
# Wired up by:
#   ~/.config/systemd/user/openclaw-healthcheck.service (Type=oneshot)
#   ~/.config/systemd/user/openclaw-healthcheck.timer   (every 2min)
#
# Manual run:
#   /home/sibyl/sibyl/scripts/openclaw_healthcheck.sh
#
# Quiet exit on healthy. Non-zero + Telegram alert on degraded/down.

set -uo pipefail

LOG_PREFIX="openclaw-healthcheck"
log() { printf "[%s] %s\n" "$LOG_PREFIX" "$*"; }

GATEWAY_URL="${OPENCLAW_GATEWAY_URL:-http://127.0.0.1:18789}"
MIN_PLUGINS="${OPENCLAW_MIN_PLUGINS:-3}"   # anthropic + memory-lancedb + sibyl
SUPPRESS_FILE="/tmp/openclaw-healthcheck-suppressed"
SUPPRESS_SECS=3600                          # 1 hr between alerts
FAIL_COUNTER_FILE="/tmp/openclaw-healthcheck-failcount"
REQUIRED_CONSECUTIVE_FAILS=3                # wait for 3 in a row before alerting
GRACE_AFTER_RESTART=300                     # 5min silence after gateway restart

in_grace_window() {
    # Skip alerts during the GRACE_AFTER_RESTART window after the
    # gateway came up. Picks up via systemd's ActiveEnterTimestamp.
    local enter_ts
    enter_ts="$(systemctl --user show openclaw-gateway.service \
        -p ActiveEnterTimestampMonotonic --value 2>/dev/null || echo 0)"
    [[ -z "$enter_ts" || "$enter_ts" == "0" ]] && return 1
    local now_us
    now_us="$(awk '{print $1*1000000}' /proc/uptime)"
    local age_sec=$(( (now_us - enter_ts) / 1000000 ))
    (( age_sec < GRACE_AFTER_RESTART ))
}

bump_failcount() {
    local count=0
    [[ -f "$FAIL_COUNTER_FILE" ]] && count=$(<"$FAIL_COUNTER_FILE")
    count=$((count + 1))
    echo "$count" > "$FAIL_COUNTER_FILE"
    echo "$count"
}

reset_failcount() {
    rm -f "$FAIL_COUNTER_FILE"
}

alert() {
    local subject="$1"
    local body="$2"
    local count
    count="$(bump_failcount)"

    if in_grace_window; then
        log "fail in grace window after gateway restart (count=$count); not alerting yet"
        return 0
    fi

    if (( count < REQUIRED_CONSECUTIVE_FAILS )); then
        log "fail $count/$REQUIRED_CONSECUTIVE_FAILS; not alerting yet ($subject)"
        return 0
    fi

    if [[ -f "$SUPPRESS_FILE" ]]; then
        local age_sec
        age_sec=$(( $(date +%s) - $(stat -c %Y "$SUPPRESS_FILE") ))
        if (( age_sec < SUPPRESS_SECS )); then
            log "alert suppressed (last sent ${age_sec}s ago < ${SUPPRESS_SECS}s)"
            return 0
        fi
    fi

    log "ALERT: $subject"
    log "  body: $body"

    if [[ -r /home/sibyl/sibyl/scripts/lib/telegram_notify.sh ]]; then
        SIBYL_TELEGRAM_FAST=1 \
            /home/sibyl/sibyl/scripts/lib/telegram_notify.sh \
            "$subject" "$body" || log "telegram_notify failed"
    fi

    touch "$SUPPRESS_FILE"
}

# --- 1) systemd unit must be active ---
if ! systemctl --user is-active --quiet openclaw-gateway.service; then
    state="$(systemctl --user is-active openclaw-gateway.service 2>&1 || true)"
    alert "OpenClaw gateway down" "systemd: $state"
    exit 1
fi

# --- 2) Gateway HTTP must respond (any 2xx/3xx/4xx ok; only timeout/5xx is fail) ---
http_code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$GATEWAY_URL/__openclaw__/canvas/" 2>/dev/null || echo 000)"
if [[ "$http_code" == "000" ]] || [[ "$http_code" -ge 500 ]]; then
    alert "OpenClaw gateway HTTP unhealthy" "GET $GATEWAY_URL/__openclaw__/canvas/ -> $http_code"
    exit 2
fi

# --- 3) Doctor: plugins loaded count >= MIN_PLUGINS, errors == 0 ---
doctor_out="$(timeout 60 openclaw doctor 2>&1 || true)"
loaded=$(printf '%s\n' "$doctor_out" | grep -E '^\│ +Loaded:' | head -1 | awk '{print $3}')
errors=$(printf '%s\n' "$doctor_out" | grep -E '^\│ +Errors:' | head -1 | awk '{print $3}')

loaded="${loaded:-0}"
errors="${errors:-0}"

if [[ "$loaded" -lt "$MIN_PLUGINS" ]]; then
    alert "OpenClaw plugins degraded" "loaded=$loaded < min=$MIN_PLUGINS"
    exit 3
fi
if [[ "$errors" -gt 0 ]]; then
    alert "OpenClaw plugin errors" "errors=$errors (run: openclaw doctor)"
    exit 4
fi

# --- 4) sibyl-mcp must be runnable (the bridge to the Sibyl ops portal) ---
if [[ -x /home/sibyl/sibyl/.venv/bin/sibyl-mcp ]]; then
    if ! /home/sibyl/sibyl/.venv/bin/sibyl-mcp --help >/dev/null 2>&1; then
        alert "sibyl-mcp broken" "/home/sibyl/sibyl/.venv/bin/sibyl-mcp --help failed"
        exit 5
    fi
fi

# Healthy. Clear suppress marker + fail counter so the next outage
# can alert immediately (after REQUIRED_CONSECUTIVE_FAILS new fails).
rm -f "$SUPPRESS_FILE" "$FAIL_COUNTER_FILE"
log "ok: loaded=$loaded errors=$errors http=$http_code"
exit 0
