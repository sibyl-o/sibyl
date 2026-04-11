#!/usr/bin/env bash
# Train equities v3 — cross-sectional regression on 126d horizon.
#
# Key changes from v2 (binary classifier, 21d, AUC 0.516):
#   - Cross-sectional mode: continuous percentile rank target (0-1)
#   - 126-day value horizon (matches value factor decay)
#   - Boruta feature selection (prune dead features)
#   - Sector neutral + vol adjusted (already default)
#   - Evaluation: Rank IC, IC IR, quintile spread (not AUC)
#
# 4 rounds of code review verified the pipeline is clean.
#
# Usage: bash scripts/train_equities_v3.sh

set -euo pipefail

echo "=== Equities v3: Cross-sectional regression, 126d horizon ==="

# Run 1: XGBRegressor cross-sectional + 126d + Boruta
echo ""
echo "--- Run 1/2: XGBRegressor cross-sectional ---"
mkdir -p models/equities_v3a
uv run sibyl train equities \
  --output models/equities_v3a \
  --mode cross_sectional \
  --horizon 126 \
  --boruta

echo ""
echo "--- Run 2/2: Value preset (126d, all optimizations) ---"
mkdir -p models/equities_v3b
uv run sibyl train equities \
  --output models/equities_v3b \
  --preset value \
  --horizon 126 \
  --boruta

echo ""
echo "=== Training complete ==="
echo ""
echo "Compare results:"
echo "  cat models/equities_v3a/metadata.json | python3 -m json.tool"
echo "  cat models/equities_v3b/metadata.json | python3 -m json.tool"
echo ""
echo "Deployment criteria:"
echo "  [ ] Rank IC > 0.02"
echo "  [ ] IC IR > 0.5"
echo "  [ ] Quintile 5 > Quintile 1 (monotonicity)"
