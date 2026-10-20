#!/usr/bin/env bash
# OpenClaw gateway healthcheck.
#
# Pings the gateway, reads the plugin-loaded count and plugin load errors, and
# watches the gateway's agent heartbeat. Alerts via Sibyl's native telegram
# path on failure (uses scripts/lib/telegram_notify.sh with
# SIBYL_TELEGRAM_FAST=1 to skip the OpenClaw CLI — we'd be alerting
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
#
# Exit codes: 1 unit down, 2 HTTP unhealthy, 3 plugins degraded, 4 plugin load
# errors, 5 sibyl-mcp broken, 6 this healthcheck cannot read OpenClaw's answer,
# 7 the agent heartbeat is failing (everything else healthy).
#
# Plugin state comes from machine output: `openclaw plugins list --json`
# (count of `status == "loaded"`) and `openclaw plugins doctor --json`
# (`pluginErrors`), flags checked against OpenClaw 2026.9.2 (3928bad). The
# old scrape of `│ Loaded:` out of the human `openclaw doctor` broke when
# 2026.9.2 stopped printing that row, and the empty scrape defaulted to 0:
# 131 false "loaded=0 < min=3" pages, 2026-10-14..19, with 34 plugins
# loaded. An answer this script cannot read is "healthcheck broken" (exit 6),
# never a measured zero.

set -uo pipefail

LOG_PREFIX="openclaw-healthcheck"
log() { printf "[%s] %s\n" "$LOG_PREFIX" "$*"; }

GATEWAY_URL="${OPENCLAW_GATEWAY_URL:-http://127.0.0.1:18789}"
MIN_PLUGINS="${OPENCLAW_MIN_PLUGINS:-3}"   # anthropic + memory-lancedb + sibyl
STATE_DIR="${OPENCLAW_HC_STATE_DIR:-/tmp}"
NOTIFY="${OPENCLAW_HC_NOTIFY:-/home/sibyl/sibyl/scripts/lib/telegram_notify.sh}"
UPTIME_FILE="${OPENCLAW_HC_UPTIME_FILE:-/proc/uptime}"
SUPPRESS_FILE="$STATE_DIR/openclaw-healthcheck-suppressed"
SUPPRESS_SECS=3600                          # 1 hr between alerts
FAIL_COUNTER_FILE="$STATE_DIR/openclaw-healthcheck-failcount"
REQUIRED_CONSECUTIVE_FAILS=3                # wait for 3 in a row before alerting
GRACE_AFTER_RESTART=300                     # 5min silence after gateway restart

# Agent heartbeat. The gateway runs its `main` agent about hourly and, when the
# run fails, replies "Embedded agent failed before reply: <reason>" into the
# chat on EVERY heartbeat (127 times 2026-10-14..19, "Prompt is too long").
# Two or more in the window is a repeated failure. It alerts once per state
# change (failing / recovered), at most once per cool-down, through its own
# state file — never the shared suppress file above, which would let a plugin
# alert swallow the heartbeat change or the reverse.
HEARTBEAT_STATE_FILE="$STATE_DIR/openclaw-healthcheck-heartbeat"
HEARTBEAT_WINDOW="${OPENCLAW_HEARTBEAT_WINDOW:-3h}"
HEARTBEAT_FAIL_MIN="${OPENCLAW_HEARTBEAT_FAIL_MIN:-2}"
HEARTBEAT_COOLDOWN_SECS="${OPENCLAW_HEARTBEAT_COOLDOWN_SECS:-3600}"
HEARTBEAT_PATTERN="Embedded agent failed before reply"
JOURNAL_TIMEOUT_SECS=30   # the unit has TimeoutStartUSec=infinity (gmk 10-19)

# The notifier posts parse_mode=Markdown, where an unpaired _ * ` [ is a 400 —
# and alert() arms the suppress file whether or not the send landed. Bodies
# carry outside text (journal lines, plugin ids, journalctl errors) and names
# like OPENCLAW_BIN, so send() turns those four into spaces in what it sends;
# the journal log keeps the raw text.
md_plain() {
    local s="$1"
    printf '%s' "${s//[_*\`\[]/ }"
}

in_grace_window() {
    # Skip alerts during the GRACE_AFTER_RESTART window after the
    # gateway came up. Picks up via systemd's ActiveEnterTimestampMonotonic.
    # Whole seconds on both sides: awk printing `$1*1000000` went to exponent
    # form (1.64555e+10), the arithmetic error aborted the caller's `if`, and
    # 90 degraded runs logged "ok" (gmk journal, 2026-10-14..17).
    local enter_us enter_s now_s
    enter_us="$(systemctl --user show openclaw-gateway.service \
        -p ActiveEnterTimestampMonotonic --value 2>/dev/null || echo 0)"
    [[ "$enter_us" =~ ^[0-9]+$ ]] || return 1
    (( enter_us == 0 )) && return 1
    enter_s=$(( enter_us / 1000000 ))
    now_s="$(awk '{ printf "%d", $1 }' "$UPTIME_FILE" 2>/dev/null)"
    [[ "$now_s" =~ ^[0-9]+$ ]] || return 1
    (( now_s - enter_s < GRACE_AFTER_RESTART ))
}

bump_failcount() {
    local count=0
    [[ -f "$FAIL_COUNTER_FILE" ]] && count=$(<"$FAIL_COUNTER_FILE")
    [[ "$count" =~ ^[0-9]+$ ]] || count=0
    count=$((count + 1))
    echo "$count" > "$FAIL_COUNTER_FILE"
    echo "$count"
}

# Returns 0 only when the notifier says it delivered. alert() ignores the rc
# (unchanged); the heartbeat records its new state only on a delivery.
send() {
    local subject="$1"
    local body="$2"
    log "ALERT: $subject"
    log "  body: $body"
    if [[ ! -r "$NOTIFY" ]]; then
        log "telegram_notify not readable: $NOTIFY"
        return 1
    fi
    local rc=0
    SIBYL_TELEGRAM_FAST=1 "$NOTIFY" "$(md_plain "$subject")" "$(md_plain "$body")" || rc=$?
    (( rc == 0 )) || log "telegram_notify failed (rc=$rc)"
    return "$rc"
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

    send "$subject" "$body" || true
    touch "$SUPPRESS_FILE"
}

resolve_openclaw() {
    # The unit puts the nvm bin on PATH; a manual run from an ssh shell may not.
    if [[ -n "${OPENCLAW_BIN:-}" ]]; then
        [[ -x "$OPENCLAW_BIN" ]] && printf '%s' "$OPENCLAW_BIN"
        return 0
    fi
    local found cand
    found="$(command -v openclaw 2>/dev/null)"
    if [[ -n "$found" ]]; then
        printf '%s' "$found"
        return 0
    fi
    # Highest node version, not the last by text (v9.11.2 sorts after v24.15.0).
    for cand in "$HOME"/.nvm/versions/node/*/bin/openclaw; do
        [[ -x "$cand" ]] && printf '%s\n' "$cand"
    done | sort -V | sed -n '$p'
}

# Runs openclaw with its own directory first on PATH. The nvm binary's shebang
# is `#!/usr/bin/env node`; from an ssh shell that finds /usr/bin/node v20.19.2,
# which openclaw refuses (gmk 2026-10-19: rc=1 "Node.js >=22.22.3 <23,
# >=24.15.0 <25, or >=25.9.0 is required"). Only an absolute directory is
# prepended — an empty PATH element is the current directory.
run_openclaw() {
    local dir="${OPENCLAW%/*}"
    [[ "$dir" == /* ]] || dir=""
    timeout 60 env PATH="${dir:+$dir:}$PATH" "$OPENCLAW" "$@"
}

# Heartbeat state change, deduplicated. Sets HEARTBEAT_FAILING=1 when failing.
# Returns 1 when the gateway journal cannot be read.
HEARTBEAT_FAILING=0
HEARTBEAT_READ_ERR=""
check_heartbeat() {
    # Gateway lines come from stdout only; journalctl's own diagnostics go to
    # stderr and are kept apart, so a warning can never count as a gateway line
    # (a healthy read on gmk 10-19: 208 stdout lines, 0 stderr lines).
    local journal err_file err="" rc=0
    err_file="$(mktemp "${TMPDIR:-/tmp}/openclaw-hc-journal.XXXXXX" 2>/dev/null)" || err_file=/dev/null
    journal="$(timeout "$JOURNAL_TIMEOUT_SECS" journalctl --user -u openclaw-gateway.service \
        --since "-$HEARTBEAT_WINDOW" --no-pager -o cat 2>"$err_file")" || rc=$?
    if [[ "$err_file" != /dev/null ]]; then
        err="$(sed -n 1p "$err_file")"
        rm -f "$err_file"
    fi
    if (( rc != 0 )); then
        HEARTBEAT_READ_ERR="journalctl rc=$rc${err:+: $err}"
        return 1
    fi
    # An active gateway always logs inside the window (gmk 10-14..19: 5,274
    # lines, largest gap 168 s). rc 0 with no gateway line — empty, or only
    # "No journal files were opened" / "-- No entries --" — is a read that saw
    # nothing, never "0 failures".
    if ! printf '%s\n' "$journal" | grep -v -e '^[[:space:]]*$' \
            -e '^No journal files were' -e '^-- No entries --' >/dev/null; then
        local first
        first="$(printf '%s\n' "$journal" | grep -v '^[[:space:]]*$' | sed -n 1p)"
        first="${first:-$err}"
        HEARTBEAT_READ_ERR="no gateway lines in the last $HEARTBEAT_WINDOW${first:+: $first}"
        return 1
    fi
    local fails last now state
    fails="$(printf '%s\n' "$journal" | grep -cF "$HEARTBEAT_PATTERN")"
    # 300 characters, not bytes (GNU cut -c counts bytes and split a UTF-8
    # character on gmk); jq slices by codepoint.
    last="$(printf '%s\n' "$journal" | grep -F "$HEARTBEAT_PATTERN" | sed -n '$p' \
        | jq -Rr '.[0:300]' 2>/dev/null)"
    now="$(date +%s)"
    if (( fails >= HEARTBEAT_FAIL_MIN )); then
        state="failing"
        HEARTBEAT_FAILING=1
    else
        state="ok"
    fi

    # No state file = "ok since the epoch": a healthy first run says nothing.
    local prev_state="ok" prev_ts=0 line
    if [[ -f "$HEARTBEAT_STATE_FILE" ]]; then
        line="$(<"$HEARTBEAT_STATE_FILE")"
        read -r prev_state prev_ts <<<"$line"
        [[ "$prev_state" == "failing" ]] || prev_state="ok"
        [[ "$prev_ts" =~ ^[0-9]+$ ]] || prev_ts=0
        # A stamp from the future (clock stepped back) would hold the cool-down
        # until the clock caught up.
        (( 10#$prev_ts > now )) && prev_ts=0
    fi

    if [[ "$state" == "$prev_state" ]]; then
        log "heartbeat $state (failures=$fails in last $HEARTBEAT_WINDOW)"
        return 0
    fi
    if (( now - prev_ts < HEARTBEAT_COOLDOWN_SECS )); then
        log "heartbeat $prev_state -> $state held by cool-down ($(( now - prev_ts ))s < ${HEARTBEAT_COOLDOWN_SECS}s)"
        return 0
    fi
    # Record the new state only once it is delivered: a failed send leaves the
    # old state, so the next run (2 min) sends again.
    local subject body
    if [[ "$state" == "failing" ]]; then
        subject="OpenClaw agent heartbeat failing"
        body="$fails failures in the last $HEARTBEAT_WINDOW (journalctl --user -u openclaw-gateway.service). Last: $last"
    else
        subject="OpenClaw agent heartbeat recovered"
        body="$fails failures in the last $HEARTBEAT_WINDOW (below $HEARTBEAT_FAIL_MIN)"
    fi
    if send "$subject" "$body"; then
        # A write failure is logged here, never returned: this function's rc
        # means "the journal could not be read".
        { printf '%s %s\n' "$state" "$now" > "$HEARTBEAT_STATE_FILE"; } 2>/dev/null \
            || log "cannot write $HEARTBEAT_STATE_FILE; the alert may repeat next run"
    else
        log "heartbeat $prev_state -> $state not recorded; retrying next run"
    fi
    return 0
}

# Prints the integer a jq filter yields from $1, or fails (rc 1) when it cannot.
json_count() {
    local out
    out="$(printf '%s' "$1" | jq -er "$2" 2>/dev/null)" || return 1
    [[ "$out" =~ ^[0-9]+$ ]] || return 1
    printf '%s' "$out"
}

# --- 0) Settings must be numbers: `(( fails >= 2x ))` is a syntax error that
# makes an `if` false (a failing heartbeat read as ok), and a bare word is an
# unbound variable under set -u (the script dies with no alert). ---
bad_settings=""
[[ "$HEARTBEAT_FAIL_MIN" =~ ^[1-9][0-9]*$ ]] || bad_settings+=" OPENCLAW_HEARTBEAT_FAIL_MIN=$HEARTBEAT_FAIL_MIN"
[[ "$HEARTBEAT_COOLDOWN_SECS" =~ ^(0|[1-9][0-9]*)$ ]] || bad_settings+=" OPENCLAW_HEARTBEAT_COOLDOWN_SECS=$HEARTBEAT_COOLDOWN_SECS"
[[ "$MIN_PLUGINS" =~ ^(0|[1-9][0-9]*)$ ]] || bad_settings+=" OPENCLAW_MIN_PLUGINS=$MIN_PLUGINS"
if [[ -n "$bad_settings" ]]; then
    alert "OpenClaw healthcheck broken" "not a whole number (FAIL_MIN at least 1):$bad_settings"
    exit 6
fi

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

# --- 3) Agent heartbeat: repeated failures, once per state change ---
if ! check_heartbeat; then
    alert "OpenClaw healthcheck broken" \
        "cannot read the openclaw-gateway journal: ${HEARTBEAT_READ_ERR:-no output}"
    exit 6
fi

# --- 4) Plugins: loaded count >= MIN_PLUGINS, load errors == 0 ---
OPENCLAW="$(resolve_openclaw)"
if [[ -z "$OPENCLAW" ]]; then
    alert "OpenClaw healthcheck broken" \
        "openclaw binary not found (OPENCLAW_BIN, PATH, ~/.nvm/versions/node/*/bin)"
    exit 6
fi

list_json="$(run_openclaw plugins list --json 2>/dev/null)"
list_rc=$?
if ! loaded="$(json_count "$list_json" \
        '.plugins | if type == "array" then map(select(.status == "loaded")) | length
                    else error("no plugins array") end')"; then
    alert "OpenClaw healthcheck broken" \
        "cannot read 'openclaw plugins list --json' (rc=$list_rc, ${#list_json} chars)"
    exit 6
fi

# `plugins doctor --json` exits 1 when it reports errors, so its rc is not the
# readability test; the parse is.
doctor_json="$(run_openclaw plugins doctor --json 2>/dev/null)"
doctor_rc=$?
if ! errors="$(json_count "$doctor_json" \
        '.pluginErrors | if type == "array" then length
                         else error("no pluginErrors array") end')"; then
    alert "OpenClaw healthcheck broken" \
        "cannot read 'openclaw plugins doctor --json' (rc=$doctor_rc, ${#doctor_json} chars)"
    exit 6
fi

if (( loaded < MIN_PLUGINS )); then
    alert "OpenClaw plugins degraded" "loaded=$loaded < min=$MIN_PLUGINS"
    exit 3
fi
if (( errors > 0 )); then
    failing_ids="$(printf '%s' "$doctor_json" | jq -r '[.pluginErrors[] | .id // "?"] | join(", ")' 2>/dev/null)"
    alert "OpenClaw plugin errors" \
        "errors=$errors (${failing_ids:-ids unreadable}; run: openclaw plugins doctor)"
    exit 4
fi

# --- 5) sibyl-mcp must be runnable (the bridge to the Sibyl ops portal) ---
if [[ -x /home/sibyl/sibyl/.venv/bin/sibyl-mcp ]]; then
    if ! /home/sibyl/sibyl/.venv/bin/sibyl-mcp --help >/dev/null 2>&1; then
        alert "sibyl-mcp broken" "/home/sibyl/sibyl/.venv/bin/sibyl-mcp --help failed"
        exit 5
    fi
fi

# Healthy. Clear suppress marker + fail counter so the next outage
# can alert immediately (after REQUIRED_CONSECUTIVE_FAILS new fails).
rm -f "$SUPPRESS_FILE" "$FAIL_COUNTER_FILE"
if (( HEARTBEAT_FAILING )); then
    log "plugins ok: loaded=$loaded errors=$errors http=$http_code; agent heartbeat failing"
    exit 7
fi
log "ok: loaded=$loaded errors=$errors http=$http_code"
exit 0
