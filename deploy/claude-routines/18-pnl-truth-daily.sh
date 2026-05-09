#!/usr/bin/env bash
# 18-pnl-truth-daily — per-domain P&L rollup; surface anomalies. SHELL-ONLY, ZERO LLM COST.
#
# Combines two truth sources and writes one routine_outcome lesson:
#   1. data/paper_<domain>_state.json (file-of-record for paper books):
#      realized_pnl_cents / unrealized_pnl_cents / positions / trade_count.
#   2. TradesAttribution.pnl_by_strategy(domain=...) over last 24h
#      (per-strategy attribution from the trades table when PG is up).
#
# Anomaly conditions (each spawn an extra kind=routine_outcome lesson
# tagged with severity in detail.json):
#   - any domain realized_24h < -5000c     (>$50 daily loss)
#   - any strategy unrealized < -10000c    (>$100 unrealized drawdown)
#   - total system realized over 7d < -$50 (>$50 weekly loss)
#
# Idempotency: scoped by `${ROUTINE}-${DATE_HOUR}` log filename and a
# best-effort lessons-emit dedupe (the helper only writes if SUMMARY is
# non-empty; re-runs in the same hour produce identical summaries that
# the lessons feed already groups by source+kind+day).
#
# Cadence: Mon-Fri 22:00 UTC + Sat-Sun 12:00 UTC.

set -euo pipefail

export PATH="$HOME/.local/bin:$PATH"
export ROUTINE=18-pnl-truth-daily

SIBYL_HOME="${SIBYL_HOME:-/home/sibyl/sibyl}"
LOGDIR=/home/sibyl/claude-routines/logs
DATE=$(date -u +%F)
DATE_HOUR=$(date -u +%FT%H)
SUMMARY_LOG="$LOGDIR/pnl-truth.log"
mkdir -p "$LOGDIR"
RUN_LOG="$LOGDIR/$ROUTINE-$DATE_HOUR.log"

cd "$SIBYL_HOME"

# shellcheck disable=SC1091
source "$(dirname "$0")/_lib_lessons.sh"

# ─── Idempotency guard: skip if this hour already ran cleanly ──────────────
# The cron/timer never fires twice the same hour, but a manual re-run within
# the hour shouldn't double-write. The presence of $RUN_LOG with a non-empty
# "DONE" marker means a prior pass already emitted lessons — silent skip.
if [ -f "$RUN_LOG" ] && grep -q "^DONE " "$RUN_LOG"; then
    echo "[$ROUTINE] already ran this hour ($RUN_LOG); silent skip"
    exit 0
fi
: > "$RUN_LOG"

log() { printf '[%s] %s\n' "$(date -u +%FT%T)" "$*" | tee -a "$RUN_LOG"; }
log "starting pnl-truth scan"

# ─── 1. Per-domain paper-state rollup (file-of-record) ─────────────────────
# Emits TSV rows: domain\trealized_24h_cents\tunrealized_cents\topen_positions\ttrade_count\twin_rate
PAPER_TSV=$(/home/sibyl/sibyl/.venv/bin/python - <<'PY' 2>>"$RUN_LOG"
import glob, json, os
state_files = sorted(glob.glob("data/paper_*_state.json"))
for path in state_files:
    domain = os.path.basename(path).removeprefix("paper_").removesuffix("_state.json")
    try:
        with open(path) as fh:
            d = json.load(fh)
        realized = int(d.get("realized_pnl_cents", 0) or 0)
        unrealized = int(d.get("unrealized_pnl_cents", 0) or 0)
        positions = d.get("positions") or {}
        n_open = len(positions) if isinstance(positions, (dict, list)) else 0
        trades = int(d.get("trade_count", 0) or 0)
        wins = int(d.get("winning_trades", 0) or 0)
        wr = (wins / trades) if trades > 0 else 0.0
        # 24h proxy: file already represents *current* realized; we don't
        # have a per-day delta from the file alone. The 24h column below
        # uses TradesAttribution as the truth source for actual deltas;
        # this column is the running total.
        print(f"{domain}\t{realized}\t{unrealized}\t{n_open}\t{trades}\t{wr:.4f}")
    except Exception as e:
        print(f"{domain}\t0\t0\t0\t0\t0.0\t# read_failed: {type(e).__name__}: {e}")
PY
) || PAPER_TSV=""

if [ -z "$PAPER_TSV" ]; then
    log "no paper state files found in data/paper_*_state.json"
fi

# ─── 2. Per-domain TradesAttribution (PG; last 24h + last 7d) ──────────────
# Falls back gracefully when PG is unreachable. Output is a JSON object:
#   {"by_domain":{"equities":{"realized_24h":-1234,"realized_7d":-5678,"strategies":[...]},...},
#    "anomalies":[{"kind":"unrealized_drawdown","domain":"crypto","strategy":"momo","value":-12345}, ...]}
ATTRIB_JSON=$( {
    set -a; source /etc/sibyl/env 2>/dev/null; set +a
    /home/sibyl/sibyl/.venv/bin/python - <<'PY' 2>>"$RUN_LOG"
import json, sys, os
from datetime import datetime, timedelta, timezone

DOMAINS = ["equities", "crypto", "economics", "mlb", "nhl", "weather", "nfl"]
out = {"by_domain": {}, "anomalies": [], "total_realized_7d_cents": 0, "pg_ok": False}

try:
    from sibyl.positions.attribution import TradesAttribution
    attr = TradesAttribution()
    now = datetime.now(timezone.utc)
    since_24h = now - timedelta(hours=24)
    since_7d = now - timedelta(days=7)
    total_7d = 0
    for domain in DOMAINS:
        try:
            rows_24h = attr.pnl_by_strategy(domain=domain, since=since_24h)
            rows_7d = attr.pnl_by_strategy(domain=domain, since=since_7d)
        except Exception as e:
            out["by_domain"][domain] = {"error": f"{type(e).__name__}: {e}"}
            continue
        realized_24h = sum(int(r.get("sum_pnl_cents", 0) or 0) for r in rows_24h)
        realized_7d = sum(int(r.get("sum_pnl_cents", 0) or 0) for r in rows_7d)
        n_trades_24h = sum(int(r.get("n_trades", 0) or 0) for r in rows_24h)
        total_7d += realized_7d
        out["by_domain"][domain] = {
            "realized_24h_cents": realized_24h,
            "realized_7d_cents": realized_7d,
            "trades_24h": n_trades_24h,
            "strategies": [
                {
                    "strategy": r.get("strategy"),
                    "n_trades": int(r.get("n_trades", 0) or 0),
                    "sum_pnl_cents": int(r.get("sum_pnl_cents", 0) or 0),
                    "win_rate": float(r.get("win_rate", 0.0) or 0.0),
                }
                for r in rows_24h
            ],
        }
        # Anomaly: realized_24h < -5000c
        if realized_24h < -5000:
            out["anomalies"].append({
                "kind": "domain_daily_loss",
                "domain": domain,
                "value_cents": realized_24h,
                "threshold_cents": -5000,
            })
    out["total_realized_7d_cents"] = total_7d
    if total_7d < -5000:
        out["anomalies"].append({
            "kind": "system_weekly_loss",
            "value_cents": total_7d,
            "threshold_cents": -5000,
        })
    out["pg_ok"] = True
except Exception as e:
    out["error"] = f"{type(e).__name__}: {e}"

print(json.dumps(out, separators=(",", ":")))
PY
} || echo '{"pg_ok":false,"by_domain":{},"anomalies":[],"total_realized_7d_cents":0,"error":"shell_subshell_failed"}')

# Validate JSON; on failure, fall back to a minimal object.
if ! echo "$ATTRIB_JSON" | jq empty >/dev/null 2>&1; then
    log "ATTRIB_JSON not valid JSON; falling back to empty"
    ATTRIB_JSON='{"pg_ok":false,"by_domain":{},"anomalies":[],"total_realized_7d_cents":0}'
fi

# ─── 3. File-side anomaly: any open position with unrealized < -10000c ─────
# Walk paper_*_state.json positions and look for big underwater holdings.
FILE_ANOMALIES=$(/home/sibyl/sibyl/.venv/bin/python - <<'PY' 2>>"$RUN_LOG"
import glob, json, os
out = []
for path in sorted(glob.glob("data/paper_*_state.json")):
    domain = os.path.basename(path).removeprefix("paper_").removesuffix("_state.json")
    try:
        with open(path) as fh:
            d = json.load(fh)
        positions = d.get("positions") or {}
        if not isinstance(positions, dict):
            continue
        for key, pos in positions.items():
            if not isinstance(pos, dict):
                continue
            upl = pos.get("unrealized_pnl_cents")
            if upl is None:
                # Some books store it under a different name; skip silently.
                continue
            try:
                upl = int(upl)
            except (TypeError, ValueError):
                continue
            if upl < -10000:
                out.append({
                    "kind": "position_unrealized_drawdown",
                    "domain": domain,
                    "position_key": str(key)[:80],
                    "value_cents": upl,
                    "threshold_cents": -10000,
                })
    except Exception:
        continue
print(json.dumps(out, separators=(",", ":")))
PY
) || FILE_ANOMALIES='[]'
if ! echo "$FILE_ANOMALIES" | jq empty >/dev/null 2>&1; then
    FILE_ANOMALIES='[]'
fi

# ─── 4. Compose summary table for log + lesson detail ──────────────────────
TABLE_LINES="domain         | realized_total | unrealized | open_pos | trades | win%"
TABLE_LINES="$TABLE_LINES
---------------+----------------+------------+----------+--------+------"
if [ -n "$PAPER_TSV" ]; then
    while IFS=$'\t' read -r dom rp up np tc wr; do
        [ -z "$dom" ] && continue
        # Format cents → dollars + win-rate percentage
        line=$(/home/sibyl/sibyl/.venv/bin/python -c "
dom='${dom}'; rp=int('${rp}' or 0); up=int('${up}' or 0); np=int('${np}' or 0)
tc=int('${tc}' or 0); wr=float('${wr}' or 0)
print(f'{dom:<14s} | \${rp/100:+13.2f} | \${up/100:+9.2f} | {np:>8d} | {tc:>6d} | {wr*100:5.1f}')
" 2>/dev/null) && TABLE_LINES="$TABLE_LINES
$line"
    done <<< "$PAPER_TSV"
fi

PG_OK=$(echo "$ATTRIB_JSON" | jq -r '.pg_ok // false')
TOTAL_7D_C=$(echo "$ATTRIB_JSON" | jq -r '.total_realized_7d_cents // 0')
N_DB_ANOMALIES=$(echo "$ATTRIB_JSON" | jq -r '.anomalies | length')
N_FILE_ANOMALIES=$(echo "$FILE_ANOMALIES" | jq -r 'length')
N_ANOMALIES=$((N_DB_ANOMALIES + N_FILE_ANOMALIES))

VERDICT="GREEN"
[ "$N_ANOMALIES" -gt 0 ] && VERDICT="YELLOW"
[ "$N_ANOMALIES" -gt 3 ] && VERDICT="RED"

# ─── 5. One-line summary log (append-only) ─────────────────────────────────
ONE_LINER="$DATE_HOUR  $VERDICT  pg=$PG_OK  total_realized_7d=\$$(/home/sibyl/sibyl/.venv/bin/python -c "print(f'{int($TOTAL_7D_C)/100:+.2f}')" 2>/dev/null)  anomalies=$N_ANOMALIES (db=$N_DB_ANOMALIES file=$N_FILE_ANOMALIES)"
echo "$ONE_LINER" >> "$SUMMARY_LOG"
log "$ONE_LINER"
log "table:"
echo "$TABLE_LINES" | tee -a "$RUN_LOG"

# ─── 6. Always-emit routine_outcome lesson ─────────────────────────────────
# The dashboard's lessons feed shows this daily even on a clean run.
ROUTINE_SUMMARY="18-pnl-truth $DATE $VERDICT: 7d=\$$(/home/sibyl/sibyl/.venv/bin/python -c "print(f'{int($TOTAL_7D_C)/100:+.2f}')" 2>/dev/null) anomalies=$N_ANOMALIES"
ROUTINE_DETAIL_JSON=$(jq -nc \
    --arg date "$DATE" \
    --arg verdict "$VERDICT" \
    --argjson total_7d "${TOTAL_7D_C:-0}" \
    --argjson anomalies "$N_ANOMALIES" \
    --arg pg_ok "$PG_OK" \
    --arg table "$TABLE_LINES" \
    --argjson by_domain "$(echo "$ATTRIB_JSON" | jq -c '.by_domain // {}')" \
    --argjson db_anomalies "$(echo "$ATTRIB_JSON" | jq -c '.anomalies // []')" \
    --argjson file_anomalies "$FILE_ANOMALIES" \
    --arg log_path "$RUN_LOG" \
    '{date:$date, verdict:$verdict, total_realized_7d_cents:$total_7d,
      n_anomalies:$anomalies, pg_ok:$pg_ok, table:$table,
      by_domain:$by_domain, db_anomalies:$db_anomalies,
      file_anomalies:$file_anomalies, log_path:$log_path}')
LESSON_DOMAIN="meta"
emit_lesson_routine_outcome

# ─── 7. Per-anomaly lessons (one row each) ─────────────────────────────────
# These give the dashboard's anomaly feed a discrete row per breach.
emit_anomaly_lesson() {
    local anomaly_json="$1"
    local kind=$(echo "$anomaly_json" | jq -r '.kind')
    local domain_field=$(echo "$anomaly_json" | jq -r '.domain // "system"')
    local value=$(echo "$anomaly_json" | jq -r '.value_cents // 0')
    local summary="18-pnl-truth ANOMALY [$kind] domain=$domain_field value=\$$(/home/sibyl/sibyl/.venv/bin/python -c "print(f'{int($value)/100:+.2f}')" 2>/dev/null)"
    emit_lesson_generic "routine_outcome" "$summary" "$anomaly_json" "$domain_field" ""
}

# DB anomalies
echo "$ATTRIB_JSON" | jq -c '.anomalies // [] | .[]' 2>/dev/null | while IFS= read -r row; do
    [ -z "$row" ] && continue
    emit_anomaly_lesson "$row"
done

# File anomalies
echo "$FILE_ANOMALIES" | jq -c '.[]' 2>/dev/null | while IFS= read -r row; do
    [ -z "$row" ] && continue
    emit_anomaly_lesson "$row"
done

echo "DONE $DATE_HOUR $VERDICT" >> "$RUN_LOG"
log "complete: $VERDICT"
