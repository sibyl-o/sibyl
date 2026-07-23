#!/usr/bin/env bash
# Post-boot sanity oneshot — gate gmk's "is the box really up?" state.
#
# Postmortem 2026-05-13: a kernel auto-reboot took the box down silently
# because every individual recovery mechanism either fired in isolation
# (env-perm test, claude CLI presence, ibgateway restart policy, zombie
# detector) or didn't exist. There was no single gate that said "the box
# is fully up or it isn't." A user-visible /health endpoint claimed OK
# while ~31 services were silently broken on /etc/sibyl/env perms.
#
# This script composes the existing detection scripts into one PASS/FAIL
# JSON, written to data/post_boot_sanity.json:
#
#   1. env-perm invariants (check_env_perms.sh)
#   2. env files actually readable (check_env_files_readable.sh)
#   3. claude CLI on PATH (the OpenClaw + CI-fail-dispatch path)
#   4. no zombie trader processes (zombie_check.sh)
#   5. runner pool ≥6 of 8 active (runner_health.json)
#   6. IBKR gateway socket reachable (ibkr_connectivity.json)
#
# Exit 0 = all PASS. Exit 1 = at least one FAIL. The companion
# /api/portal/health endpoint reads the JSON; external watchers (e.g.
# the IR-#3 Cloudflare healthcheck) consume the API.
#
# Tier-2 audit follow-up (2026-05-21). Each check is best-effort —
# missing prerequisite tools (jq, runner_health.json absent) are
# warnings, not failures. Failure means we positively detected a
# broken state.

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [ -n "${SIBYL_DATA_DIR:-}" ]; then
    OUTPUT_DIR="$SIBYL_DATA_DIR"
else
    OUTPUT_DIR="$REPO_ROOT/data"
fi
mkdir -p "$OUTPUT_DIR" 2>/dev/null
OUTPUT="$OUTPUT_DIR/post_boot_sanity.json"
NOW=$(date -u +%FT%TZ)

checks_passed=()
checks_failed=()
checks_skipped=()

record() {
    local name="$1" status="$2" detail="$3"
    case "$status" in
        pass) checks_passed+=("$(printf '{"name":"%s","detail":"%s"}' "$name" "${detail//\"/\\\"}")") ;;
        fail) checks_failed+=("$(printf '{"name":"%s","detail":"%s"}' "$name" "${detail//\"/\\\"}")") ;;
        skip) checks_skipped+=("$(printf '{"name":"%s","detail":"%s"}' "$name" "${detail//\"/\\\"}")") ;;
    esac
}

# ─── Check 1: env-perm invariants + /etc/sibyl/env well-formedness ─
if [ -x "$REPO_ROOT/scripts/check_env_perms.sh" ]; then
    if "$REPO_ROOT/scripts/check_env_perms.sh" >/dev/null 2>&1; then
        record "env_perms" pass "/etc/sibyl/*.env modes + owners OK; env well-formed"
    else
        record "env_perms" fail "see data/env_perms.json (perm/owner violations or malformed env lines)"
    fi
else
    record "env_perms" skip "check_env_perms.sh not present"
fi

# ─── Check 2: env files readable ──────────────────────────────────
if [ -x "$REPO_ROOT/scripts/check_env_files_readable.sh" ]; then
    if "$REPO_ROOT/scripts/check_env_files_readable.sh" >/dev/null 2>&1; then
        record "env_readable" pass "EnvironmentFile= paths all readable"
    else
        record "env_readable" fail "at least one unit can't read its EnvironmentFile"
    fi
else
    record "env_readable" skip "check_env_files_readable.sh not present"
fi

# ─── Check 3: claude CLI on PATH ──────────────────────────────────
# OpenClaw + CI fail-dispatcher both spawn `claude` subprocesses.
# Missing claude = both halt silently. Postmortem §11.
# Belt-and-suspenders: PATH check first, then explicit ~/.local/bin
# (the canonical install location), then any other known place.
if command -v claude >/dev/null 2>&1; then
    record "claude_cli" pass "$(command -v claude)"
elif [ -x "$HOME/.local/bin/claude" ]; then
    record "claude_cli" pass "$HOME/.local/bin/claude (not on PATH)"
else
    record "claude_cli" fail "claude not on PATH and not at ~/.local/bin/claude — OpenClaw + CI dispatcher will fail"
fi

# ─── Check 4: no zombie trader processes ──────────────────────────
if [ -x "$REPO_ROOT/scripts/zombie_check.sh" ]; then
    zombie_out=$("$REPO_ROOT/scripts/zombie_check.sh" 2>&1)
    if [ $? -eq 0 ]; then
        record "zombies" pass "all paper traders under systemd"
    else
        record "zombies" fail "$(echo "$zombie_out" | head -1)"
    fi
else
    record "zombies" skip "zombie_check.sh not present"
fi

# ─── Check 5: runner pool ≥6/8 active ─────────────────────────────
runner_json="$REPO_ROOT/data/runner_health.json"
if [ -f "$runner_json" ] && command -v jq >/dev/null 2>&1; then
    active=$(jq -r '.active_count // 0' "$runner_json")
    total=$(jq -r '.total // 0' "$runner_json")
    if [ "$active" -ge 6 ] && [ "$total" -ge 6 ]; then
        record "runner_pool" pass "${active}/${total} runners active"
    else
        record "runner_pool" fail "${active}/${total} runners active — pool degraded"
    fi
else
    record "runner_pool" skip "runner_health.json not present (timer hasn't fired yet?)"
fi

# ─── Check 6: IBKR gateway reachable ──────────────────────────────
ibkr_json="$REPO_ROOT/data/ibkr_connectivity.json"
if [ -f "$ibkr_json" ] && command -v jq >/dev/null 2>&1; then
    state=$(jq -r '.state // "unknown"' "$ibkr_json")
    if [ "$state" = "GREEN" ]; then
        record "ibkr_gateway" pass "state=$state"
    elif [ "$state" = "YELLOW" ]; then
        # Degraded but not down — count as PASS for boot sanity
        # purposes (operator-visible elsewhere).
        record "ibkr_gateway" pass "state=$state (degraded)"
    else
        record "ibkr_gateway" fail "state=$state"
    fi
else
    record "ibkr_gateway" skip "ibkr_connectivity.json not present"
fi

# ─── Check 7: network reachability (post-boot) ────────────────────
# Surfaces "box came up but is unreachable" — see scripts/network_postboot_probe.sh.
# Required checks: routable IPv4, tailscale online, sshd listening.
net_json="$REPO_ROOT/data/network_postboot.json"
if [ -f "$net_json" ] && command -v jq >/dev/null 2>&1; then
    net_overall=$(jq -r '.overall // "unknown"' "$net_json")
    if [ "$net_overall" = "PASS" ]; then
        record "network_postboot" pass "overall=PASS"
    else
        # Pluck the first failed check for the summary.
        failed=$(jq -r '.checks[] | select(.status=="FAIL") | .name' "$net_json" \
            2>/dev/null | head -3 | tr '\n' ',' | sed 's/,$//')
        record "network_postboot" fail "overall=$net_overall failed=${failed:-unknown}"
    fi
else
    record "network_postboot" skip "network_postboot.json not present (probe hasn't run yet?)"
fi

# ─── Emit JSON + exit ──────────────────────────────────────────────
pass_count="${#checks_passed[@]}"
fail_count="${#checks_failed[@]}"
skip_count="${#checks_skipped[@]}"

pass_json="[$(IFS=,; echo "${checks_passed[*]:-}")]"
fail_json="[$(IFS=,; echo "${checks_failed[*]:-}")]"
skip_json="[$(IFS=,; echo "${checks_skipped[*]:-}")]"

if [ "$fail_count" -eq 0 ]; then
    overall="PASS"
else
    overall="FAIL"
fi

cat > "$OUTPUT" <<EOF
{
  "ts": "$NOW",
  "overall": "$overall",
  "pass_count": $pass_count,
  "fail_count": $fail_count,
  "skip_count": $skip_count,
  "passed": $pass_json,
  "failed": $fail_json,
  "skipped": $skip_json
}
EOF

# Human summary
echo "post-boot-sanity: $overall  ($pass_count pass · $fail_count fail · $skip_count skip)" >&2
if [ "$fail_count" -gt 0 ]; then
    for f in "${checks_failed[@]}"; do echo "  FAIL: $f" >&2; done
    exit 1
fi
exit 0
