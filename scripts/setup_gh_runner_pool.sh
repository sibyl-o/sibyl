#!/usr/bin/env bash
# Spin up the gmk GitHub Actions runner pool (gh-runner-{1..N}).
#
# Idempotent: skips runners whose directory already exists. Run on gmk
# after a fresh install / reimage to recreate the parallel-CI pool.
#
# Background (2026-05-13):
#   gmk has 16 cores + 46 GB free RAM. A single self-hosted runner left
#   ~93% of the box idle during CI, so 7-job PRs took ~13 min sequentially.
#   With 8 runners the same PR finishes in ~3 min. See audit TODO #28
#   and the original setup conversation for the full story.
#
# Prerequisites:
#   - gh-runner/ already installed at /home/sibyl/gh-runner with a working
#     run.sh (the original runner — bootstrap that with the standard
#     `actions/runner` install per GH docs first).
#   - sibyl user can read /etc/sibyl/env (for any env propagation).
#   - You have a GitHub registration token. Generate from your local box
#     (NOT this machine) with:
#       gh api -X POST repos/sibyl-o/sibyl/actions/runners/registration-token --jq .token
#     Tokens are 1-hour TTL — use immediately.
#
# Usage:
#   On gmk:
#     export RUNNER_TOKEN='AABBCCDD...'   # one-time token from step above
#     bash scripts/setup_gh_runner_pool.sh        # default: 8 runners total
#     bash scripts/setup_gh_runner_pool.sh 4      # or override count
#
# What it does, per runner:
#   1. cp -r /home/sibyl/gh-runner /home/sibyl/gh-runner-N (skip if exists)
#   2. ./config.sh --replace --unattended --token $RUNNER_TOKEN
#                   --name gmk-nucbox-N --labels self-hosted,Linux,X64
#   3. Copy deploy/systemd-user/gh-runner-N.service into ~/.config/systemd/user/
#   4. systemctl --user enable --now gh-runner-N.service
#
# When done:
#   - `systemctl --user list-units 'gh-runner*'` shows N active services
#   - `gh api repos/sibyl-o/sibyl/actions/runners --jq '.runners[].name'`
#     should list gmk-nucbox + gmk-nucbox-2 ... gmk-nucbox-N

set -euo pipefail

REPO_URL='https://github.com/sibyl-o/sibyl'
SOURCE_RUNNER='/home/sibyl/gh-runner'
TARGET_COUNT="${1:-8}"

if [ -z "${RUNNER_TOKEN:-}" ]; then
    cat >&2 <<EOF
ERROR: RUNNER_TOKEN env var not set.
Generate from a box with gh CLI auth:
    gh api -X POST repos/sibyl-o/sibyl/actions/runners/registration-token --jq .token
Then re-run:
    RUNNER_TOKEN='...' bash $0 [count]
EOF
    exit 1
fi

if [ ! -d "$SOURCE_RUNNER" ]; then
    echo "ERROR: $SOURCE_RUNNER does not exist. Bootstrap the original runner first." >&2
    exit 1
fi

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SYSTEMD_USER_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$SYSTEMD_USER_DIR"

cd /home/sibyl

for ((N=2; N<=TARGET_COUNT; N++)); do
    RUNNER_DIR="gh-runner-$N"
    UNIT_NAME="gh-runner-$N.service"
    UNIT_SRC="$REPO_ROOT/deploy/systemd-user/$UNIT_NAME"

    if [ ! -f "$UNIT_SRC" ]; then
        echo "[runner $N] WARN: $UNIT_SRC not in repo — skip" >&2
        continue
    fi

    if [ -d "$RUNNER_DIR" ]; then
        echo "[runner $N] dir exists, skipping config + copy"
    else
        echo "[runner $N] copying from $SOURCE_RUNNER..."
        cp -r "$SOURCE_RUNNER" "$RUNNER_DIR"
        cd "$RUNNER_DIR"
        # Wipe per-runner state — cp inherited the original's .runner /
        # .credentials, those need to be re-issued by config.sh below.
        rm -rf _work _diag .runner .credentials .credentials_rsaparams \
               .path .env .runner_migrated 2>/dev/null || true
        ./config.sh \
            --url "$REPO_URL" \
            --token "$RUNNER_TOKEN" \
            --name "gmk-nucbox-$N" \
            --labels self-hosted,Linux,X64 \
            --replace \
            --unattended
        cd /home/sibyl
    fi

    cp -f "$UNIT_SRC" "$SYSTEMD_USER_DIR/$UNIT_NAME"
done

systemctl --user daemon-reload
for ((N=2; N<=TARGET_COUNT; N++)); do
    UNIT_NAME="gh-runner-$N.service"
    if [ -f "$SYSTEMD_USER_DIR/$UNIT_NAME" ]; then
        systemctl --user enable --now "$UNIT_NAME" || true
    fi
done

echo
echo "=== runner units ==="
systemctl --user list-units 'gh-runner*' --no-pager --no-legend | head -20
