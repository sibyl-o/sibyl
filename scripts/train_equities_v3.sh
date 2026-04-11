#!/usr/bin/env bash
# Train equities v3 — cross-sectional regression on 126d horizon.
#
# The trainer defaults to cross_sectional mode (XGBRegressor on percentile rank).
# Key change from v2: 126d horizon (was 21d) + Boruta feature selection.
#
# 4 rounds of code review verified the pipeline is clean.

set -euo pipefail

echo "=== Equities v3: Cross-sectional regression, 126d horizon ==="

# Run 1: Default cross-sectional + 126d + Boruta
echo ""
echo "--- Run 1/2: XGBRegressor cross-sectional 126d ---"
mkdir -p models/equities_v3a
uv run sibyl train equities \
  --output models/equities_v3a \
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
echo "  cat models/equities_v3a/metadata.json | python3 -m json.tool"
echo "  cat models/equities_v3b/metadata.json | python3 -m json.tool"
