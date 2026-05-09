#!/usr/bin/env bash
# Reset latched paper-trader kill switches at the UTC day boundary.
#
# Runs daily at 00:05 UTC via sibyl-paper-killswitch-reset.timer.
#
# Background: KillSwitch.reset() exists but has no automated caller. By
# design (see kill_switch.py:H6), the switch latches indefinitely after a
# trip and requires manual reset() — correct for live trading, wrong for
# paper traders that feed the online-learning flywheel. This script makes
# paper-mode traders auto-recover at the UTC day boundary so settlement
# events keep flowing.
#
# Logic per state file:
#   IF kill_switch.triggered == true AND kill_switch.current_day < today:
#     1. systemctl --user stop sibyl-paper-{domain}.service  (prevent
#        in-memory state from clobbering our edit)
#     2. jq edit (atomic via tmp + mv): clear kill_switch + drawdown
#     3. systemctl --user start sibyl-paper-{domain}.service
#     4. log to stderr
#
# DrawdownMonitor has no public reset() so we mutate its persisted state
# directly. PnLTracker.save_checkpoint preserves whatever we put in the
# JSON on next checkpoint write, so the in-memory state will be re-seeded
# from disk on the restart.
#
# Skips silently when:
#   - state file missing
#   - kill_switch key absent (old-style state files)
#   - already untripped
#   - already on today's day
#
# Exits 0 unconditionally — never block the timer chain on per-domain
# errors (one bad file shouldn't stop the others).

set +e

DATA_DIR="/home/sibyl/sibyl/data"
TODAY_UTC=$(date -u +%Y-%m-%d)

# Domains with a 1:1 mapping to sibyl-paper-{domain}.service. Other state
# files (paper_harvester, paper_mm_economics, paper_vrp, paper_weather_fx)
# don't have a matching unit — they run from different services or are
# unmapped; the script intentionally skips them.
DOMAINS=(crypto economics nhl mlb weather equities)

reset_one() {
    local domain="$1"
    local state_file="$DATA_DIR/paper_${domain}_state.json"
    local service="sibyl-paper-${domain}.service"

    [ -f "$state_file" ] || return 0

    # Probe state — fall back to "" / "false" on missing keys.
    local triggered ks_day
    triggered=$(jq -r '.kill_switch.triggered // false' "$state_file" 2>/dev/null)
    ks_day=$(jq -r '.kill_switch.current_day // ""' "$state_file" 2>/dev/null)

    [ "$triggered" = "true" ] || return 0
    [ -n "$ks_day" ] || return 0
    [ "$ks_day" \< "$TODAY_UTC" ] || return 0  # already today (lexical < works for ISO dates)

    # Stop the trader so its in-memory checkpoint can't race our edit.
    systemctl --user stop "$service" 2>/dev/null
    sleep 2

    local tmp="${state_file}.tmp"
    if jq --arg today "$TODAY_UTC" '
        .kill_switch.triggered            = false
        | .kill_switch.peak_equity_cents    = .kill_switch.current_equity_cents
        | .kill_switch.day_start_equity_cents = .kill_switch.current_equity_cents
        | .kill_switch.current_day          = $today
        | .kill_switch.consecutive_errors   = 0
        | (if .drawdown then
              .drawdown.peak_equity_cents = .drawdown.current_equity_cents
              | .drawdown.max_drawdown_pct = 0.0
              | .drawdown.last_day_equity = .drawdown.current_equity_cents
           else . end)
    ' "$state_file" > "$tmp" 2>/dev/null; then
        mv "$tmp" "$state_file"
        local equity
        equity=$(jq -r '.kill_switch.current_equity_cents' "$state_file")
        echo "paper_killswitch_reset: ${domain} reset (was tripped on ${ks_day}, equity=${equity}¢)" >&2
    else
        rm -f "$tmp"
        echo "paper_killswitch_reset: ${domain} jq edit failed, leaving state alone" >&2
    fi

    # Restart trader regardless — even if jq failed, the trader was stopped
    # and we want it back up.
    systemctl --user start "$service" 2>/dev/null
}

for d in "${DOMAINS[@]}"; do
    reset_one "$d"
done

exit 0
