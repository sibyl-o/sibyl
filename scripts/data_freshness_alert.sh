#!/usr/bin/env bash
# Data-freshness alert (Phase 5 hardening).
#
# Polls /api/data-freshness every 30min via sibyl-data-freshness-alert.timer.
# Sends a Telegram alert when stale_count > 0 for the SECOND consecutive
# poll. The 2-cycle gate keeps a single transient stale event from
# spamming — only a sustained gap fires.
#
# Built to prevent the Apr 2026 incident where Fear&Greed/VIX/On-chain/
# Allocation went stale for 15-21 days unnoticed.

set -euo pipefail

REPO=${SIBYL_REPO:-/home/sibyl/sibyl}
cd "$REPO"

STATE_DIR="${STATE_DIR:-/home/sibyl/sibyl/data/freshness_alert}"
mkdir -p "$STATE_DIR"
STATE_FILE="$STATE_DIR/last_check.json"
LAST_ALERT_FILE="$STATE_DIR/last_alert.epoch"
ALERT_COOLDOWN_S=${ALERT_COOLDOWN_S:-21600}  # 6h between identical alerts

# Load env (DASHBOARD_TOKEN, TELEGRAM_BOT_TOKEN if set).
set -a
[ -r /etc/sibyl/env ] && source /etc/sibyl/env
set +a

DASHBOARD_TOKEN=${SIBYL_DASHBOARD_TOKEN:-}
if [ -z "$DASHBOARD_TOKEN" ]; then
  echo "[freshness_alert] no SIBYL_DASHBOARD_TOKEN — cannot probe /api/data-freshness"
  exit 0
fi

# Probe the live freshness endpoint.
PAYLOAD=$(curl -s -m 10 \
  -H "X-API-Key: $DASHBOARD_TOKEN" \
  -H "Authorization: Bearer $DASHBOARD_TOKEN" \
  http://localhost:8271/api/data-freshness 2>/dev/null || echo "")

if [ -z "$PAYLOAD" ]; then
  echo "[freshness_alert] dashboard unreachable; skipping"
  exit 0
fi

# Parse stale_count via python — jq isn't on every gmk install.
STALE_COUNT=$(printf '%s' "$PAYLOAD" | python3 -c '
import sys, json
try:
    d = json.loads(sys.stdin.read())
    print(d.get("stale_count", 0))
except Exception:
    print(0)
')
TOTAL=$(printf '%s' "$PAYLOAD" | python3 -c '
import sys, json
try:
    d = json.loads(sys.stdin.read())
    print(d.get("total", 0))
except Exception:
    print(0)
')

# Pull names of stale sources for the alert body. Feed the payload on
# stdin to `python3 -c` (same idiom as STALE_COUNT/TOTAL above) — NOT a
# heredoc. `printf … | python3 <<'EOF'` is broken: python can't take a
# program (heredoc) AND data (pipe) on the same stdin, so it parses the
# JSON payload as its program (SyntaxError) and/or printf hits EPIPE
# ("write error: Broken pipe") once the payload outgrows the 64 KB pipe
# buffer. Under `set -o pipefail` that intermittently fails the whole
# unit on otherwise-healthy polls — and left STALE_SOURCES always empty,
# so alerts never listed the stale source names (OPS #1519). `-c` keeps
# stdin = the pipe; the single-quoted program still stops bash from
# interpreting the embedded source.
STALE_SOURCES=$(printf '%s' "$PAYLOAD" | python3 -c '
import sys, json
try:
    d = json.loads(sys.stdin.read())
    bad = [s for s in d.get("sources", []) if s.get("stale")]
    for s in bad[:10]:
        age_h = (s.get("age_s") or 0) / 3600
        thresh_d = (s.get("threshold_s") or 0) / 86400
        name = s.get("name", "?")
        cadence = s.get("cadence_label", "?")
        print(f"  - {name}: {age_h:.1f}h stale (threshold {thresh_d:.1f}d, cadence {cadence})")
except Exception:
    pass
')

# Two-cycle gate: only alert if previous poll ALSO had stale_count > 0.
PREV_STALE=0
if [ -f "$STATE_FILE" ]; then
  PREV_STALE=$(python3 -c "
import json, sys
try:
    with open('$STATE_FILE') as f:
        d = json.load(f)
    print(d.get('stale_count', 0))
except Exception:
    print(0)
")
fi

# Persist current poll for next run's comparison.
python3 -c "
import json, time
with open('$STATE_FILE', 'w') as f:
    json.dump({'stale_count': $STALE_COUNT, 'total': $TOTAL, 'ts': time.time()}, f)
"

if [ "$STALE_COUNT" -eq 0 ]; then
  echo "[freshness_alert] all $TOTAL sources fresh"
  exit 0
fi

if [ "$PREV_STALE" -eq 0 ]; then
  echo "[freshness_alert] $STALE_COUNT stale (transient, gating until next cycle confirms)"
  exit 0
fi

# Cooldown check.
NOW=$(date +%s)
if [ -f "$LAST_ALERT_FILE" ]; then
  LAST_ALERT=$(cat "$LAST_ALERT_FILE" 2>/dev/null || echo 0)
  ELAPSED=$((NOW - LAST_ALERT))
  if [ "$ELAPSED" -lt "$ALERT_COOLDOWN_S" ]; then
    echo "[freshness_alert] in cooldown ($ELAPSED s < $ALERT_COOLDOWN_S s); skipping"
    exit 0
  fi
fi

# Send the alert.
SUBJECT="🟡 Sibyl: $STALE_COUNT/$TOTAL data sources stale (≥2 cycles)"
BODY="Stale sources:\n$STALE_SOURCES\n\nDashboard: https://sibyl.oldham.io/markets"

if [ -n "${TELEGRAM_BOT_TOKEN:-}" ]; then
  source "$REPO/scripts/lib/telegram_notify.sh"
  telegram_notify "$SUBJECT" "$BODY" || echo "[freshness_alert] telegram delivery failed"
else
  echo "[freshness_alert] TELEGRAM_BOT_TOKEN not set — would have alerted: $SUBJECT"
fi

echo "$NOW" > "$LAST_ALERT_FILE"
echo "[freshness_alert] alert sent ($STALE_COUNT stale)"
