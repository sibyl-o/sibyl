#!/usr/bin/env bash
# Weekly equities v7-line retrain on GMK (ROCm-aware).
#
# Schedule: Saturday morning. Trains a fresh equities model into a
# timestamped directory, validates against current production v7 on the
# held-out validation set, and only promotes if metrics improve.
#
# Why Saturday: NYSE is closed (no live data races); gives time before
# Tuesday's Festina cadence (Mon evening v7-bootstrap reads the
# promoted model).
#
# Why ROCm: PyTorch on the Radeon 780M (gfx1103) is sufficient for the
# ranker head; XGBoost still uses CPU (XGBoost-ROCm is broken on AMD,
# silently falls back to CPU per CLAUDE.md). LightGBM also CPU-only.
# So this is "ROCm-aware" mostly meaning: doesn't break on a GPU box.
#
# Promotion gate:
#   - Validation Rank IC must be within 95% of current production
#     v7 (IC=0.139). If new IC < 0.132, abort + Slack alert.
#   - If passes, register in models/registry.json as next version
#     (e.g. equities_v9_yyyymmdd) and auto-commit.
#   - Operator can manually flip status='production' after observing
#     a few weekly cycles.

set -euo pipefail

REPO=/home/sibyl/sibyl
LOG_DIR=/home/sibyl/claude-routines/logs
DATE=$(date -u +%Y%m%d)
NEW_MODEL_DIR="$REPO/models/equities_v9_$DATE"
LOG="$LOG_DIR/retrain-equities-$DATE.log"
mkdir -p "$LOG_DIR" "$NEW_MODEL_DIR"

cd "$REPO"

# Use the prebuilt venv directly. systemd's minimal PATH excludes
# /home/sibyl/.local/bin where ``uv`` lives, so ``uv run sibyl …``
# fails with status=127 ("uv: command not found") under the
# ``sibyl-retrain-equities.service`` unit. Other production units
# (e.g. ``sibyl-festina-run.service``) already invoke the venv
# binaries by absolute path; this script now matches.
SIBYL_BIN="$REPO/.venv/bin/sibyl"
PY_BIN="$REPO/.venv/bin/python"

{
  echo "[retrain] start $(date -u +%FT%TZ)"
  echo "[retrain] target: $NEW_MODEL_DIR"

  # Phase 1: Train. Match v7 production config so the new model is
  # actually comparable: LambdaRank cross-sectional ranker, 252d
  # horizon, Boruta feature selection (same 97-of-497 winnowing
  # process v7 used). Without these flags, the trainer defaults to
  # a 21d binary classifier whose metadata.json lacks rank_ic and
  # the Phase-2 promotion check trivially rejects with new_ic=0.0.
  "$SIBYL_BIN" train equities \
      --output "$NEW_MODEL_DIR" \
      --val-season 2026 \
      --ranker lambdarank \
      --horizon 252 \
      --boruta 2>&1 | tee -a "$LOG"

  if [ ! -f "$NEW_MODEL_DIR/metadata.json" ]; then
    echo "[retrain] FAIL: no metadata.json produced" | tee -a "$LOG"
    # Slack alert
    if [ -n "${SLACK_WEBHOOK_URL:-}" ]; then
      curl -fsS -X POST -H 'Content-type: application/json' \
        --data "{\"text\":\"⚠️ Sibyl retrain FAILED $DATE — no metadata produced. See $LOG\"}" \
        "$SLACK_WEBHOOK_URL" > /dev/null 2>&1 || true
    fi
    exit 1
  fi

  # Phase 2: Compare new vs production v7.
  # rank_ic lives under metadata.metrics, not at top level — the
  # earlier flat lookup masked a real comparison and always returned
  # 0.0 for binary-classifier runs (lacking the field entirely).
  "$PY_BIN" <<PYEOF | tee -a "$LOG"
import json
new = json.load(open("$NEW_MODEL_DIR/metadata.json"))
prod = json.load(open("models/equities_v7/metadata.json"))
def _rank_ic(meta: dict) -> float:
    m = meta.get("metrics") or {}
    return m.get("rank_ic") or m.get("ic") or meta.get("rank_ic") or meta.get("ic") or 0.0
new_ic = _rank_ic(new)
prod_ic = _rank_ic(prod) or 0.139
ratio = (new_ic / prod_ic) if prod_ic else 0
print(f"new_ic={new_ic:.4f}  prod_ic={prod_ic:.4f}  ratio={ratio:.2%}")
print(f"PROMOTION_DECISION={'PROMOTE' if ratio >= 0.95 else 'REJECT'}")
PYEOF

  DECISION=$(grep "PROMOTION_DECISION=" "$LOG" | tail -1 | cut -d= -f2)
  echo "[retrain] decision: $DECISION"

  # Phase 3: Auto-register + commit if promoted.
  if [ "$DECISION" = "PROMOTE" ]; then
    "$PY_BIN" <<PYEOF
import json
from datetime import UTC, datetime
r = json.load(open("models/registry.json"))
ms = r if isinstance(r, list) else list(r.values())
new_meta = json.load(open("$NEW_MODEL_DIR/metadata.json"))
entry = {
    "domain": "equities",
    "version": 9,
    "path": "$NEW_MODEL_DIR".replace("$REPO/", ""),
    "status": "candidate",  # operator promotes to production manually after observation
    "trained_at": datetime.now(UTC).isoformat(),
    "registered_at": datetime.now(UTC).isoformat(),
    "n_features": new_meta.get("n_features", 0),
    "metadata": new_meta,
}
if isinstance(r, list):
    r.append(entry)
else:
    r[f"equities_v9_$DATE"] = entry
json.dump(r, open("models/registry.json", "w"), indent=2)
print(f"Registered {entry['path']} as candidate")
PYEOF

    # Phase 4: ADR-011 — PG is the registry source of truth. The train step
    # above already registered the candidate in Postgres; the model dir is
    # served from gmk's local disk. We deliberately do NOT git-commit/push the
    # model artifacts from prod:
    #   1. Pushing model dirs to origin/main from gmk is the prod↔main
    #      divergence ADR-011 explicitly ended (registry → PG cutover).
    #   2. The auto_commit path FAILED the whole retrain (exit 128,
    #      "git --local: not inside a git repository") on a transient .git state
    #      *after* a successful train+promote — turning a green retrain into a
    #      false unit failure that ticketed the service-failure digest. A
    #      best-effort artifact commit must never fail the job that produced it.
    # The earlier comment here claimed the model dir was gitignored; it is not
    # (423 model files are tracked), so auto_commit would have actually pushed
    # it. Untracking model artifacts is the separate models/-gitignore cleanup.
    echo "[retrain] registered equities_v9_$DATE in PG (candidate); model dir kept on local disk, not committed (ADR-011 PG-SoT)" | tee -a "$LOG"
  else
    echo "[retrain] not promoting; new model kept at $NEW_MODEL_DIR for inspection"
  fi

  # Phase 5: Slack summary.
  if [ -n "${SLACK_WEBHOOK_URL:-}" ]; then
    SUMMARY=$(grep -E "ic|DECISION|PROMOTE|Registered" "$LOG" | tail -10)
    curl -fsS -X POST -H 'Content-type: application/json' \
      --data "{\"text\":\"Sibyl weekly equities retrain $DATE:\n\`\`\`\n$SUMMARY\n\`\`\`\"}" \
      "$SLACK_WEBHOOK_URL" > /dev/null 2>&1 || true
  fi

  echo "[retrain] complete $(date -u +%FT%TZ)"
} 2>&1 | tee -a "$LOG"
