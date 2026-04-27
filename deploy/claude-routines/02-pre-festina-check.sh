#!/usr/bin/env bash
# Pre-Festina readiness (Tue 08:30 ET, 30 min before festina-run) — shell-only.
#
# Gates the weekly cadence: if any precondition fails, Slack alerts
# the operator in time to intervene before 09:00.

set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"

ROUTINE=pre-festina
LOGDIR=/home/sibyl/claude-routines/logs
DATE=$(date -u +%F)
mkdir -p "$LOGDIR"
cd /home/sibyl/sibyl

# shellcheck disable=SC1091
source "$(dirname "$0")/_lib_lessons.sh"

fail=0
checks=()

check() { # name, cmd, pass_regex
    local name="$1"; local cmd="$2"; local rx="$3"
    local out
    out=$(eval "$cmd" 2>&1 | head -20)
    if echo "$out" | grep -qE "$rx"; then
        checks+=("✅ $name")
    else
        checks+=("❌ $name  —  $(echo "$out" | head -1)")
        fail=$((fail+1))
    fi
}

# 1. v7 artifact < 36h old.
V7_AGE_H=$(find data/festina/equities_v7.json -printf '%T@\n' 2>/dev/null | awk -v now=$(date +%s) 'NF {printf "%.1f", (now-$1)/3600}')
if [ -n "$V7_AGE_H" ] && awk "BEGIN {exit !($V7_AGE_H < 36)}"; then
    checks+=("✅ v7 artifact: ${V7_AGE_H}h old (<36h)")
else
    checks+=("❌ v7 artifact: ${V7_AGE_H}h old (stale or missing)"); fail=$((fail+1))
fi

# 2. UW artifacts present.
for f in insider dark_pool options_flow; do
    if [ -f "data/festina/$f.json" ]; then
        checks+=("✅ UW $f.json present")
    else
        checks+=("❌ UW $f.json MISSING"); fail=$((fail+1))
    fi
done

# 3. festina-run timer enabled.
check "festina-run timer" "systemctl --user is-enabled sibyl-festina-run.timer" "^enabled$"

# 4. DB at head.
check "DB at head (007)" "set -a; source /etc/sibyl/env; set +a; uv run sibyl db status 2>&1 | grep 'Current revision'" "007$"

# 5. Alpaca paper reachable.
ALPACA_OK=$( {
    set -a; source /etc/sibyl/env 2>/dev/null; set +a
    uv run python -c "
import asyncio, httpx, sys
sys.path.insert(0,'src')
from sibyl.exchanges.alpaca.auth import AlpacaAuth
a = AlpacaAuth.from_env()
async def g():
    async with httpx.AsyncClient(base_url=a.base_url, headers=a.headers()) as c:
        r = await c.get('/v2/account'); d = r.json()
        print(f'equity=\${float(d[\"equity\"]):,.0f} bp=\${float(d[\"buying_power\"]):,.0f}')
asyncio.run(g())
" 2>&1
} || echo "failed")
if echo "$ALPACA_OK" | grep -q "equity=\$"; then
    checks+=("✅ Alpaca paper reachable: $ALPACA_OK")
else
    checks+=("❌ Alpaca paper: $ALPACA_OK"); fail=$((fail+1))
fi

# Compose report.
REPORT=$(printf "Sibyl pre-Festina readiness — %s\n\n%s\n\nBlocking failures: %d\n" "$DATE" "$(printf '%s\n' "${checks[@]}")" "$fail")
echo "$REPORT" > "$LOGDIR/$ROUTINE-$DATE.log"

if [ -n "${SLACK_WEBHOOK_URL:-}" ]; then
    EMOJI=":white_check_mark:"; STATUS="PASS"
    [ "$fail" -gt 0 ] && EMOJI=":red_circle:" && STATUS="FAIL ($fail blocking)"
    PAYLOAD=$(python3 -c "import json,sys;print(json.dumps({'text':'$EMOJI pre-Festina $STATUS\n\`\`\`\n'+sys.stdin.read()+'\n\`\`\`'}))" <<< "$REPORT")
    curl -fsS -X POST -H 'Content-type: application/json' --data "$PAYLOAD" "$SLACK_WEBHOOK_URL" > /dev/null 2>&1 || true
fi

echo "[$ROUTINE] complete  fail=$fail"

ROUTINE_SUMMARY="02-pre-festina-check $DATE: fail=$fail"
ROUTINE_DETAIL_JSON=$(jq -nc --arg date "$DATE" --argjson fail "$fail" '{date: $date, fail_count: $fail}')
LESSON_DOMAIN="equities"
emit_lesson_routine_outcome

[ "$fail" -eq 0 ] || exit 1
