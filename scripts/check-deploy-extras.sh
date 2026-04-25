#!/usr/bin/env bash
# Validate that /etc/sibyl/deploy.conf only references --extra prod, and
# that prod in pyproject.toml covers every Python extra imported by
# src/sibyl/. Run on the deploy target (gmk) or in CI.
#
# Why: deploy.conf and pyproject.toml's prod extra used to drift silently.
# When deploy.conf listed a subset of extras Sibyl actually needed, a
# `uv sync --frozen --extra <subset>` would strip required packages
# during deploy, and the next service run would crash on ImportError.
#
# This script enforces the single-source-of-truth invariant: deploy.conf
# only invokes prod, and prod in pyproject.toml is the canonical list.
#
# Exit 0 if everything matches, non-zero if drift detected.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DEPLOY_CONF="${DEPLOY_CONF:-/etc/sibyl/deploy.conf}"
PYPROJECT="$REPO_ROOT/pyproject.toml"

fail() { echo "FAIL: $*" >&2; exit 1; }
warn() { echo "WARN: $*" >&2; }
ok()   { echo "OK: $*"; }

# 1. deploy.conf exists
[ -r "$DEPLOY_CONF" ] || { warn "$DEPLOY_CONF not readable (skip if running outside deploy host)"; }

# 2. deploy.conf only uses --extra prod (after stripping comments/blanks)
if [ -r "$DEPLOY_CONF" ] && [ -s "$DEPLOY_CONF" ]; then
  declared=$(grep -E "^\s*--extra\s+\S+" "$DEPLOY_CONF" | awk '{print $NF}' | sort -u || true)
  if [ -z "$declared" ]; then
    warn "$DEPLOY_CONF has no --extra lines — deploy will install base deps only"
  elif [ "$declared" != "prod" ]; then
    fail "$DEPLOY_CONF declares extras [$(echo "$declared" | tr '\n' ',')] — should be only 'prod'. Edit $DEPLOY_CONF so EXTRAS=(--extra prod)"
  else
    ok "$DEPLOY_CONF references only --extra prod"
  fi
fi

# 3. Extract prod's bundle from pyproject.toml
prod_inline=$(awk '/^prod = \[/,/^\]/' "$PYPROJECT" | grep -oE 'sibyl\[[^]]+\]' | head -1)
[ -n "$prod_inline" ] || fail "Could not find prod = [...] block in $PYPROJECT"
prod_extras=$(echo "$prod_inline" | sed -E 's/sibyl\[([^]]+)\]/\1/' | tr ',' '\n' | tr -d ' ' | sort -u)

# 4. For each known extra, check whether src/sibyl imports its marker package
declare -A markers=(
  [claude]=anthropic
  [nfl]=psycopg2
  [mlb]=pybaseball
  [fomc-nlp]=transformers
  [dashboard]=fastapi
  [crypto-ml]=lightgbm
  [deep]=torch
  [ibkr]=ib_async
  [public]=public_api_sdk
  [db]=alembic
  [duckdb]=duckdb
  [rl]=stable_baselines3
  [serving]=grpc
  [rag]=faiss
  [prefect]=prefect
  [ops]=slack_bolt
)

missing=0
for extra in "${!markers[@]}"; do
  pkg="${markers[$extra]}"
  imports=$(grep -rEl --include="*.py" "(^|[^a-zA-Z_])(import|from) ${pkg}\b" "$REPO_ROOT/src/sibyl" 2>/dev/null | wc -l)
  in_prod=$(echo "$prod_extras" | grep -c "^$extra$" || true)
  if [ "$imports" -gt 0 ] && [ "$in_prod" -eq 0 ]; then
    warn "$extra is imported by $imports source files but not in prod extra"
    missing=$((missing + 1))
  fi
done

if [ "$missing" -gt 0 ]; then
  fail "$missing extra(s) imported by src/sibyl but missing from prod"
fi
ok "Every imported extra is included in prod (${#markers[@]} extras checked)"

echo ""
echo "prod extras: $(echo "$prod_extras" | tr '\n' ',' | sed 's/,$//')"
