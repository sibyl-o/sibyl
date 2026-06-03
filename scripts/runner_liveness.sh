#!/usr/bin/env bash
# Per-runner liveness probe (A7, v1.0 GA).
#
# Background: 8 gh-runner*.service units on gmk handle CI (the primary
# gh-runner.service + the gh-runner-{2..8}.service pool). The existing
# runner-health.timer is a *disk* probe; nothing observes whether each
# runner process is alive. If 5/8 die silently, CI continues on the
# survivors and we only notice via slow queue times.
#
# Writes data/runner_health.json with per-runner active/failed state +
# ActiveEnterTimestamp, plus a computed active_count / total. Consumed
# by /api/portal/runners (portal_routes.py).
#
# Alerts when active_count < 6 for >15 minutes — via the existing
# Telegram webhook lib. Cooldown via a touchfile so we don't page once
# per probe interval.
set -uo pipefail

REPO=/home/sibyl/sibyl
OUTPUT=$REPO/data/runner_health.json
COOLDOWN_FILE=/tmp/sibyl-runner-liveness-cooldown
COOLDOWN_S=900   # 15 minutes
WEBHOOK_LIB=$REPO/scripts/lib/telegram_notify.sh

mkdir -p "$(dirname "$OUTPUT")"

NOW=$(date -u +%FT%TZ)
NOW_EPOCH=$(date +%s)

# Find every gh-runner*.service unit registered for the sibyl user.
#
# The single asterisk (no hyphen) matches BOTH:
#   - gh-runner.service       (the bare/primary runner — no numeric suffix)
#   - gh-runner-{2..8}.service (the numbered pool)
# Prior glob 'gh-runner-*.service' silently excluded the bare unit so the
# dashboard reported 7/7 active when actually 8 runners were running
# (probe found 2026-05-20 during CI-saturation investigation; primary
# unit was installed manually before the pool-bootstrap script wired the
# rest, and never got renamed to fit the -N convention).
mapfile -t UNITS < <(
    find /home/sibyl/.config/systemd/user -maxdepth 1 \
        -name 'gh-runner*.service' 2>/dev/null \
        | xargs -n1 basename \
        | sort -V
)

if [ "${#UNITS[@]}" -eq 0 ]; then
    # No gh-runner units found — write an empty payload + bail.
    cat > "$OUTPUT" <<EOF
{"ts": "$NOW", "runners": [], "active_count": 0, "total": 0, "note": "no gh-runner*.service units found"}
EOF
    exit 0
fi

active_count=0
runners_json="[]"

for unit in "${UNITS[@]}"; do
    name="${unit%.service}"
    active=$(systemctl --user is-active "$unit" 2>/dev/null) || true
    [ -n "$active" ] || active="unknown"
    # is-failed prints a state word (active/inactive/failed) to stdout AND exits
    # non-zero for a healthy unit; the old `|| echo unknown` appended a second
    # line, so `failed` was the literal "active\nunknown". Capture the clean
    # token instead (a real failure prints "failed"). 2026-06-03 fix.
    failed=$(systemctl --user is-failed "$unit" 2>/dev/null) || true
    [ -n "$failed" ] || failed="unknown"
    since=$(systemctl --user show "$unit" \
        --property=ActiveEnterTimestamp \
        --value 2>/dev/null || echo "")
    if [ "$active" = "active" ]; then
        active_count=$((active_count + 1))
    fi
    runners_json=$(jq -nc \
        --argjson existing "$runners_json" \
        --arg name "$name" \
        --arg active "$active" \
        --arg failed "$failed" \
        --arg since "$since" \
        '$existing + [{name: $name, active: $active, failed: $failed, since: $since}]')
done

total=${#UNITS[@]}

jq -nc \
    --arg ts "$NOW" \
    --argjson runners "$runners_json" \
    --argjson active_count "$active_count" \
    --argjson total "$total" \
    '{ts: $ts, runners: $runners, active_count: $active_count, total: $total}' \
    > "$OUTPUT"

echo "runner_liveness: ${active_count}/${total} active"

# ─── Alert if degraded (active_count < 6) and cooldown elapsed ─────────────
# Threshold 6 of 8 — degraded but not down. CI failure under <6 runners
# is uncomfortable but tolerable, so we webhook (not page).
THRESHOLD=6
if [ "$active_count" -lt "$THRESHOLD" ]; then
    if [ ! -f "$COOLDOWN_FILE" ] || \
       [ $((NOW_EPOCH - $(stat -c %Y "$COOLDOWN_FILE" 2>/dev/null || echo 0))) -gt "$COOLDOWN_S" ]; then
        subject="gmk runner pool degraded: ${active_count}/${total} active"
        body="Below threshold (${THRESHOLD}). Failed units: $(systemctl --user --failed --no-legend --plain | awk '{print $1}' | grep '^gh-runner-' | paste -sd, -). Restart via systemctl --user restart gh-runner-N.service after investigation."
        echo "ALERT: $subject"
        if [ -r "$WEBHOOK_LIB" ]; then
            # shellcheck disable=SC1090
            SIBYL_TELEGRAM_FAST=1 source "$WEBHOOK_LIB"
            telegram_notify "$subject" "$body" >/dev/null 2>&1 || true
        fi
        touch "$COOLDOWN_FILE"
    fi
else
    # Recovered — drop the cooldown so the next degradation pages.
    rm -f "$COOLDOWN_FILE"
fi

exit 0
