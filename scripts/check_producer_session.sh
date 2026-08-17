#!/usr/bin/env bash
# What did the producer actually record for a session? Read-only.
#
# Written 2026-08-17, the evening before the first counted session. The failure
# mode to catch is NOT "the unit is inactive" — that is what 40 days of phantom
# evidence looked like. It is a session row that says `failed`, or a row that is
# absent entirely, or a streak that is quietly not advancing.
#
# Usage: check_producer_session.sh [arm] [YYYY-MM-DD]
set -uo pipefail

ARM="${1:-spy_put_credit_spread}"
DAY="${2:-$(TZ=America/New_York date +%F)}"
ROOT="${SIBYL_ROOT:-/home/sibyl/sibyl}"
SESSIONS="$ROOT/data/sleeves/sessions_${ARM}.jsonl"

echo "== ${ARM} @ ${DAY} =="
echo

echo "-- unit --"
systemctl --user status sibyl-sleeve-producer.service --no-pager 2>/dev/null \
  | sed -n '1,4p' | sed 's/^/   /'
systemctl --user list-timers sibyl-sleeve-producer.timer --no-pager 2>/dev/null \
  | sed -n '2p' | sed 's/^/   /'
echo

echo "-- the session row (the thing that actually matters) --"
if [ ! -f "$SESSIONS" ]; then
  echo "   NO SESSION LOG AT $SESSIONS"
  echo "   => the producer has never recorded a session. That is the phantom state."
  exit 2
fi

row=$(grep -F "\"session_date\": \"${DAY}\"" "$SESSIONS" | tail -1)
if [ -z "$row" ]; then
  echo "   NO ROW FOR ${DAY}"
  echo "   => the producer did not run, or died before recording. A missing row is"
  echo "      indistinguishable from a producer that never ran — investigate."
  echo
  echo "   last row on file:"
  tail -1 "$SESSIONS" | sed 's/^/     /'
  exit 2
fi

echo "$row" | python3 -c "
import json, sys
r = json.loads(sys.stdin.read())
for k in ('status','reason','green','filled_qty','max_loss_cents','exchange_order_id'):
    print(f'   {k:18} {r.get(k)}')
print()
if r.get('green'):
    print('   VERDICT: GREEN — the producer produced.')
    if r.get('status') == 'no_trade':
        print('            (a coded decline; the rule evaluated and refused)')
else:
    print('   VERDICT: NOT GREEN — this breaks the streak. Read the reason above.')
    print('            \"refused before submit\" = a producer/rule bug, NOT the broker.')
"
echo

echo "-- streak --"
python3 - "$SESSIONS" "$ARM" "$DAY" <<'PY'
import sys
sys.path.insert(0, "/home/sibyl/sibyl/src")
from pathlib import Path
from sibyl.trading.sleeves.producer import (
    REQUIRED_GREEN_SESSIONS, evaluate_registration, load_sessions,
)
path, arm, day = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
v = evaluate_registration(load_sessions(path), arm=arm, as_of=day)
print(f"   green streak    {v.green_streak} / {REQUIRED_GREEN_SESSIONS}")
print(f"   verified fills  {v.verified_fills}")
print(f"   may register    {v.may_register}")
print(f"   {v.reason}")
PY

echo
echo "-- did anything reach the trade log today? --"
tl="$ROOT/data/options_trades.jsonl"
if [ -f "$tl" ]; then
  n=$(grep -c "\"strategy\": \"${ARM}\"" "$tl" 2>/dev/null || echo 0)
  echo "   ${n} lifetime entries for ${ARM}"
else
  echo "   no trade log at $tl"
fi
