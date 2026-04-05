#!/usr/bin/env bash
# Train crypto v16b — regularized model per expert panel consensus (2026-04-05).
#
# Key changes from v16:
#   - Aggressive regularization: max_depth=4, LR=0.01, reg_lambda=5, reg_alpha=0.5
#   - Sample weight decay halflife: 180d (was 60d)
#   - Target permutation importance for feature selection (64 → ~30-40)
#   - Tuning grid expanded (learning_rate, reg_alpha, reg_lambda, subsample, etc.)
#   - CPCV with n_groups=10, embargo_pct=0.02 (~93 day embargo)
#
# Target metrics: PBO < 0.50, AUC > 0.85, Brier < 0.15, features 30-40
#
# Usage: bash scripts/train_crypto_v16b.sh

set -euo pipefail

OUTPUT_DIR="models/crypto_v16b"
mkdir -p "$OUTPUT_DIR"

echo "=== Training crypto v16b (regularized, panel consensus) ==="
echo "Output: $OUTPUT_DIR"
echo "Changes: max_depth=4, LR=0.01, reg_lambda=5, halflife=180d, target-perm"
echo ""

uv run sibyl train crypto \
  --output "$OUTPUT_DIR" \
  --val-season 2026 \
  --target-mode outcome \
  --nan-filter \
  --target-perm \
  --pbo

echo ""
echo "=== Training complete ==="
echo "Validation checklist:"
echo "  [ ] PBO < 0.50  (HARD REQUIREMENT)"
echo "  [ ] AUC > 0.85"
echo "  [ ] Brier < 0.15"
echo "  [ ] Feature count 30-40"
echo "  [ ] Compare v16 (PBO=0.924) vs v16b"
echo ""
echo "If validation passes, run shadow mode:"
echo "  uv run python scripts/edge_scanner_service.py --shadow"
