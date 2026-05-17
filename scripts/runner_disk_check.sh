#!/usr/bin/env bash
# Runner disk/cache utilization probe.
#
# Background: the gmk 16-core box runs 8 self-hosted GH Actions runners
# in parallel; each has its own ~3GB .venv cache, opam switches can hit
# ~5GB each, and uv-${runner}/ tmp caches accumulate untrimmed. Without
# a probe we discover overload as red CI ("No space left on device")
# instead of as a webhook.
#
# Reports root + /tmp + /home + per-runner opam/uv sizes; webhooks
# Telegram when any monitored fs is >80% utilized. Exits 0 even on
# threshold-exceeded — the alert is the side effect, the cleanup is
# manual (and decided based on which cache is the offender).
set -uo pipefail

THRESHOLD_PCT="${THRESHOLD_PCT:-80}"
WEBHOOK_LIB="$(dirname "$0")/lib/telegram_notify.sh"

echo "═══ Runner disk check — $(date -u +%FT%T) UTC ═══"
echo

df -h / /tmp /home 2>/dev/null
echo

echo "--- per-runner opam switches ---"
du -sh /home/sibyl/.opam-*/ 2>/dev/null | sort -h | tail -10 || echo "  (none)"
echo

echo "--- per-runner uv caches ---"
du -sh /home/sibyl/.cache/uv-*/ 2>/dev/null | sort -h | tail -10 || echo "  (none)"
echo

# Alert on any monitored mount above threshold
alerted=0
while IFS= read -r line; do
    pct=$(echo "$line" | awk '{print $5}' | tr -d '%')
    mount=$(echo "$line" | awk '{print $6}')
    if [ -n "$pct" ] && [ "$pct" -ge "$THRESHOLD_PCT" ] 2>/dev/null; then
        subject="gmk runner disk ${mount} at ${pct}%"
        body="Mount ${mount} crossed ${THRESHOLD_PCT}% utilization. Run \`systemctl --user start runner-work-cleanup\` to reclaim _work/, or check opam/uv caches in /home/sibyl/.opam-* and /home/sibyl/.cache/uv-*."
        echo "ALERT: $subject"
        if [ -r "$WEBHOOK_LIB" ]; then
            # shellcheck disable=SC1090
            SIBYL_TELEGRAM_FAST=1 source "$WEBHOOK_LIB"
            telegram_notify "$subject" "$body" >/dev/null 2>&1 || true
        fi
        alerted=$((alerted + 1))
    fi
done < <(df / /tmp /home 2>/dev/null | tail -n +2)

if [ "$alerted" -gt 0 ]; then
    echo "RESULT: $alerted fs(s) over threshold (webhook fired)"
else
    echo "RESULT: all monitored filesystems healthy"
fi

exit 0
