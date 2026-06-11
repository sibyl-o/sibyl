#!/usr/bin/env bash
# Weekly auto-retrain for sports domains (mlb / nhl).
#
# Phase 1 of the autonomous learning loop for sports models (ADR-005
# extended to non-equities). Replaces the manual `sibyl train <domain>`
# cadence that fell 15 days behind on 2026-05-25 and contributed to
# the mlb drawdown trip (mlb_v1 acc=0.5309, basically random).
#
# What this does:
#   1. Computes seasons window: trailing 4 + current year. The current
#      year MUST be in --seasons or the trainer aborts with
#      "Validation set is empty" (caught 2026-05-25 in NHL retry).
#   2. Runs `sibyl train <domain>` which writes a new model directory
#      and registers it as `status=experimental` with full validation
#      metrics in `models/registry.json`.
#   3. Logs result for journalctl + structured webhook (when configured).
#
# What this DOES NOT do (Phase 2+):
#   - No gate against current production. Operator reviews metrics via
#     `sibyl model list` or the /portal/models page and manually flips
#     status='production' after a few weekly cycles look good.
#   - No auto-promotion. Promotion is operator-gated via chat_actions
#     PROMOTE kind (existing substrate, see actions.py).
#
# Schedule: Sunday early morning (mlb 02:00 UTC, nhl 02:30 UTC) — after
# Saturday games settle, before Monday paper traders fire.
#
# Promotion playbook (operator):
#   ssh gmk
#   uv run sibyl model list | grep "$DOMAIN"_v
#   # if newest experimental beats prod by ≥ +0.015 AUC, +0.01 acc:
#   uv run sibyl model promote "$DOMAIN_v<N>" --to production
#
# Failure semantics:
#   - Trainer errors → unit exits non-zero → systemd marks failed → next
#     scheduled fire retries. Current production stays in place.
#   - Trainer succeeds but metrics regressed → new model registered as
#     experimental (operator sees it, doesn't promote). Production
#     unchanged.

set -euo pipefail

# System-scope systemd units run as root with no $HOME; under `set -u` the
# UV_BIN default below ($HOME/.local/bin/uv) would abort with an unbound
# variable. Default HOME so the script is safe in that context too — the
# retrain units now also set HOME explicitly (belt-and-suspenders). Matches
# the deploy/ systemd-root-no-HOME pattern.
: "${HOME:=/home/sibyl}"

DOMAIN="${1:-}"
if [[ -z "$DOMAIN" ]]; then
    echo "usage: $0 <mlb|nhl>" >&2
    exit 64
fi
if [[ "$DOMAIN" != "mlb" && "$DOMAIN" != "nhl" ]]; then
    echo "unsupported domain: $DOMAIN (expected: mlb, nhl)" >&2
    exit 64
fi

REPO="${SIBYL_REPO_DIR:-/home/sibyl/sibyl}"
UV_BIN="${SIBYL_UV_BIN:-$HOME/.local/bin/uv}"
TS="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
CURRENT_YEAR="$(date -u +%Y)"
TRAILING_4="$((CURRENT_YEAR - 4))"

# Build seasons list: trailing 4 + current. Current year MUST be in the
# list or the temporal split returns empty val set (regression 2026-05-25).
SEASONS="$TRAILING_4"
for offset in 3 2 1 0; do
    SEASONS+=",$((CURRENT_YEAR - offset))"
done

cd "$REPO"
echo "[$TS] retrain-sports: domain=$DOMAIN seasons=$SEASONS val=$CURRENT_YEAR"

# Exec the trainer. Output streams to journal. The trainer registers
# the result in models/registry.json on success.
exec "$UV_BIN" run sibyl train "$DOMAIN" \
    --seasons "$SEASONS" \
    --val-season "$CURRENT_YEAR"
