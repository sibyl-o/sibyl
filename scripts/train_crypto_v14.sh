#!/usr/bin/env bash
# Train crypto v14 model with alpha overhaul features:
#   - Edge residual target mode (predict mispricing vs BS baseline)
#   - Consensus feature selection (multi-model voting, replaces Boruta)
#   - NaN pre-filter (remove ghost features < 5% availability)
#   - Target permutation test (statistical significance gate)
#   - Tail augmentation + ChronosLite + NeuralRegime + iTransformer
#   - Combinatorial Purged Cross-Validation (PBO stat)
#
# Expected: lower headline accuracy (moneyness trick gone),
#           higher edge_cents > 0 signal count, edge residual metrics.
#
# Usage: bash scripts/train_crypto_v14.sh

set -euo pipefail

OUTPUT_DIR="models/crypto_v14"
mkdir -p "$OUTPUT_DIR"

echo "=== Training crypto v14 (edge residual + consensus) ==="
echo "Output: $OUTPUT_DIR"
echo ""

uv run sibyl train crypto \
  --output-dir "$OUTPUT_DIR" \
  --price-interval 1h \
  --val-year 2026 \
  --target-mode edge_residual \
  --consensus \
  --nan-filter \
  --use-target-permutation \
  --use-tail-augmentation \
  --chronos --neural-regime --itransformer \
  --compute-pbo

echo ""
echo "=== Training complete ==="
echo "Model artifacts: $OUTPUT_DIR/"
echo "Next: uv run sibyl run --paper --config configs/paper_crypto_v14.toml --domain crypto"
