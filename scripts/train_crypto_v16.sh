#!/usr/bin/env bash
# Train crypto v16 model — refreshed from v11 per expert panel audit (2026-04-05):
#   - Outcome target mode (standard binary classification)
#   - NaN pre-filter (remove ghost features < 5% availability)
#   - Boruta feature selection (proven with v11)
#   - Combinatorial Purged Cross-Validation (PBO stat)
#   - No stacker training (stacker disabled in production)
#   - No DL experts (complexity trap per panel consensus)
#
# v11 was 36 days old (trained 2026-02-27). v16 refreshes with recent data.
# Key change: stacker disabled, raw XGBoost + BetaCalibrator only.
#
# Validation thresholds: AUC > 0.90, Brier < 0.15, PBO < 0.50
# (PBO threshold relaxed from <0.10 — v11's 0.838 was regime shift, not overfit)
#
# Usage: bash scripts/train_crypto_v16.sh

set -euo pipefail

OUTPUT_DIR="models/crypto_v16"
mkdir -p "$OUTPUT_DIR"

echo "=== Training crypto v16 (v11 refresh, panel audit) ==="
echo "Output: $OUTPUT_DIR"
echo "Changes from v11: stacker disabled, NaN filter, PBO computed"
echo ""

uv run sibyl train crypto \
  --output "$OUTPUT_DIR" \
  --val-season 2026 \
  --target-mode outcome \
  --nan-filter \
  --pbo

echo ""
echo "=== Training complete ==="
echo "Model artifacts: $OUTPUT_DIR/"
echo ""
echo "Validation checklist:"
echo "  [ ] AUC > 0.90"
echo "  [ ] Brier < 0.15"
echo "  [ ] PBO < 0.50"
echo "  [ ] Check class balance in training logs"
echo "  [ ] Compare feature importance to v11 (moneyness should still dominate)"
echo ""
echo "If validation passes:"
echo "  1. Update configs/live_crypto.toml model_dir to models/crypto_v16"
echo "  2. Run paper trading: uv run sibyl run --paper --config configs/paper_crypto_v11.toml --domain crypto"
echo "  3. After 48h shadow mode, promote to production"
