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
#   - Validation Rank IC must reach 95% of the incumbent's bar. The bar is
#     `metrics.gate_bar_rank_ic` in models/equities_v7/metadata.json — NOT a
#     number written here. These lines used to state a specific IC value and a
#     specific reject threshold; ADR-028 invalidated both (they were measured on
#     pseudo-cross-sections carrying a quarter of the universe the model ranks),
#     and the prose could not be rebaselined along with the metadata, so the
#     file that IMPLEMENTS the gate documented the wrong bar for four months.
#     A gate bar restated in prose is a second source of truth. Say where the
#     bar LIVES, never what it is — the actual values belong in ADR-028 and in
#     the metadata, both of which get updated when the basis changes.
#   - Both sides must declare a matching `metrics.basis`, or the comparison is
#     REFUSED. See sibyl.autopilot.equities_gate.decide.
#   - The bar is rank IC AND rank-IC IR: the candidate's `metrics.rank_ic_ir`
#     must ALSO reach 95% of `metrics.gate_bar_rank_ic_ir` (2026-10-12: a
#     candidate at half the bar's IR printed PROMOTE on its IC alone).
#   - The candidate's top-level `val_years` must EQUAL the bar's recorded
#     geometry, `metrics.gate_bar_val_years`, or the comparison is REFUSED. While
#     the bar records none, every candidate is refused with that reason, until
#     the recipe is re-measured under this unit's --val-years and labelled.
#   - So must the rest of the split-geometry fingerprint: the candidate's
#     top-level `test_months`, `train_years`, `target_horizon_days`,
#     `split_algorithm`, `sample_frequency_days`, `expanding_window` and
#     `purge_embargo_days_effective` must EQUAL the bar's
#     `metrics.gate_bar_<field>`, or the comparison is REFUSED naming the field
#     (see SPLIT_GEOMETRY_FIELDS; `split_algorithm` must also be one of
#     SPLIT_ALGORITHMS).
#   - If passes, register in models/registry.json as next version
#     (e.g. equities_v9_yyyymmdd) with status=candidate. Per ADR-011 PG is
#     the registry source of truth and `sibyl train` already registered the
#     model there; the artifacts are NOT git-committed/pushed (#938).
#   - Operator can manually flip status='production' after observing
#     a few weekly cycles.
#
# Failure model: training is the only fatal phase. Once a model with a
# metadata.json exists, the downstream bookkeeping (vs-v7 compare, registry
# candidate write, Slack summary) is best-effort and CANNOT fail the unit —
# a green retrain must never be reported as a unit failure (the #938 incident
# class: the dropped Phase-4 auto_commit failed exit-128 *after* a successful
# train and ticketed the service-failure digest). A failed train (the trainer
# exits non-zero, or leaves no metadata.json) takes the FAIL branch: a
# "[retrain] FAIL" line, a Slack alert, exit 1.

set -euo pipefail

# REPO/LOG_DIR are overridable so the unit can be exercised hermetically in
# tests (mirrors retrain_sports_weekly.sh's SIBYL_REPO_DIR); both default to
# the production paths, so the gmk unit's behavior is unchanged.
REPO="${SIBYL_REPO_DIR:-/home/sibyl/sibyl}"
LOG_DIR="${SIBYL_RETRAIN_LOG_DIR:-/home/sibyl/claude-routines/logs}"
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
  # --val-years 3 (#2531): at --horizon 252 the default validation window cannot
  # be purged (the trainer refuses, which failed this unit on 2026-10-10), and 4
  # leaves no training set on gmk's data (it starts 2020-07-27; measured 10-12).
  # 3 is the largest value that trains: equities_v7_vy3, Rank IC 0.0556, IR 0.94.
  #
  # TRAIN_RC is the TRAINER's exit status, read before `set -e` can act on it.
  # Under `set -euo pipefail` a failed `sibyl train | tee` used to abort this
  # block right here, BEFORE the FAIL/Slack branch below: 4 of 4 failed Saturdays
  # (2026-09-19..10-10, PurgeInfeasibleError) logged no "[retrain] FAIL" line and
  # sent no alert. The `||` exempts the pipeline from `set -e`; PIPESTATUS[0] is
  # `sibyl`, not `tee`.
  TRAIN_RC=0
  "$SIBYL_BIN" train equities \
      --output "$NEW_MODEL_DIR" \
      --val-season 2026 \
      --ranker lambdarank \
      --horizon 252 \
      --boruta \
      --val-years 3 2>&1 | tee -a "$LOG" || TRAIN_RC=${PIPESTATUS[0]}

  # Training failed if the trainer said so OR left no model. A non-zero exit after
  # a metadata.json was written is still a failure: that artifact is never
  # compared or registered.
  FAIL_REASON=""
  if [ "$TRAIN_RC" -ne 0 ]; then
    FAIL_REASON="sibyl train exited $TRAIN_RC"
  elif [ ! -f "$NEW_MODEL_DIR/metadata.json" ]; then
    FAIL_REASON="no metadata.json produced"
  fi
  if [ -n "$FAIL_REASON" ]; then
    # `|| true`: a log that cannot be appended to (disk full, a permission change)
    # must never abort this branch before its alert (#2560 round 1).
    echo "[retrain] FAIL: $FAIL_REASON" | tee -a "$LOG" || true
    # Slack alert
    if [ -n "${SLACK_WEBHOOK_URL:-}" ]; then
      curl -fsS -X POST -H 'Content-type: application/json' \
        --data "{\"text\":\"⚠️ Sibyl retrain FAILED $DATE — $FAIL_REASON. See $LOG\"}" \
        "$SLACK_WEBHOOK_URL" > /dev/null 2>&1 || true
    fi
    exit 1
  fi

  # Phase 2: Compare new vs production v7.
  # rank_ic lives under metadata.metrics, not at top level — the
  # earlier flat lookup masked a real comparison and always returned
  # 0.0 for binary-classifier runs (lacking the field entirely).
  # Non-fatal (`|| echo …`): a comparison that can't read prod-v7 metadata
  # must not fail a job whose training already succeeded; it falls through to
  # the no-promote path (production v7 stays) with a WARN.
  # The DECISION now lives in sibyl.autopilot.equities_gate so it can be TESTED.
  # It sat inline here for four months, where nothing exercised it, and what it did
  # was divide a candidate IC by the incumbent's with a hardcoded 0.139 fallback and
  # NO check that the two were measured the same way — which is how v7's
  # pseudo-cross-section number became a bar no candidate could clear (ADR-028).
  # Invoked as the CLI SHIM, not as an ad-hoc heredoc. `equities_gate.main` is the
  # half that guarantees a PROMOTION_DECISION line on EVERY path — unreadable file,
  # malformed JSON, wrong arity. The heredoc that used to live here called `decide`
  # directly with a bare `json.load`, so a malformed candidate metadata raised and
  # printed NO decision line at all. That mattered because of the next paragraph.
  DECISION_FILE="$NEW_MODEL_DIR/promotion_decision.txt"
  PYTHONPATH="$REPO/src" "$PY_BIN" -m sibyl.autopilot.equities_gate \
      "$NEW_MODEL_DIR/metadata.json" "models/equities_v7/metadata.json" \
      > "$DECISION_FILE" 2>&1 \
      || echo "[retrain] WARN: vs-v7 comparison exited non-zero; see $DECISION_FILE" | tee -a "$LOG"
  cat "$DECISION_FILE" | tee -a "$LOG"

  # READ THE DECISION FROM THIS RUN'S FILE, NOT FROM THE ACCUMULATED LOG.
  #
  # This was `grep PROMOTION_DECISION= "$LOG" | tail -1`. "$LOG" is per-DAY
  # (retrain-equities-$DATE.log) and appended with `tee -a`, so a second run on the
  # same day — a retry, a manual re-run after a fix — reads the PREVIOUS run's
  # decision whenever the current one emits none. A prior PROMOTE would then
  # register a model that was never compared. Two panel legs found this
  # independently and they were right: the log is a transcript, not a return value.
  #
  # `|| true` keeps a missing/unreadable file from aborting a retrain that already
  # succeeded; an empty DECISION falls through to the no-promote branch, which is
  # the safe direction.
  DECISION=$(grep "PROMOTION_DECISION=" "$DECISION_FILE" 2>/dev/null | tail -1 | cut -d= -f2 || true)
  echo "[retrain] decision: $DECISION"

  # Phase 3: Auto-register if promoted. Non-fatal (`|| echo …`): the candidate
  # is already in PG (the ADR-011 SoT) from the `sibyl train` step above, and
  # models/registry.json is gitignored + regenerated on gmk — so an absent or
  # malformed registry.json must NOT fail a successful, promoted retrain.
  if [ "$DECISION" = "PROMOTE" ]; then
    "$PY_BIN" <<PYEOF || echo "[retrain] WARN: registry.json candidate write failed (non-fatal — PG SoT already has it)" | tee -a "$LOG"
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
    SUMMARY=$(grep -E "ic|DECISION|PROMOTE|Registered" "$LOG" | tail -10 || true)
    curl -fsS -X POST -H 'Content-type: application/json' \
      --data "{\"text\":\"Sibyl weekly equities retrain $DATE:\n\`\`\`\n$SUMMARY\n\`\`\`\"}" \
      "$SLACK_WEBHOOK_URL" > /dev/null 2>&1 || true
  fi

  echo "[retrain] complete $(date -u +%FT%TZ)"
} 2>&1 | tee -a "$LOG"
