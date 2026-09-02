#!/usr/bin/env bash
# Festina live-IC alert — runs the composite-IC backtest on runs that
# have fully elapsed their 90-day forward-return horizon, then alerts
# Slack if mean IC falls below the threshold.
#
# THRESHOLD recalibrated 2026-09-02 (panel F20, with the revalidate gate's
# halt-authority suspension — same change, deliberately): the old 0.08 was
# "2σ below v7's 0.139 training benchmark", a RETIRED-basis construction
# (ADR-028). The live composite mean actually runs at ≈ −0.003…+0.017
# (2026-08 logs), so 0.08 paged EVERY week — training exactly the
# ignore-the-page reflex. Interim = COLLAPSE-ONLY: page when the mean goes
# clearly negative (< −0.02). Basis: n=3 weekly readings (−0.0029/+0.0077/
# +0.0165), sample sd ≈ 0.010 → −0.02 sits ≈ 2.8 sample-sd below the mean.
# This is NOT a statistical floor — it is "worse than everything observed";
# a slow bleed inside (−0.02, +0.01) will NOT page until VS-20's floor lands. The calibrated replacement (TODOS VS-20)
# re-derives both this and the revalidate floor from measured dispersion.
#
# Invoked by sibyl-festina-ic-alert.timer (weekly, Fri 18:00 ET — after
# market close, evidence settled for the week).
#
# Exit 0 regardless of IC value — we WANT to surface the number, not
# fail the service when performance is weak.

set -euo pipefail

THRESHOLD="${FESTINA_IC_ALERT_THRESHOLD:--0.02}"
HORIZON_DAYS="${FESTINA_IC_HORIZON_DAYS:-90}"
LOGDIR="${FESTINA_IC_LOG_DIR:-/home/sibyl/claude-routines/logs}"
mkdir -p "$LOGDIR"

# Window: [today - 180d, today - horizon_days]. Runs before today-90d
# have fully elapsed their horizon; runs older than 180d are too stale
# to represent current alpha quality.
END=$(date -u -d "${HORIZON_DAYS} days ago" +%F)
START=$(date -u -d "180 days ago" +%F)

LOG="$LOGDIR/festina-ic-alert-$(date -u +%F).log"
SIBYL=/home/sibyl/sibyl/.venv/bin/sibyl

cd /home/sibyl/sibyl
set -a; source /etc/sibyl/env 2>/dev/null || true; set +a

"$SIBYL" festina backtest-composite \
    --start "$START" \
    --end "$END" \
    --horizon-days "$HORIZON_DAYS" \
    --benchmark SPY \
    --persist \
    > "$LOG" 2>&1 || {
    echo "[festina-ic-alert] backtest-composite failed — see $LOG" >&2
    exit 0  # still fail-open so the timer stays healthy
}

# Parse "mean_ic=+0.1234" from the Summary line.
MEAN_IC=$(grep -oE "mean_ic=[+-]?[0-9]+\.[0-9]+" "$LOG" | head -1 | cut -d= -f2)
N_RUNS=$(grep -oE "n_runs=[0-9]+" "$LOG" | head -1 | cut -d= -f2)

if [[ -z "$MEAN_IC" || -z "$N_RUNS" ]]; then
    echo "[festina-ic-alert] could not parse summary from $LOG" >&2
    exit 0
fi

echo "[festina-ic-alert] mean_ic=$MEAN_IC n_runs=$N_RUNS threshold=$THRESHOLD"

# Compare as floats via python (bash can't do FP).
BELOW=$(python3 -c "print(1 if float('$MEAN_IC') < float('$THRESHOLD') else 0)")

if [[ "$BELOW" = "1" && -n "${SLACK_WEBHOOK_URL:-}" ]]; then
    MSG=":chart_with_downwards_trend: Festina composite IC alert — mean_ic=$MEAN_IC over $N_RUNS runs ($START → $END, ${HORIZON_DAYS}d horizon). Below the collapse-only interim threshold $THRESHOLD (F20 2026-09-02; the retired-basis 0.08 paged weekly on normal performance). Check dashboard + consider pausing Festina execute."
    PAYLOAD=$(python3 -c "import json,sys;print(json.dumps({'text':sys.stdin.read()}))" <<< "$MSG")
    # Suppress curl stderr (TLS-failure URLs leak); log only HTTP status.
    HTTP=$(curl -sS -o /dev/null -w '%{http_code}' \
        -X POST -H 'Content-type: application/json' \
        --data "$PAYLOAD" "$SLACK_WEBHOOK_URL" 2>/dev/null || echo "000")
    if [[ "$HTTP" != "200" ]]; then
        echo "[festina-ic-alert] slack post failed http=$HTTP" >&2
        echo "$(date -u +%FT%TZ) festina-ic-alert http=$HTTP" >> "$LOGDIR/slack_failures.log"
    fi
fi

exit 0
