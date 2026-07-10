#!/usr/bin/env bash
# Dashboard visual-audit runner — fires hourly via sibyl-dashboard-audit-hourly.timer.
#
# Runs scripts/dashboard_visual_audit.py against the local dashboard
# (127.0.0.1:8271 on gmk; no SSH tunnel needed). Compares against the
# baseline at data/dashboard-audit/baseline/. On regression vs baseline,
# emits a Telegram alert via scripts/lib/telegram_notify.sh.
#
# First run: no baseline → write it + skip alert.
# Subsequent runs: diff. Alert ONLY when severity worsens or load-time
# outliers exceed thresholds, never on improvements / clean runs.
#
# Exit codes (the systemd unit cares about):
#   0  audit ran successfully (with or without regressions; alert sent if needed)
#   1  audit script crashed / dashboard unreachable / unexpected error
#
# State files (per-deploy /home, not /tmp — survives reboot):
#   data/dashboard-audit/<ts>/             current run artifacts
#   data/dashboard-audit/baseline           symlink to most recent baseline run
#   data/dashboard-audit/last_alert.state   epoch of last regression alert sent

set -euo pipefail
# systemd system-scope services run as root with no HOME set by default,
# which crashes the line below under `set -u`. Default to the deploy
# user's home so $HOME/.local/bin still resolves for the audit binary.
: "${HOME:=/home/sibyl}"
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:$PATH"

REPO=${SIBYL_REPO:-/home/sibyl/sibyl}
cd "$REPO"

AUDIT_ROOT="$REPO/data/dashboard-audit"
BASELINE_DIR="$AUDIT_ROOT/baseline"
LAST_ALERT_STATE="$AUDIT_ROOT/last_alert.state"
ALERT_COOLDOWN_S=${SIBYL_AUDIT_ALERT_COOLDOWN_S:-3600}  # 1h between identical alerts

# Pull the dashboard auth token + Telegram bot token from /etc/sibyl/env.
# (Same pattern as scripts/sibyl_alert_killswitch.sh.)
# shellcheck disable=SC1091
set -a
[ -r /etc/sibyl/env ] && source /etc/sibyl/env
set +a

# Skip if dashboard isn't running — this is operational hygiene, not a failure.
if ! curl -s --max-time 5 -o /dev/null http://127.0.0.1:8271/health; then
    echo "[$(date -u +%FT%TZ)] dashboard unreachable, skipping audit"
    exit 0
fi

# Suppress audit during dashboard warmup window (matches the killswitch
# script's pattern). Dashboard restart (deploy-local.sh, daemon-reload,
# OOM, etc.) takes up to 30s stop + 15s start = ~45s; widen to 60s.
RESTART_WARMUP_S=60
NOW=$(date +%s)
if SINCE=$(systemctl --user show sibyl-dashboard.service -p ActiveEnterTimestamp --value 2>/dev/null); then
    if [ -n "${SINCE:-}" ]; then
        ENTER_TS=$(date -d "$SINCE" +%s 2>/dev/null || echo 0)
        AGE=$((NOW - ENTER_TS))
        if [ "$AGE" -ge 0 ] && [ "$AGE" -lt "$RESTART_WARMUP_S" ]; then
            echo "[$(date -u +%FT%TZ)] dashboard within ${RESTART_WARMUP_S}s warmup, skipping"
            exit 0
        fi
    fi
fi

# Ensure the Playwright browser matches the uv-resolved playwright version. A
# playwright bump leaves the OLD browser build on disk, so launch fails with
# "Executable doesn't exist at .../chrome-headless-shell-<newbuild>" and the
# unit red-bars hourly until someone runs `playwright install` by hand (happened
# 2026-06-02: build 1217 on disk, playwright wanted 1223). This is a fast no-op
# when the build is already present, and downloads the new one after a bump.
# Fail-soft (|| true): if the install itself fails, the audit below surfaces the
# real launch error rather than masking it here.
uv run --extra visual-audit playwright install chromium >/dev/null 2>&1 || true

# First run? No baseline → write one and skip alerting.
if [ ! -d "$BASELINE_DIR" ] && [ ! -L "$BASELINE_DIR" ]; then
    echo "[$(date -u +%FT%TZ)] first run, writing baseline"
    SIBYL_DASHBOARD_KEY="${SIBYL_DASHBOARD_TOKEN:-${SIBYL_DASHBOARD_ADMIN_KEY:-}}" \
        uv run --extra visual-audit python scripts/dashboard_visual_audit.py \
        --base-url http://127.0.0.1:8271 \
        --settle-ms 6000 \
        --write-baseline 2>&1
    exit 0
fi

# Auto-refresh a stale baseline. The baseline is written only on first-run and
# never otherwise, so normal dashboard evolution (new pages, moved panels, a new
# shared script) piles up as "regressions" against a frozen reference — a 23-day
# baseline once produced a 19-line phantom-regression Telegram storm (2026-07-09).
# Rewrite it once it ages past SIBYL_AUDIT_BASELINE_MAX_AGE_DAYS (default 14) so a
# real regression still has a two-week window to alert before it becomes the new
# normal. Set the var to 0 to disable.
BASELINE_MAX_AGE_DAYS=${SIBYL_AUDIT_BASELINE_MAX_AGE_DAYS:-14}
if [ "$BASELINE_MAX_AGE_DAYS" -gt 0 ]; then
    # stat follows the symlink → the target run dir's mtime = when it was captured.
    BASELINE_MTIME=$(stat -c %Y "$BASELINE_DIR" 2>/dev/null || echo "$NOW")
    BASELINE_AGE_DAYS=$(( (NOW - BASELINE_MTIME) / 86400 ))
    if [ "$BASELINE_AGE_DAYS" -ge "$BASELINE_MAX_AGE_DAYS" ]; then
        echo "[$(date -u +%FT%TZ)] baseline ${BASELINE_AGE_DAYS}d old (>= ${BASELINE_MAX_AGE_DAYS}d), refreshing"
        # Guard the write in the `if` condition (set -e-safe) and propagate a
        # failure rather than masking it with exit 0: a silent failure would keep
        # the stale baseline AND emit no signal, so every hour would re-attempt
        # forever with no audit. exit 1 → the unit red-bars and is visible.
        if SIBYL_DASHBOARD_KEY="${SIBYL_DASHBOARD_TOKEN:-${SIBYL_DASHBOARD_ADMIN_KEY:-}}" \
            uv run --extra visual-audit python scripts/dashboard_visual_audit.py \
            --base-url http://127.0.0.1:8271 \
            --settle-ms 6000 \
            --write-baseline 2>&1; then
            exit 0
        fi
        echo "[$(date -u +%FT%TZ)] baseline refresh FAILED — stale baseline kept" >&2
        exit 1
    fi
fi

# Normal run: audit + auto-diff against baseline. Capture stderr so we
# can extract the regression count.
TMP_OUT=$(mktemp)
trap 'rm -f "$TMP_OUT"' EXIT

set +e
SIBYL_DASHBOARD_KEY="${SIBYL_DASHBOARD_TOKEN:-${SIBYL_DASHBOARD_ADMIN_KEY:-}}" \
    uv run --extra visual-audit python scripts/dashboard_visual_audit.py \
    --base-url http://127.0.0.1:8271 \
    --settle-ms 6000 2>&1 | tee "$TMP_OUT"
AUDIT_RC=${PIPESTATUS[0]}
set -e

if [ "$AUDIT_RC" -ne 0 ]; then
    echo "[$(date -u +%FT%TZ)] audit script failed with rc=$AUDIT_RC"
    # Audit script crashed — alert separately so we don't go silent.
    if command -v telegram_notify >/dev/null 2>&1 \
        || source "$REPO/scripts/lib/telegram_notify.sh" 2>/dev/null; then
        SIBYL_TELEGRAM_FAST=1 telegram_notify "sibyl-dashboard-audit-hourly" \
            "🚨 audit script crashed (rc=$AUDIT_RC). Check journalctl --user -u sibyl-dashboard-audit-hourly.service" \
            || true
    fi
    exit 1
fi

# Dashboard went unreachable mid-sweep and didn't recover within the restart
# window — the audit aborted on purpose (a deploy / daemon-reload likely landed
# during the hourly run). The audit script emits a single distinct marker for
# this; send ONE honest "unreachable" alert and do NOT parse per-page
# regressions, which would be bogus connection-refused rows. (2026-06-09 20:02
# EDT incident: a post-merge dashboard restart mid-sweep produced a 15-phantom-
# regression Telegram alert with zero real findings.) Marker string is kept in
# sync with UNREACHABLE_MARKER in scripts/dashboard_visual_audit.py.
if grep -qF "DASHBOARD UNREACHABLE MID-AUDIT" "$TMP_OUT"; then
    echo "[$(date -u +%FT%TZ)] dashboard unreachable mid-audit — sending distinct alert"
    LAST_ALERT_TS=0
    [ -r "$LAST_ALERT_STATE" ] && LAST_ALERT_TS=$(cat "$LAST_ALERT_STATE" 2>/dev/null || echo 0)
    if [ $((NOW - LAST_ALERT_TS)) -lt "$ALERT_COOLDOWN_S" ]; then
        echo "[$(date -u +%FT%TZ)] unreachable alert suppressed (cooldown)"
        exit 0
    fi
    if ! command -v telegram_notify >/dev/null 2>&1; then
        # shellcheck disable=SC1091
        source "$REPO/scripts/lib/telegram_notify.sh"
    fi
    SIBYL_TELEGRAM_FAST=1 telegram_notify "sibyl-dashboard-audit-hourly" \
        "⚠️ dashboard unreachable mid-audit — sweep aborted, no per-page regressions (a deploy/restart likely landed during the hourly audit)." || {
        echo "[$(date -u +%FT%TZ)] telegram_notify failed"
        exit 1
    }
    mkdir -p "$AUDIT_ROOT"
    echo "$NOW" > "$LAST_ALERT_STATE"
    echo "[$(date -u +%FT%TZ)] unreachable alert sent"
    exit 0
fi

# Extract regressions from script output. The line format is
# "[audit] REGRESSIONS vs baseline (<ts>): <N>"
REG_COUNT=$(grep -E "^\[audit\] REGRESSIONS vs baseline" "$TMP_OUT" \
    | sed -E 's/.*: ([0-9]+)$/\1/' | head -1 || echo 0)
REG_COUNT=${REG_COUNT:-0}
OUTLIER_LINE=$(grep -E "^\[audit\] LOAD-TIME OUTLIERS:" "$TMP_OUT" || true)
OUTLIER_COUNT=$(echo "$OUTLIER_LINE" | sed -E 's/.*: ([0-9]+)$/\1/' | head -1 || echo 0)
OUTLIER_COUNT=${OUTLIER_COUNT:-0}

# No findings → done.
if [ "$REG_COUNT" -eq 0 ] && [ "$OUTLIER_COUNT" -eq 0 ]; then
    echo "[$(date -u +%FT%TZ)] clean: 0 regressions, 0 outliers"
    exit 0
fi

# Cooldown check: don't spam if the same regression set has already fired
# in the last ALERT_COOLDOWN_S seconds.
LAST_ALERT_TS=0
[ -r "$LAST_ALERT_STATE" ] && LAST_ALERT_TS=$(cat "$LAST_ALERT_STATE" 2>/dev/null || echo 0)
if [ $((NOW - LAST_ALERT_TS)) -lt "$ALERT_COOLDOWN_S" ]; then
    echo "[$(date -u +%FT%TZ)] regression alert suppressed (cooldown)"
    exit 0
fi

# Build alert body — include regression list + outlier list (capped).
BODY=$({
    echo "Detected $REG_COUNT regressions, $OUTLIER_COUNT load-time outliers."
    echo ""
    grep -A "$REG_COUNT" "REGRESSIONS vs baseline" "$TMP_OUT" \
        | head -$((REG_COUNT + 1)) || true
    if [ "$OUTLIER_COUNT" -gt 0 ]; then
        echo ""
        grep -A "$OUTLIER_COUNT" "LOAD-TIME OUTLIERS" "$TMP_OUT" \
            | head -$((OUTLIER_COUNT + 1)) || true
    fi
})

# Source telegram_notify if not already in scope.
if ! command -v telegram_notify >/dev/null 2>&1; then
    # shellcheck disable=SC1091
    source "$REPO/scripts/lib/telegram_notify.sh"
fi

SIBYL_TELEGRAM_FAST=1 telegram_notify "sibyl-dashboard-audit-hourly" "$BODY" || {
    echo "[$(date -u +%FT%TZ)] telegram_notify failed"
    exit 1
}

mkdir -p "$AUDIT_ROOT"
echo "$NOW" > "$LAST_ALERT_STATE"
echo "[$(date -u +%FT%TZ)] alert sent: $REG_COUNT regressions / $OUTLIER_COUNT outliers"
exit 0
