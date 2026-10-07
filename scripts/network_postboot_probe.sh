#!/usr/bin/env bash
# Post-boot network reachability probe.
#
# Runs once after boot (via sibyl-network-postboot.service, ordered after
# network-online.target + tailscaled.service). Writes data/network_postboot.json
# with PASS/FAIL per check. Consumed by scripts/post_boot_sanity.sh so the
# /api/portal/health endpoint surfaces "box came up but is unreachable."
#
# Why this exists: the 2026-05-13 postmortem cascade started with an
# unattended-upgrades reboot. The box came back, but several layers were
# silently broken. There was no single probe asserting "the box is fully
# reachable from the LAN AND from Tailscale AND sshd is bound." This script
# is that probe.
#
# Checks:
#   1. Routable IPv4 toward 1.1.1.1 (LAN gateway is functional).
#   2. Tailscale daemon online (tailscale status reports Self.Online=true).
#   3. sshd listening on :22 (so the operator can actually SSH in).
#   4. Optional: external HTTP reachability (curl -fsS https://api.kalshi.com)
#      — flagged as warning-only since brief upstream blips shouldn't FAIL boot.
#
# Exit 0 if all REQUIRED checks pass (1, 2, 3). Exit 1 if any fail.
# Check 4 is logged but never fails the script.

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUTPUT_DIR="${SIBYL_DATA_DIR:-$REPO_ROOT/data}"
mkdir -p "$OUTPUT_DIR" 2>/dev/null
OUTPUT="$OUTPUT_DIR/network_postboot.json"
NOW=$(date -u +%FT%TZ)

# ─── Helpers ─────────────────────────────────────────────────────────
results_json=""
overall="PASS"

# Every check that MUST report before a verdict means anything. `overall`
# defaults to PASS and only `append_result` with status=FAIL flips it, so a
# check block that dies part-way (missing binary, unhandled failure — this
# script runs `set -uo pipefail` WITHOUT -e, deliberately) contributes nothing
# and the probe would report the network healthy. A broken instrument reading as
# a clean result is the failure the roster guard at the bottom removes.
EXPECTED_CHECKS="routable_ipv4 tailscale sshd_listen external_https"
seen_checks=""

# The roster must never be silently emptied — a ratchet that can be disabled by
# blanking its own list is not a ratchet. `set -u` catches UNSET, not empty.
if [ -z "$EXPECTED_CHECKS" ]; then
    echo "network-postboot: EXPECTED_CHECKS is empty — the completeness guard is inert" >&2
    exit 1
fi

instrument_error=""

append_result() {
    local name="$1" status="$2" detail="$3"
    local entry
    entry=$(printf '{"name":"%s","status":"%s","detail":"%s"}' \
        "$name" "$status" "${detail//\"/\\\"}")
    if [ -z "$results_json" ]; then
        results_json="$entry"
    else
        results_json="$results_json,$entry"
    fi
    if [ "$status" = "FAIL" ]; then overall="FAIL"; fi
    # LAST, deliberately. Marking at the top would certify only that
    # append_result was CALLED — with no `set -e`, a failure while building the
    # entry above would leave the check "seen" but unrecorded.
    seen_checks="$seen_checks $name"
}

# ─── Check 1: routable IPv4 ──────────────────────────────────────────
# `ip route get` returns the route the kernel would use to reach the
# destination — fast, no packets sent. If the wired interface has no
# default route, this exits non-zero.
if route_out=$(ip route get 1.1.1.1 2>&1); then
    iface=$(echo "$route_out" | grep -oP 'dev \K\S+' | head -1)
    src=$(echo "$route_out" | grep -oP 'src \K\S+' | head -1)
    append_result "routable_ipv4" "PASS" "via $iface src $src"
else
    append_result "routable_ipv4" "FAIL" "$(echo "$route_out" | head -1)"
fi

# ─── Check 2: tailscale online (boot-race tolerant) ──────────────────
# `Self.Online` is the canonical flag. At BOOT this probe runs After=
# tailscaled.service, but the daemon being STARTED != tailscale being
# CONNECTED — Self.Online flips true a few seconds later. A single check
# would write a FAIL snapshot that then STICKS until the next probe run
# (the 2026-06-04 stale-snapshot bug: post-boot-sanity read a 3-day-old
# FAIL even though tailscale was up). So poll briefly for online before
# recording. Override the wait with SIBYL_NETPROBE_TS_WAIT_S.
ts_online() {
    local j ip
    j=$(tailscale status --json 2>&1) || { echo "ERR $j"; return 2; }
    if command -v jq >/dev/null 2>&1; then
        ip=$(echo "$j" | jq -r '.Self.TailscaleIPs[0] // "none"')
        [ "$(echo "$j" | jq -r '.Self.Online // false')" = "true" ] && { echo "$ip"; return 0; }
    else
        # Drained, never `| grep -q` (#2492): a large status JSON must not read "offline".
        printf '%s\n' "$j" | grep '"Online":true' >/dev/null && { echo "substring"; return 0; }
    fi
    echo "${ip:-?}"
    return 1
}
if command -v tailscale >/dev/null 2>&1; then
    _ts_deadline=$(( $(date +%s) + ${SIBYL_NETPROBE_TS_WAIT_S:-90} ))
    _ts_rc=0
    while :; do
        _ts_out=$(ts_online); _ts_rc=$?
        if [ "$_ts_rc" -eq 0 ]; then
            append_result "tailscale" "PASS" "online ip=$_ts_out"
            break
        fi
        if [ "$(date +%s)" -ge "$_ts_deadline" ]; then
            # rc 1 = genuinely not online (a FINDING). rc 2+ = the `tailscale
            # status` QUERY itself failed, i.e. the instrument broke — that is
            # not a finding and must not render as a blessed detection. Both
            # were folded into FAIL -> exit 42 until 2026-08-26, so a broken
            # tailscale CLI reported as a successful detection.
            #
            # The distinction is only drawn at the DEADLINE, not on the first
            # failure: at boot `tailscaled` may legitimately not be up yet, and
            # a transient rc 2 in that window is expected, not a crash.
            if [ "$_ts_rc" -ge 2 ]; then
                # The QUERY broke — not a finding. Flag it and fall through to
                # the single finalisation path below, so every instrument
                # failure produces the same artifact and the same exit code.
                # Exiting here left NO artifact while the roster path left a
                # misleading one; consumers could not write one correct rule.
                instrument_error="tailscale_query_rc=$_ts_rc"
                break
            fi
            append_result "tailscale" "FAIL" "not online after ${SIBYL_NETPROBE_TS_WAIT_S:-90}s ($_ts_out)"
            break
        fi
        sleep 5
    done
else
    # No tailscale binary at all — production gmk should have it.
    append_result "tailscale" "FAIL" "tailscale binary not installed"
fi

# ─── Check 3: sshd listening on :22 ──────────────────────────────────
# ss is in iproute2 — present on every modern Debian.
if ss_out=$(ss -tln 2>&1); then
    if echo "$ss_out" | awk '$1 == "LISTEN" {print $4}' | grep -qE '(^|:)22$'; then
        append_result "sshd_listen" "PASS" "sshd bound on :22"
    else
        append_result "sshd_listen" "FAIL" "no LISTEN on :22"
    fi
else
    append_result "sshd_listen" "FAIL" "ss failed: $(echo "$ss_out" | head -1)"
fi

# ─── Check 4 (warning-only): external HTTPS reachable ────────────────
# We don't FAIL boot for this — Kalshi could be down. But it's worth
# recording.
if curl -fsS -m 5 -o /dev/null https://api.kalshi.com/trade-api/v2/exchange/status 2>/dev/null; then
    append_result "external_https" "PASS" "kalshi reachable"
else
    append_result "external_https" "WARN" "kalshi unreachable (warning only)"
fi

# ─── Completeness FIRST, then the artifact ────────────────────────────
# Ordering is the correctness argument. This guard used to run AFTER the write
# and after the verdict echo, so on the one run it exists for the probe wrote
# `"overall": "PASS"` to disk, logged PASS, and only then said INCOMPLETE and
# exited 1. The unit failed correctly while the artifact lied — and
# post_boot_sanity.sh reads the artifact. Panel review, 6/7 legs.
#
# A verdict only means something if every check ran. If one never reported we
# cannot say PASS (we did not look) and cannot say FAIL (we found nothing); the
# instrument is INCOMPLETE, which is exit 1 = broke. Never 0, never 42.
_missing=""
for _want in $EXPECTED_CHECKS; do
    case " $seen_checks " in
        *" $_want "*) ;;
        *) _missing="$_missing$_want " ;;
    esac
done

write_artifact() {
    cat > "$OUTPUT" <<EOF
{
  "ts": "$NOW",
  "overall": "$1",
  "incomplete_reason": "$2",
  "checks": [$results_json]
}
EOF
}

if [ -n "$_missing" ] || [ -n "$instrument_error" ]; then
    _reason=""
    [ -n "$_missing" ] && _reason="checks_never_reported=${_missing% }"
    [ -n "$instrument_error" ] && _reason="${_reason:+$_reason }$instrument_error"
    # Stamp the artifact INCOMPLETE rather than leaving a verdict on disk, and
    # rather than leaving no file at all (which lets a STALE file from an
    # earlier boot read as current). Same path for a missing check and for a
    # broken instrument, so a consumer can write one correct rule.
    write_artifact "INCOMPLETE" "$_reason"
    echo "network-postboot: INCOMPLETE — $_reason" >&2
    echo "network-postboot: refusing to report a verdict from a partial run" >&2
    exit 1
fi

write_artifact "$overall" ""
echo "network-postboot: $overall  ($OUTPUT)" >&2

# 42 = probe ran and DETECTED a problem. 1 is left to mean "the script broke"
# (bash under `set -u` dies with 1), which the old `SuccessExitStatus=0 1` was
# blessing — so a crashed probe reported success on the boot path.
[ "$overall" = "PASS" ] && exit 0 || exit 42
