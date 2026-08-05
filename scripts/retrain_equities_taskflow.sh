#!/usr/bin/env bash
# Equities retrain — TaskFlow-style stage-checkpointed pipeline.
#
# Replaces the monolithic retrain_equities_weekly.sh:
#   - Each stage writes a checkpoint to state.json so a partial-failure
#     run can be resumed by re-invoking the script. The 04-28 retrain
#     burned 27 minutes of training only to lose the registry update
#     when git push hit a workflow-scope rejection — this orchestrator
#     would have re-run from "register" forward.
#   - Promotion gate has 3 outcomes:
#         IC ratio >= 1.05  -> auto_promote (no operator)
#         IC ratio  < 0.95  -> auto_reject (terminal)
#         else              -> ASK via chat_action; pipeline pauses;
#                              next invocation reads operator verdict.
#   - git push retries 3x with exponential backoff (30s / 60s / 120s)
#     before surfacing failure to Telegram.
#
# Schedule via systemd timer hourly; the script is a no-op when there's
# no fresh training to do AND no pending stage to resume. Idempotent.

set -euo pipefail

REPO=/home/sibyl/sibyl
SIBYL_BIN="$REPO/.venv/bin/sibyl"
PY_BIN="$REPO/.venv/bin/python"
DATE_TAG=${RETRAIN_TAG:-$(date -u +%Y%m%d)}
STATE_DIR="$REPO/data/retrain/equities_$DATE_TAG"
STATE_FILE="$STATE_DIR/state.json"
NEW_MODEL_DIR="$REPO/models/equities_v9_$DATE_TAG"
LOG="$STATE_DIR/run.log"

mkdir -p "$STATE_DIR"

# shellcheck disable=SC1091
set -a; source /etc/sibyl/env 2>/dev/null; set +a
# shellcheck source=/home/sibyl/sibyl/scripts/lib/telegram_notify.sh
source "$REPO/scripts/lib/telegram_notify.sh" 2>/dev/null || true

log() { echo "[$(date -u +%FT%TZ)] $*" | tee -a "$LOG"; }
notify() { command -v telegram_notify >/dev/null && telegram_notify "$1" "$2" || true; }

# ─── State helpers ─────────────────────────────────────────────────────

if [ ! -f "$STATE_FILE" ]; then
    STATE_FILE_INIT="$STATE_FILE" DATE_TAG_INIT="$DATE_TAG" "$PY_BIN" - <<'PYEOF'
import json, os
from datetime import datetime, UTC
json.dump({
    "stages_complete": [],
    "date_tag": os.environ["DATE_TAG_INIT"],
    "created_at": datetime.now(UTC).isoformat(),
}, open(os.environ["STATE_FILE_INIT"], "w"), indent=2)
PYEOF
fi

# All state helpers pass values via argv to avoid shell-injection from
# floats/ratios/IDs that might contain quote characters or look like
# Python expressions. Earlier versions interpolated $1/$2 directly into
# the python -c string — code-review flagged this as a real injection
# surface, plus the auto-float-coercion ('47'.isdigit() == True) broke
# the chat_action_id resume path because int('47.0') raises.
stage_done() {
    STATE_FILE="$STATE_FILE" STAGE="$1" "$PY_BIN" - <<'PYEOF' 2>/dev/null
import json, os, sys
d = json.load(open(os.environ["STATE_FILE"]))
sys.exit(0 if os.environ["STAGE"] in d.get("stages_complete", []) else 1)
PYEOF
}
mark_stage() {
    STATE_FILE="$STATE_FILE" STAGE="$1" "$PY_BIN" - <<'PYEOF'
import json, os
p = os.environ["STATE_FILE"]
d = json.load(open(p))
stage = os.environ["STAGE"]
if stage not in d.setdefault("stages_complete", []):
    d["stages_complete"].append(stage)
json.dump(d, open(p, "w"), indent=2)
PYEOF
}
state_set() {
    # All values stored as strings — caller casts at read time. The
    # earlier "auto-detect floats" hack treated chat_action_id="47" as
    # 47.0 which then broke int("47.0") on the resume path.
    STATE_FILE="$STATE_FILE" KEY="$1" VAL="$2" "$PY_BIN" - <<'PYEOF'
import json, os
p = os.environ["STATE_FILE"]
d = json.load(open(p))
d[os.environ["KEY"]] = os.environ["VAL"]
json.dump(d, open(p, "w"), indent=2)
PYEOF
}
state_get() {
    STATE_FILE="$STATE_FILE" KEY="$1" "$PY_BIN" - <<'PYEOF' 2>/dev/null || echo ""
import json, os
d = json.load(open(os.environ["STATE_FILE"]))
print(d.get(os.environ["KEY"], ""))
PYEOF
}

# ─── Stage 1: train ────────────────────────────────────────────────────

if ! stage_done train; then
    log "[stage train] starting"
    mkdir -p "$NEW_MODEL_DIR"
    if "$SIBYL_BIN" train equities \
            --output "$NEW_MODEL_DIR" \
            --val-season 2026 \
            --ranker lambdarank \
            --horizon 252 \
            --boruta 2>&1 | tee -a "$LOG"; then
        if [ -f "$NEW_MODEL_DIR/metadata.json" ]; then
            mark_stage train
            log "[stage train] complete"
        else
            log "[stage train] FAIL: no metadata.json produced"
            notify "sibyl retrain $DATE_TAG: train stage produced no metadata" "$(tail -10 "$LOG")"
            exit 1
        fi
    else
        log "[stage train] FAIL: trainer exit non-zero"
        notify "sibyl retrain $DATE_TAG: train stage failed" "$(tail -20 "$LOG")"
        exit 1
    fi
fi

# ─── Stage 2: validate (compute multi-metric gate vs v7) ───────────────
#
# Pre-2026-05-02 this stage classified on rank_ic ratio alone, which let
# v9_20260428/30/02 promote despite IR (consistency) and hit_rate
# (directional accuracy) materially regressing vs v7. Three metrics are
# now read into state and the decision stage requires ALL THREE to pass:
#
#   * rank_ic ratio >= 1.05 (was the only check before)
#   * ic_ir ratio  >= 0.95 (consistency must not regress >5%)
#   * hit_rate ratio >= 0.95 (directional accuracy must not regress >5%)
#
# Any single regression downgrades to ASK so an operator can decide
# whether the IC gain is worth the consistency/accuracy hit.

if ! stage_done validate; then
    log "[stage validate] computing multi-metric ratios vs v7"
    OUT=$("$PY_BIN" - <<PYEOF
import json
new = json.load(open("$NEW_MODEL_DIR/metadata.json"))
prod = json.load(open("$REPO/models/equities_v7/metadata.json"))
def _get(meta, *keys, default=0.0):
    m = meta.get("metrics") or {}
    for k in keys:
        v = m.get(k)
        if v is None:
            v = meta.get(k)
        if v is not None:
            return v
    return default
# NO HARDCODED INCUMBENT DEFAULTS. These read `default=0.139` / `1.05` / `0.89` —
# v7's PRE-REBASELINE metrics, invalidated by ADR-028 because they were measured on
# ~115-name pseudo-cross-sections while the model is deployed to rank ~439. This is
# the FOURTH site of that anti-pattern and the SECOND in this domain:
# retrain_equities_weekly.sh carried the identical `or 0.139`, and fixing only that
# one would have left the invalidated bar governing this path while ADR-028 claimed
# it was retired. Found by grepping for readers of v7's metadata after a panel asked
# what else depended on it — not by looking for it.
#
# A default here is worse than an error. It substitutes a number for a MISSING
# measurement at exactly the moment the read failed, and the substitute cannot be
# rebaselined because it lives in code rather than in the metadata. With no default,
# an unreadable incumbent yields 0.0, the ratios below come out 0, and nothing
# promotes — fail-closed, with the operator able to see which side was unreadable.
#
# `gate_bar_*` first: the incumbent's RECIPE on the current basis is the bar; its
# deployed artifact's score is for REPORTING (ADR-028, sibyl.autopilot.equities_gate).
new_ic = _get(new, "rank_ic", "ic")
prod_ic = _get(prod, "gate_bar_rank_ic", "rank_ic", "ic")
new_ir = _get(new, "rank_ic_ir", "ic_ir")
prod_ir = _get(prod, "gate_bar_rank_ic_ir", "rank_ic_ir", "ic_ir")
new_hit = _get(new, "hit_rate")
prod_hit = _get(prod, "hit_rate")
ic_ratio = (new_ic / prod_ic) if prod_ic else 0
ir_ratio = (new_ir / prod_ir) if prod_ir else 0
hit_ratio = (new_hit / prod_hit) if prod_hit else 0
print(f"{new_ic:.6f} {prod_ic:.6f} {ic_ratio:.6f} "
      f"{new_ir:.6f} {prod_ir:.6f} {ir_ratio:.6f} "
      f"{new_hit:.6f} {prod_hit:.6f} {hit_ratio:.6f}")
PYEOF
)
    NEW_IC=$(echo "$OUT"  | awk '{print $1}')
    PROD_IC=$(echo "$OUT" | awk '{print $2}')
    RATIO=$(echo "$OUT"   | awk '{print $3}')
    NEW_IR=$(echo "$OUT"  | awk '{print $4}')
    PROD_IR=$(echo "$OUT" | awk '{print $5}')
    IR_RATIO=$(echo "$OUT" | awk '{print $6}')
    NEW_HIT=$(echo "$OUT"  | awk '{print $7}')
    PROD_HIT=$(echo "$OUT" | awk '{print $8}')
    HIT_RATIO=$(echo "$OUT" | awk '{print $9}')
    state_set new_ic "$NEW_IC"
    state_set prod_ic "$PROD_IC"
    state_set ratio "$RATIO"
    state_set ir_ratio "$IR_RATIO"
    state_set hit_ratio "$HIT_RATIO"
    log "[stage validate] ic_ratio=$RATIO ir_ratio=$IR_RATIO hit_ratio=$HIT_RATIO"
    mark_stage validate
fi

# ─── Stage 3: decide (auto / ask / reject) ─────────────────────────────

if ! stage_done decide; then
    EXISTING_DECISION=$(state_get decision)
    AID_EXISTING=$(state_get decision_chat_action_id)

    # Re-entry path: ASK already opened previously, just poll for verdict.
    if [ "$EXISTING_DECISION" = "ask" ] && [ -n "$AID_EXISTING" ]; then
        VERDICT=$("$PY_BIN" - <<PYEOF
from sibyl.chat_ops.actions import ChatActions
ca = ChatActions()
row = ca.get(int("$AID_EXISTING"))
print(row.status if row else "missing")
PYEOF
)
        log "[stage decide] resume: chat_action $AID_EXISTING status=$VERDICT"
        case "$VERDICT" in
            confirmed)
                mark_stage decide
                log "[stage decide] operator approved — proceeding"
                ;;
            denied|expired|missing)
                notify "sibyl retrain $DATE_TAG: operator $VERDICT" "Pipeline halted at ASK gate."
                mark_stage decide
                mark_stage register
                mark_stage commit
                mark_stage push
                exit 0
                ;;
            *)
                log "[pipeline] still pending operator (verdict=$VERDICT) — exiting"
                exit 0
                ;;
        esac
    else
        # First-time entry: multi-metric classification (IC, IR, hit_rate
        # must all clear). A regression in any of the three downgrades to
        # ASK so an operator decides explicitly.
        RATIO=$(state_get ratio)
        IR_RATIO=$(state_get ir_ratio)
        HIT_RATIO=$(state_get hit_ratio)
        DECISION=$("$PY_BIN" -c "
ic = float('$RATIO' or 0)
ir = float('$IR_RATIO' or 0)
hit = float('$HIT_RATIO' or 0)
if ic < 0.95:
    print('auto_reject')
elif ic >= 1.05 and ir >= 0.95 and hit >= 0.95:
    print('auto_promote')
else:
    print('ask')
")
        log "[stage decide] ic=$RATIO ir=$IR_RATIO hit=$HIT_RATIO -> $DECISION"
        state_set decision "$DECISION"

        case "$DECISION" in
            auto_reject)
                notify "sibyl retrain $DATE_TAG: AUTO_REJECT" \
                    "ratio=$RATIO new_ic=$(state_get new_ic) prod_ic=$(state_get prod_ic). Model kept at $NEW_MODEL_DIR for inspection."
                mark_stage decide
                mark_stage register
                mark_stage commit
                mark_stage push
                log "[pipeline] terminal AUTO_REJECT — done"
                exit 0
                ;;
            auto_promote)
                log "[stage decide] AUTO_PROMOTE — no operator gate needed"
                mark_stage decide
                ;;
            ask)
                # Write a PROMOTE chat_action and pause. The chatops consumer
                # will surface this in Telegram; operator's verdict lands in
                # chat_actions.status. Next cron invocation polls + resumes.
                # ASK fires when IC ratio passes but IR or hit_rate regressed —
                # operator decides whether the IC gain is worth the consistency
                # / accuracy cost.
                log "[stage decide] mixed signal — opening chat_action for operator approval"
                CA_OUT=$("$PY_BIN" - <<PYEOF
from sibyl.chat_ops.actions import ChatActions
ca = ChatActions()
aid = ca.request(
    kind="PROMOTE",
    payload={
        "model_id": "equities_v9_$DATE_TAG",
        "ic_ratio": float("$RATIO"),
        "ir_ratio": float("$(state_get ir_ratio)"),
        "hit_ratio": float("$(state_get hit_ratio)"),
        "new_ic": float("$(state_get new_ic)"),
        "prod_ic": float("$(state_get prod_ic)"),
        "model_dir": "$NEW_MODEL_DIR",
        "note": "retrain ASK gate: IC ratio passed but IR or hit_rate regressed >=5%",
    },
    requested_by="auto:retrain-taskflow",
    expires_in_seconds=86400,
)
print(f"chat_action_id={aid}")
PYEOF
)
                AID_NEW=$(echo "$CA_OUT" | grep -oE 'chat_action_id=[0-9]+' | tail -1 | cut -d= -f2)
                state_set decision_chat_action_id "$AID_NEW"
                notify "sibyl retrain $DATE_TAG: ASK gate" \
                    "ic=$RATIO ir=$(state_get ir_ratio) hit=$(state_get hit_ratio). One or more secondary metrics regressed >=5%. Approve via Telegram chat_action $AID_NEW."
                log "[pipeline] paused at ASK gate (chat_action_id=$AID_NEW)"
                exit 0
                ;;
        esac
    fi
fi

# ─── Stage 4: register (write to models/registry.json) ─────────────────

if ! stage_done register; then
    log "[stage register] writing registry entry"
    "$PY_BIN" - <<PYEOF
import json
from datetime import UTC, datetime
r = json.load(open("$REPO/models/registry.json"))
new_meta = json.load(open("$NEW_MODEL_DIR/metadata.json"))
entry = {
    "domain": "equities",
    "version": 9,
    "path": "$NEW_MODEL_DIR".replace("$REPO/", ""),
    "status": "candidate",
    "trained_at": datetime.now(UTC).isoformat(),
    "registered_at": datetime.now(UTC).isoformat(),
    "n_features": new_meta.get("n_features", 0),
    "metadata": new_meta,
}
key = f"equities_v9_$DATE_TAG"
if isinstance(r, list): r.append(entry)
else: r[key] = entry
json.dump(r, open("$REPO/models/registry.json", "w"), indent=2)
print(f"Registered {key}")
PYEOF
    mark_stage register
fi

# ─── Stage 5: commit ───────────────────────────────────────────────────

if ! stage_done commit; then
    log "[stage commit] git commit"
    cd "$REPO"
    # ADR-011 Phase 1: registry.json is gitignored + PG is the registry source
    # of truth — do not commit it. (The model dir is gitignored too.)
    git add "models/equities_v9_$DATE_TAG" 2>&1 | tee -a "$LOG"
    if git diff --cached --quiet; then
        log "[stage commit] nothing to commit (already committed?)"
    else
        git commit -m "Auto-retrained equities_v9_$DATE_TAG (candidate); ratio=$(state_get ratio) vs v7" 2>&1 | tee -a "$LOG"
    fi
    mark_stage commit
fi

# ─── Stage 6: push (with exponential backoff retry) ────────────────────

if ! stage_done push; then
    cd "$REPO"
    DELAYS=(30 60 120)
    PUSHED=0
    for attempt in 1 2 3; do
        log "[stage push] attempt $attempt/3"
        if git push origin HEAD 2>&1 | tee -a "$LOG"; then
            log "[stage push] success on attempt $attempt"
            PUSHED=1
            break
        fi
        if [ "$attempt" -lt 3 ]; then
            DELAY=${DELAYS[$((attempt - 1))]}
            log "[stage push] failed; sleeping ${DELAY}s before retry"
            sleep "$DELAY"
        fi
    done
    if [ "$PUSHED" -eq 1 ]; then
        mark_stage push
        notify "sibyl retrain $DATE_TAG: PROMOTED + pushed" \
            "ratio=$(state_get ratio) decision=$(state_get decision). Model registered as candidate."
    else
        log "[stage push] FAILED after 3 attempts — surfacing to operator"
        notify "sibyl retrain $DATE_TAG: PUSH FAILED after 3 retries" \
            "Model is committed locally but origin push rejected. Manual intervention needed. Likely OAuth scope issue or workflow-touching commit. State at $STATE_FILE."
        exit 1
    fi
fi

log "[pipeline] complete — all stages done"
exit 0
