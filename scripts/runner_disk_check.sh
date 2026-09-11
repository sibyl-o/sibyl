#!/usr/bin/env bash
# Runner disk/cache utilization probe.
#
# Background: the gmk 16-core box runs 8 self-hosted GH Actions runners
# in parallel; each has its own ~3GB .venv cache, opam switches can hit
# ~5GB each, and uv-${runner}/ tmp caches accumulate untrimmed. Without
# a probe we discover overload as red CI ("No space left on device")
# instead of as a webhook.
#
# ── 2026-09-11 outage: why this file was rewritten ────────────────────
# /home (750GB usable) reached 0 bytes free. The Actions runner then
# crashed writing its own diagnostic log
# ("System.IO.IOException: No space left on device :
#  '/home/sibyl/gh-runner/_diag/Worker_*.log'"), all 8 runners went
# offline, and every PR blocked on required checks.
#
# The probe was NOT silent. `journalctl --user -u runner-health.service`
# shows it fired on schedule:
#     Sep 06 01:00:25 gmk bash[3789417]: ALERT: gmk runner disk /home at 97%
# Two things still let the box hit the wall:
#
#   1. WRONG OFFENDER. The old alert body advised cleaning `_work/`,
#      opam and uv — together ~60-70GB. The actual consumer was 383.3GB
#      of Docker local volumes, 378.9GB (98%) reclaimable, which this
#      probe did not measure or mention at all. Pruning them reclaimed
#      378.9GB and flipped `sibyl-db-1` from unhealthy back to healthy.
#      => this script now measures Docker and names the LARGEST consumer
#         of the offending mount, with the exact reclaim command.
#
#   2. NO RESOLUTION IN THE LAST MILE. Measured accrual is ~4 GB/day
#      (three independent derivations, see runner-health.timer), so the
#      97% -> 100% traverse is only ~5.6 days at the mean and ~3.4 days
#      on the busiest observed CI day. A WEEKLY timer samples that
#      window zero or one times: the 97% alert on Sun Sep 6 was followed
#      by silence until Sun Sep 13, two days after the wall.
#      => the timer is now 6-hourly, with tiered de-duplication here so
#         28x the sampling rate does not mean 28x the messages.
#
# CONTRACT
#   exit 0  — ran clean (whether or not a mount is over threshold; the
#             alert is the side effect, the cleanup stays manual because
#             which consumer to reclaim is a judgement call)
#   exit 1  — the script itself broke, OR an alert fired and could not be
#             DELIVERED. An undelivered alert is indistinguishable from
#             no alert, so it must show red rather than green.
set -uo pipefail

THRESHOLD_PCT="${THRESHOLD_PCT:-80}"
# Tiers above the threshold. Crossing one re-alerts immediately; staying
# inside one is suppressed until the cooldown expires.
ESCALATION_TIERS="${RUNNER_DISK_TIERS:-90 95 98}"
# Re-send a reminder for an unresolved tier at most this often.
COOLDOWN_SEC="${RUNNER_DISK_COOLDOWN_SEC:-86400}"
# Hysteresis: only call it recovered once it drops this far BELOW the
# threshold, so a mount parked at 79-81% cannot flap alert/recover.
RECOVERY_MARGIN_PCT="${RUNNER_DISK_RECOVERY_MARGIN_PCT:-5}"

MOUNTS="${RUNNER_DISK_MOUNTS:-/ /tmp /home}"
read -r -a MOUNT_LIST <<<"$MOUNTS"
HOME_ROOT="${RUNNER_DISK_HOME_ROOT:-/home/sibyl}"
DU_TIMEOUT="${RUNNER_DISK_DU_TIMEOUT:-60}"
DOCKER_TIMEOUT="${RUNNER_DISK_DOCKER_TIMEOUT:-30}"

WEBHOOK_LIB="${RUNNER_DISK_WEBHOOK_LIB:-$(dirname "$0")/lib/telegram_notify.sh}"

# systemd hands us %S/runner-health via StateDirectory=; the fallbacks
# keep a hand-run copy working. An unusable state dir must NOT suppress
# anything — see `remember_tier`.
STATE_DIR="${RUNNER_DISK_STATE_DIR:-${STATE_DIRECTORY:-${XDG_STATE_HOME:-${HOME:-/tmp}/.local/state}/runner-health}}"
STATE_FILE="$STATE_DIR/alert_tiers"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
CONSUMERS="$WORK/consumers"   # name \t mount \t size \t reclaimable \t detail \t reclaim_cmd
: >"$CONSUMERS"
UNMEASURED="$WORK/unmeasured"
: >"$UNMEASURED"

# ── helpers ───────────────────────────────────────────────────────────

# Decimal-unit human size -> bytes. Docker renders sizes with go-units
# HumanSize (decimal kB/MB/GB, always a '.' decimal point) and appends
# " (NN%)" to Reclaimable. Returns "" when the input is not parseable,
# which callers must treat as UNMEASURED rather than as zero.
to_bytes() {
    awk -v s="${1:-}" 'BEGIN {
        sub(/ .*$/, "", s)
        if (match(s, /^[0-9]+(\.[0-9]+)?/) == 0) { print ""; exit }
        num = substr(s, RSTART, RLENGTH) + 0
        unit = substr(s, RSTART + RLENGTH)
        gsub(/[iB]/, "", unit)
        mult = 1
        if (unit == "k" || unit == "K") mult = 1000
        else if (unit == "M") mult = 1000000
        else if (unit == "G") mult = 1000000000
        else if (unit == "T") mult = 1000000000000
        else if (unit == "P") mult = 1000000000000000
        else if (unit != "") { print ""; exit }
        printf "%.0f\n", num * mult
    }'
}

human() {
    awk -v b="${1:-}" 'BEGIN {
        if (b == "" || b !~ /^[0-9]+$/) { print "?"; exit }
        split("B KB MB GB TB PB", u, " ")
        i = 1
        while (b >= 1000 && i < 6) { b /= 1000; i++ }
        if (i == 1) printf "%d %s\n", b, u[i]
        else printf "%.1f %s\n", b, u[i]
    }'
}

# Which mount contains $1? Empty when df cannot answer.
mount_of() {
    df -P "$1" 2>/dev/null | awk 'NR==2 {for (i=6; i<=NF; i++) printf "%s%s", $i, (i<NF ? " " : "\n")}'
}

# A field is NEVER left empty. TAB is an IFS *whitespace* character, so
# `read -r a b c` with IFS=$'\t' collapses a run of tabs into one
# delimiter — an empty "reclaimable" column silently shifts every later
# field left and the reclaim command comes out blank. `-` means "not
# applicable" and is rendered back to "?" / omitted at print time.
NA='-'
add_consumer() {  # name mount size reclaimable detail reclaim_cmd
    local i vals=("$1" "$2" "$3" "$4" "$5" "$6")
    for i in "${!vals[@]}"; do [ -n "${vals[$i]}" ] || vals[$i]="$NA"; done
    printf '%s\t%s\t%s\t%s\t%s\t%s\n' "${vals[@]}" >>"$CONSUMERS"
}

# `du -sb` over a path list, guarded by a timeout. A timeout records the
# consumer as UNMEASURED instead of 0 — ranking it last by silent
# omission is exactly how the 09-11 alert pointed at the wrong thing.
du_bytes() {  # label, paths...
    local label="$1"; shift
    local -a present=()
    local p
    for p in "$@"; do [ -e "$p" ] && present+=("$p"); done
    if [ "${#present[@]}" -eq 0 ]; then echo ""; return; fi
    local out
    if ! out=$(timeout "$DU_TIMEOUT" du -sb --total "${present[@]}" 2>/dev/null); then
        echo "$label" >>"$UNMEASURED"
        echo ""
        return
    fi
    # `--total` prints a trailing "<bytes>\ttotal" row; with a single
    # path GNU du omits it, so fall back to the only row's size.
    printf '%s\n' "$out" | awk '
        {last=$1; if ($2 == "total") t=$1}
        END {print (t != "" ? t : (last != "" ? last : ""))}'
}

# ── report header ─────────────────────────────────────────────────────

echo "═══ Runner disk check — $(date -u +%FT%T) UTC ═══"
echo

df -h "${MOUNT_LIST[@]}" 2>/dev/null
echo

# ── Docker (the 2026-09-11 offender) ──────────────────────────────────
#
# Degrades to a note and ZERO consumers whenever the CLI is missing, the
# socket is unreachable, or the daemon is slow. This section must never
# be able to raise an alert of its own — a probe that pages because it
# could not reach a socket is a probe that gets muted.

echo "--- docker ---"
if command -v docker >/dev/null 2>&1; then
    docker_root=$(timeout "$DOCKER_TIMEOUT" docker info --format '{{.DockerRootDir}}' 2>/dev/null || true)
    [ -n "$docker_root" ] || docker_root="/var/lib/docker"
    docker_mount=$(mount_of "$docker_root")

    if ! docker_df=$(timeout "$DOCKER_TIMEOUT" docker system df \
            --format '{{.Type}}	{{.Size}}	{{.Reclaimable}}	{{.TotalCount}}	{{.Active}}' 2>/dev/null); then
        docker_df=""
    fi

    if [ -z "$docker_df" ] || [ -z "$docker_mount" ]; then
        echo "  (docker unreachable — not counted)"
        echo "docker" >>"$UNMEASURED"
    else
        printf '%s\n' "$docker_df" | sed 's/^/  /'

        # Dangling ANONYMOUS volumes only. Both filters are load-bearing:
        # `dangling=true` excludes anything a container references, and
        # `label=com.docker.volume.anonymous` excludes every NAMED volume
        # — which is what keeps the production database volume
        # (`sibyl_sibyl-pgdata`, a named compose volume) out of the
        # reclaim command this alert prints. `docker volume prune` with
        # `--all`, or a bare `prune` on Docker < 23, would take it.
        anon_reclaim="docker volume ls -q --filter dangling=true --filter label=com.docker.volume.anonymous | xargs -r docker volume rm"
        anon_count=$(timeout "$DOCKER_TIMEOUT" docker volume ls -q \
            --filter dangling=true --filter label=com.docker.volume.anonymous 2>/dev/null | grep -c . || true)
        [ -n "$anon_count" ] || anon_count=0
        echo "  dangling anonymous volumes: ${anon_count}"

        while IFS=$'\t' read -r dtype dsize drecl dcount _dactive; do
            [ -n "${dtype:-}" ] || continue
            sz=$(to_bytes "$dsize")
            rc=$(to_bytes "$drecl")
            # An unparseable size must be declared, never silently ranked
            # last — that is the 09-11 failure mode in miniature.
            if [ -z "$sz" ]; then
                case "$dtype" in
                    "Local Volumes"|Images|"Build Cache")
                        echo "docker ${dtype} (unparseable size '${dsize}')" >>"$UNMEASURED" ;;
                esac
                continue
            fi
            case "$dtype" in
                "Local Volumes")
                    add_consumer "docker volumes" "$docker_mount" "$sz" "$rc" \
                        "${dcount} volume(s), ${anon_count} dangling anonymous" "$anon_reclaim"
                    ;;
                Images)
                    add_consumer "docker images" "$docker_mount" "$sz" "$rc" \
                        "${dcount} image(s)" "docker image prune --all --force"
                    ;;
                "Build Cache")
                    add_consumer "docker build cache" "$docker_mount" "$sz" "$rc" \
                        "${dcount} record(s)" "docker builder prune --force"
                    ;;
            esac
        done <<<"$docker_df"
    fi
else
    echo "  (docker CLI not present — not counted)"
fi
echo

# ── runner-local consumers ────────────────────────────────────────────

echo "--- per-runner opam switches ---"
du -sh "$HOME_ROOT"/.opam-*/ 2>/dev/null | sort -h | tail -10 || echo "  (none)"
echo

echo "--- per-runner uv caches ---"
du -sh "$HOME_ROOT"/.cache/uv-*/ 2>/dev/null | sort -h | tail -10 || echo "  (none)"
echo

home_mount=$(mount_of "$HOME_ROOT")
if [ -n "$home_mount" ]; then
    b=$(du_bytes "runner _work" "$HOME_ROOT"/gh-runner*/_work)
    [ -n "$b" ] && add_consumer "runner _work" "$home_mount" "$b" "" \
        "runner work roots" "systemctl --user start runner-work-cleanup"

    b=$(du_bytes "opam switches" "$HOME_ROOT"/.opam-* "$HOME_ROOT"/opam-tmp-*)
    [ -n "$b" ] && add_consumer "opam switches" "$home_mount" "$b" "" \
        "per-runner OPAMROOT + scratch" "rm -rf ${HOME_ROOT}/opam-tmp-*/*"

    b=$(du_bytes "uv caches" "$HOME_ROOT"/.cache/uv-*)
    [ -n "$b" ] && add_consumer "uv caches" "$home_mount" "$b" "" \
        "per-runner UV_CACHE_DIR" "for c in ${HOME_ROOT}/.cache/uv-*; do UV_CACHE_DIR=\$c uv cache prune; done"
fi

echo "--- ranked consumers (by measured size) ---"
if [ -s "$CONSUMERS" ]; then
    sort -t$'\t' -k3,3nr "$CONSUMERS" | while IFS= read -r row; do
        printf '  %-20s %-10s %10s  (reclaimable %s)  %s\n' \
            "$(printf '%s' "$row" | cut -f1)" "$(printf '%s' "$row" | cut -f2)" \
            "$(human "$(printf '%s' "$row" | cut -f3)")" \
            "$(human "$(printf '%s' "$row" | cut -f4)")" \
            "$(printf '%s' "$row" | cut -f5)"
    done
else
    echo "  (none measured)"
fi
if [ -s "$UNMEASURED" ]; then
    echo "  UNMEASURED: $(sort -u "$UNMEASURED" | paste -sd, -)"
fi
echo

# ── alert state (tiered de-duplication) ───────────────────────────────

tier_of() {  # pct -> 0 | THRESHOLD_PCT | the highest crossed escalation tier
    local pct="$1" t best
    [ "$pct" -ge "$THRESHOLD_PCT" ] || { echo 0; return; }
    best="$THRESHOLD_PCT"
    # shellcheck disable=SC2086  # deliberate word split of a space-separated list
    for t in $ESCALATION_TIERS; do
        if [ "$pct" -ge "$t" ] && [ "$t" -gt "$best" ]; then best="$t"; fi
    done
    echo "$best"
}

state_usable=1
if ! mkdir -p "$STATE_DIR" 2>/dev/null || ! touch "$STATE_FILE" 2>/dev/null; then
    state_usable=0
fi

last_field() {  # mount field-index -> value (0 when unknown)
    [ "$state_usable" = 1 ] || { echo 0; return; }
    awk -v m="$1" -v f="$2" '$1 == m {v=$f} END {print (v == "" ? 0 : v)}' "$STATE_FILE" 2>/dev/null || echo 0
}

remember_tier() {  # mount tier ts
    [ "$state_usable" = 1 ] || return 0
    local tmp="$WORK/state.new"
    awk -v m="$1" '$1 != m' "$STATE_FILE" >"$tmp" 2>/dev/null || : >"$tmp"
    printf '%s %s %s\n' "$1" "$2" "$3" >>"$tmp"
    mv -f "$tmp" "$STATE_FILE" 2>/dev/null || true
}

deliver() {  # subject body -> 0 delivered, 1 not
    local subject="$1" body="$2"
    echo "ALERT: $subject"
    printf '%s\n' "$body" | sed 's/^/  | /'
    if [ -r "$WEBHOOK_LIB" ]; then
        # shellcheck disable=SC1090
        SIBYL_TELEGRAM_FAST=1 source "$WEBHOOK_LIB"
        telegram_notify "$subject" "$body"
        return $?
    fi
    # No library on this host: nothing was delivered. Say so.
    return 1
}

# ── evaluate every monitored mount ────────────────────────────────────

alerted=0
undelivered=0
now=$(date -u +%s)

while IFS= read -r line; do
    [ -n "$line" ] || continue
    pct=$(printf '%s\n' "$line" | awk '{print $5}' | tr -d '%')
    used=$(printf '%s\n' "$line" | awk '{print $3}')
    avail=$(printf '%s\n' "$line" | awk '{print $4}')
    mount=$(printf '%s\n' "$line" | awk '{for (i=6; i<=NF; i++) printf "%s%s", $i, (i<NF ? " " : "")}')
    [ -n "$pct" ] && [ -n "$mount" ] || continue
    [ "$pct" -eq "$pct" ] 2>/dev/null || continue

    tier=$(tier_of "$pct")
    prev=$(last_field "$mount" 2)
    prev_ts=$(last_field "$mount" 3)

    if [ "$tier" -eq 0 ]; then
        if [ "$prev" -gt 0 ] && [ "$pct" -le $((THRESHOLD_PCT - RECOVERY_MARGIN_PCT)) ]; then
            deliver "gmk runner disk ${mount} recovered (${pct}%)" \
                "Mount ${mount} is back to ${pct}% ($(human "$avail") free). Previous alert tier was ${prev}%." \
                || undelivered=$((undelivered + 1))
            remember_tier "$mount" 0 "$now"
        fi
        continue
    fi

    # Escalation re-alerts at once; a steady tier waits out the cooldown.
    if [ "$state_usable" = 1 ] && [ "$tier" -le "$prev" ] && [ $((now - prev_ts)) -lt "$COOLDOWN_SEC" ]; then
        echo "SUPPRESSED: ${mount} at ${pct}% (tier ${tier}, last notified $(( (now - prev_ts) / 3600 ))h ago)"
        continue
    fi

    # Rank this mount's consumers. Only consumers ON THIS MOUNT — telling
    # the operator to prune Docker because /tmp is full is the same class
    # of error as the 09-11 advice.
    ranked=$(awk -F'\t' -v m="$mount" -v na="$NA" '$2 == m && $3 != na' "$CONSUMERS" \
        | sort -t$'\t' -k3,3nr)

    subject="gmk runner disk ${mount} at ${pct}%"
    body="Mount ${mount} at ${pct}% — $(human "$avail") free of $(human "$((used + avail))")."
    if [ -n "$ranked" ]; then
        top=$(printf '%s\n' "$ranked" | head -1)
        t_name=$(printf '%s' "$top" | cut -f1)
        t_size=$(printf '%s' "$top" | cut -f3)
        t_recl=$(printf '%s' "$top" | cut -f4)
        t_detail=$(printf '%s' "$top" | cut -f5)
        t_cmd=$(printf '%s' "$top" | cut -f6)
        body="${body}"$'\n'"Largest consumer: ${t_name} — $(human "$t_size")"
        [ "$t_recl" != "$NA" ] && body="${body} ($(human "$t_recl") reclaimable)"
        body="${body} [${t_detail}]"
        body="${body}"$'\n'"Reclaim: ${t_cmd}"
        rest=$(printf '%s\n' "$ranked" | tail -n +2 | while IFS= read -r row; do
            n=$(printf '%s' "$row" | cut -f1)
            s=$(printf '%s' "$row" | cut -f3)
            c=$(printf '%s' "$row" | cut -f6)
            printf '  %s %s — %s\n' "$n" "$(human "$s")" "$c"
        done)
        [ -n "$rest" ] && body="${body}"$'\n'"Next:"$'\n'"${rest}"
    else
        body="${body}"$'\n'"No consumer measured on this mount — investigate by hand (du -sh /*)."
    fi
    if [ -s "$UNMEASURED" ]; then
        body="${body}"$'\n'"UNMEASURED (excluded from the ranking): $(sort -u "$UNMEASURED" | paste -sd, -)"
    fi

    deliver "$subject" "$body" || undelivered=$((undelivered + 1))
    remember_tier "$mount" "$tier" "$now"
    alerted=$((alerted + 1))
done < <(df -B1 -P "${MOUNT_LIST[@]}" 2>/dev/null | tail -n +2)

if [ "$state_usable" != 1 ]; then
    echo "NOTE: state dir ${STATE_DIR} unwritable — de-duplication disabled (alerting on every run)"
fi

if [ "$alerted" -gt 0 ]; then
    echo "RESULT: $alerted fs(s) over threshold"
else
    echo "RESULT: all monitored filesystems healthy"
fi

if [ "$undelivered" -gt 0 ]; then
    echo "ERROR: $undelivered alert(s) could not be delivered" >&2
    exit 1
fi

exit 0
