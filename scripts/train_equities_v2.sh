#!/usr/bin/env bash
# Train equities v2 — first model on fully fixed pipeline.
#
# Key fixes since v1:
#   - DataAccessor enforces point-in-time (5 look-ahead bugs fixed)
#   - FCF yield corrected (was 100x error)
#   - Forward PE / PEG ratio properly separated
#   - Quality factors use correct academic formulas (Sloan, net debt/EBITDA, capex/D&A)
#   - LLM features now functional (dict/getattr mismatch fixed)
#   - Macro data reads from correct path
#   - Model output: raw XGBoost scores (was [0.75, 0.90] "buy everything")
#   - MACD signal = signal line EMA (was identical to histogram)
#   - Kelly position size removed from features (circular logic)
#   - 60+ context parameters wired through
#
# The model WILL show lower metrics than v1 — v1 had look-ahead bias.
# Lower but honest metrics are expected and correct.
#
# Usage: bash scripts/train_equities_v2.sh

set -euo pipefail

OUTPUT_DIR="models/equities_v2"
mkdir -p "$OUTPUT_DIR"

echo "=== Training equities v2 (fixed pipeline, first honest model) ==="
echo "Output: $OUTPUT_DIR"
echo ""

uv run sibyl train equities \
  --output "$OUTPUT_DIR"

echo ""
echo "=== Training complete ==="
echo "Validation checklist:"
echo "  [ ] Rank IC > 0 (any positive IC is real signal)"
echo "  [ ] Metrics LOWER than v1 (expected — v1 had look-ahead bias)"
echo "  [ ] Feature importance makes economic sense"
echo "  [ ] No NaN in feature importance (LLM features should contribute)"
echo ""
echo "If validation passes, update configs/paper_equities.toml model_dir"
