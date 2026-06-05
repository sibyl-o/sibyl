#!/usr/bin/env bash
# PreToolUse(Write|Edit) hook: refuse hand-edits to FROZEN production model artifacts.
#
# WHY: CLAUDE.md declares the production models frozen — "v7 = canonical
# production. Frozen. LiveTrader(production) reads only v7." But those model
# dirs (model.json, feature_names.json, metadata.json, ...) are git-tracked
# plain JSON, and the pre-commit hook only lints .py. So a careless Write/Edit
# (or a jq one-liner) to v7 coefficients ships a corrupted production artifact
# with ZERO gate catching it — exactly the failure mode behind the 2026-06-01
# gkx-alpha bug (a stale/NaN feature served from the score path). This hook
# intercepts the edit BEFORE it lands, which a rule (advisory) or a command
# (operator must remember to run it) cannot.
#
# SCOPE: only the dirs LiveTrader reads in production. v8/v9 + dated/experimental
# dirs stay editable on purpose (the lever-ablation + challenger workflow needs
# them). Update PROD_DIRS when a new model is promoted to production.
#
# Input: PreToolUse JSON on stdin with `.tool_input.file_path`.
# Exit: 0 allow, 2 block (stderr shown to the model).
# Bypass: SIBYL_MODEL_EDIT_UNSAFE=1 (whole hook) for a deliberate edit.
set -uo pipefail

if [[ -n "${SIBYL_MODEL_EDIT_UNSAFE:-}" ]]; then
    exit 0
fi

# No jq = can't safely parse; fail open (don't wedge edits on missing infra).
if ! command -v jq >/dev/null 2>&1; then
    exit 0
fi

payload=""
if [[ ! -t 0 ]]; then
    payload=$(cat)
fi
if [[ -z "$payload" && -n "${CLAUDE_TOOL_INPUT:-}" ]]; then
    payload="$CLAUDE_TOOL_INPUT"
fi
if [[ -z "$payload" ]]; then
    exit 0
fi

# Write uses .file_path; Edit/MultiEdit use .file_path too. notebook uses
# .notebook_path (not a model dir, so ignore).
file_path=$(printf '%s' "$payload" | jq -r '.tool_input.file_path // empty' 2>/dev/null || echo "")
if [[ -z "$file_path" ]]; then
    exit 0
fi

# Exact production-model dir names. Ordering doesn't matter: each alternative is
# anchored by a trailing "/", so "equities_v7" will NOT match "equities_v7_5d"
# or the non-production "equities_v7a_short" — only an exact dir match blocks.
PROD_DIRS="equities_v7|equities_v7_5d|equities_v7_63d|crypto_v16b|nfl_v3|mlb_v2|nhl_v1|weather_v2"

if [[ "$file_path" =~ (^|/)models/(${PROD_DIRS})/ ]]; then
    matched_dir="${BASH_REMATCH[2]}"
    echo "" >&2
    echo "═══════════════════════════════════════════════════════════════" >&2
    echo "  FROZEN-MODEL BLOCK: refusing to edit a production model artifact" >&2
    echo "═══════════════════════════════════════════════════════════════" >&2
    echo "  File:  $file_path" >&2
    echo "  Model: models/$matched_dir  (FROZEN — read by LiveTrader in production)" >&2
    echo "" >&2
    echo "  Production model dirs are immutable, version-pinned artifacts" >&2
    echo "  (CLAUDE.md §Equities model version policy). Hand-editing the JSON" >&2
    echo "  ships a corrupted model with no training/calibration gate." >&2
    echo "" >&2
    echo "  To change a production model, TRAIN a new versioned dir:" >&2
    echo "    uv run sibyl train <domain>          # writes a fresh models/<v> dir" >&2
    echo "  then promote it through the registry + the 6-metric gate." >&2
    echo "" >&2
    echo "  Genuinely need this one edit (e.g. a metadata typo)?" >&2
    echo "    SIBYL_MODEL_EDIT_UNSAFE=1   (one-shot bypass; then doc-sync)" >&2
    echo "═══════════════════════════════════════════════════════════════" >&2
    exit 2
fi

exit 0
