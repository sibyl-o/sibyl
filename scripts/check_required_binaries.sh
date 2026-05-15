#!/usr/bin/env bash
# Boot-time runtime check: every binary that sibyl services depend on
# must be present on PATH and exit cleanly on `--version`.
#
# Postmortem 2026-05-13 §11. The 2026-05-13 outage's `claude` CLI
# disappeared after a package upgrade; ~10 services that depend on
# the wrapper failed silently because the binary's absence wasn't
# surfaced until the first invocation. A boot-time smoke test would
# have flagged the regression at user-manager startup instead of
# multi-hour-later during a synthesizer cron tick.
#
# Failure mode: non-zero exit + journald log line per failing binary
# → unit goes to failed state → visible via systemctl --user list-units
# --failed and (post R-P2-3) the Failed Units dashboard panel.

set -uo pipefail

# Sibyl's service dependency surface as of 2026-05-15. Format:
# "binary_name|fallback_command_to_test"
# binary_name is what `command -v` looks up; the fallback command is
# what we actually execute to prove it works (some binaries don't
# accept --version; some need extra args).
REQUIRED=(
    "claude|claude --version"
    "node|node --version"
    "npm|npm --version"
    "psql|psql --version"
    "docker|docker --version"
    "uv|uv --version"
)

# Match the systemd user-scope PATH that sibyl-*.service units use.
export PATH="/home/sibyl/.local/bin:/home/sibyl/.nvm/versions/node/v24.15.0/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

CHECKED=0
FAILED=()

for entry in "${REQUIRED[@]}"; do
    bin_name="${entry%%|*}"
    test_cmd="${entry#*|}"
    CHECKED=$((CHECKED + 1))

    if ! command -v "$bin_name" >/dev/null 2>&1; then
        FAILED+=("$bin_name: not on PATH")
        continue
    fi

    # Run the version-check with a timeout — defends against hung CLIs
    # (claude waiting on a network call, docker waiting on the daemon).
    output=$(timeout 10s $test_cmd 2>&1)
    rc=$?
    if [ $rc -ne 0 ]; then
        # Truncate output to keep the journal line readable.
        FAILED+=("$bin_name: '$test_cmd' exited $rc — $(echo "$output" | head -c 200)")
    fi
done

echo "Binary smoke-test: scanned $CHECKED required binaries"

if [ "${#FAILED[@]}" -gt 0 ]; then
    echo "" >&2
    echo "FAILED (${#FAILED[@]}):" >&2
    printf '  %s\n' "${FAILED[@]}" >&2
    echo "" >&2
    echo "Recovery hints:" >&2
    echo "  claude  : curl -fsSL https://claude.ai/install.sh | sh" >&2
    echo "  node/npm: nvm install --lts" >&2
    echo "  psql    : sudo apt install postgresql-client" >&2
    echo "  docker  : ensure dockerd is running (systemctl status docker)" >&2
    echo "  uv      : curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
    exit 1
fi

echo "All required binaries OK ✓"
exit 0
