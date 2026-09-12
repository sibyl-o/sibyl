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
# and that it claimed the page had gone out:
#     Sep 06 01:00:38 gmk bash[3789417]: RESULT: 1 fs(s) over threshold (webhook fired)
# Three things still let the box hit the wall:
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
#      97% -> 100% traverse is only ~5.4 days at the mean and ~3.4 days
#      on the busiest observed CI day. A WEEKLY timer samples that
#      window zero or one times: the 97% alert on Sun Sep 6 was followed
#      by silence until Sun Sep 13, two days after the wall.
#      => the timer is now 6-hourly, with tiered de-duplication here so
#         28x the sampling rate does not mean 28x the messages.
#
#   3. THE PROBE ASSERTED A DELIVERY IT HAD DISCARDED THE RESULT OF.
#      The pre-change script sent with
#          telegram_notify "$subject" "$body" >/dev/null 2>&1 || true
#      — stdout, stderr and the exit status all thrown away — and then
#      printed "RESULT: 1 fs(s) over threshold (webhook fired)". That
#      parenthesis was not a measurement; it was printed whether or not
#      anything reached anyone, so the one line an operator would read as
#      proof of a page proved nothing. Every claim this file prints about
#      delivery is now a count of what `deliver()` actually returned.
#
# CONTRACT — exactly three exit-1 conditions, all of them implemented;
# everything else is exit 0.
#   exit 0  — measured at least one filesystem and reported truthfully
#             what became of every message. Being OVER threshold is still
#             exit 0: the alert is the side effect, and the cleanup stays
#             manual because which consumer to reclaim is a judgement call.
#   exit 1  — (a) no writable scratch directory, so nothing can be
#                 measured at all;
#             (b) `df` yielded no usable filesystem line, so the probe is
#                 blind — reporting "all monitored filesystems healthy"
#                 in that state would be worse than failing;
#             (c) an alert fired and a CONFIGURED notification channel
#                 FAILED to deliver it. A broken channel is actionable and
#                 self-clearing, so red is the right state for it.
#
# Deliberately NOT exit 1 — an alert fired and NO channel is configured on
# this host. That is a legitimate host state, and one the next run cannot
# fix: gmk carries no TELEGRAM_* name in /etc/sibyl/env at all (measured
# 2026-09-11, names only:
#     grep -oE '^SIBYL_TELEGRAM[A-Z_]*=|^TELEGRAM[A-Z_]*=' /etc/sibyl/env
# is empty; the token the box does deliver with comes from
# ~/.openclaw/openclaw.json). A condition that can never clear would pin
# the unit red on every alerting run forever, and a permanently red probe
# is a muted probe — the exact failure this whole file exists to undo.
# It is LOUD instead, every single run: the `ALERT:` block, a
# `NOT DELIVERED:` line on stderr that names WHICH of the two failures it
# was, and a RESULT line that counts deliveries rather than asserting
# them. Nothing is recorded in the de-duplication state, so the shout
# repeats at every tick instead of decaying into silence.
#
# Also deliberately not exit 1: an unreachable Docker socket, a du that
# times out, an unwritable state dir. Those degrade the report without
# blinding it, and paging because a socket was busy is how a probe gets
# muted.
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

state_usable=1
if ! mkdir -p "$STATE_DIR" 2>/dev/null || ! touch "$STATE_FILE" 2>/dev/null; then
    state_usable=0
fi

# SCRATCH. `mktemp -d` lands in $TMPDIR (default /tmp), and under this
# unit's OWN sandbox — ProtectSystem=strict + ReadOnlyPaths=/ — /tmp is
# read-only. Measured on gmk with a transient unit carrying exactly those
# properties:
#     mktemp: failed to create directory via template
#             '/tmp/tmp.XXXXXXXXXX': Read-only file system
# The old script survived that sandbox because it wrote nothing at all.
# With WORK empty, CONSUMERS would become "/consumers" — every append
# fails, the ranking is empty, EVERY alert degrades to "no consumer
# measured", and remember_tier's "$WORK/state.new" fails so tier state
# never persists and the 6-hourly timer pages on every run. That is both
# halves of this rewrite dead, silently.
#
# So take the scratch from StateDirectory=, which systemd DOES provision
# read-write inside the namespace (also making remember_tier's tmp+mv
# same-filesystem, hence atomic). Fall back to $TMPDIR only for a
# hand-run copy, and if NEITHER is writable exit 1 — a probe that cannot
# measure must be red, not a green "all filesystems healthy".
# Gated on the DIRECTORY being writable, not on `state_usable`. Those are
# two different facts: one stale root-owned `alert_tiers` (a single sudo'd
# hand-run) makes `touch` fail while the directory is still a perfectly
# good mktemp parent — and conflating them would send the probe to a
# read-only $TMPDIR and then out through exit 1.
WORK=""
if [ -w "$STATE_DIR" ]; then
    WORK=$(mktemp -d "${STATE_DIR}/run.XXXXXXXX" 2>/dev/null) || WORK=""
fi
[ -n "$WORK" ] || WORK=$(mktemp -d 2>/dev/null) || WORK=""
if [ -z "$WORK" ]; then
    echo "ERROR: no writable scratch directory (tried ${STATE_DIR} and \$TMPDIR);" \
         "the probe cannot measure anything" >&2
    exit 1
fi
# TERM and INT as well as EXIT. `TimeoutStartSec=420` delivers SIGTERM,
# and bash runs the EXIT trap only for signals it traps — so without this
# every timed-out run would leave a `run.*` directory behind. Scratch used
# to live in /tmp, which systemd-tmpfiles eventually collected; it now
# lives in StateDirectory, which nothing collects. A probe whose whole
# subject is unbounded accumulation must not accumulate.
#
# The signal handlers EXIT; they do not just clean up. Bash runs a trap
# handler and then RESUMES the interrupted script, so `trap 'rm -rf
# "$WORK"' TERM` on its own deletes the scratch and lets the probe keep
# running on top of the hole until systemd's SIGKILL — measured:
#     $ trap 'rm -rf "$WORK"' EXIT TERM INT; sleep 3; echo …
#     RESUMED AFTER SIGNAL — script did not exit; work exists? NO
# With $CONSUMERS gone, any alert composed after that point reads
# "No consumer measured on this mount", which is false. 128+signo is the
# conventional status and is what the shell would have reported had the
# signal been fatal. The EXIT trap still covers the normal path.
trap 'rm -rf "$WORK"' EXIT
trap 'rm -rf "$WORK"; exit 143' TERM
trap 'rm -rf "$WORK"; exit 130' INT
# And sweep whatever a SIGKILL or a power loss left behind, which no trap
# can cover.
find "$STATE_DIR" -maxdepth 1 -name 'run.*' -type d -mmin +1440 \
    -exec rm -rf {} + 2>/dev/null || true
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
    # No guessed default. An earlier draft fell back to /var/lib/docker
    # when `docker info` failed — but gmk's data-root is /home/docker, so
    # the guess would attribute 383 GB of volumes to the WRONG mount:
    # either exonerating /home or blaming /var. Not knowing where Docker
    # lives is UNMEASURED, not an assumption.
    docker_root=$(timeout "$DOCKER_TIMEOUT" docker info --format '{{.DockerRootDir}}' 2>/dev/null || true)
    docker_mount=""
    [ -n "$docker_root" ] && docker_mount=$(mount_of "$docker_root")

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
        # A FAILED listing reports "?", never "0". "0 dangling anonymous"
        # printed beside "378.9 GB reclaimable" is a contradiction the
        # operator would have to resolve at 3am, and "0" is the reading
        # that argues against the correct action.
        if anon_list=$(timeout "$DOCKER_TIMEOUT" docker volume ls -q \
                --filter dangling=true --filter label=com.docker.volume.anonymous 2>/dev/null); then
            anon_count=$(printf '%s' "$anon_list" | grep -c . || true)
            [ -n "$anon_count" ] || anon_count=0
        else
            anon_count="?"
            echo "docker dangling-volume count (listing failed)" >>"$UNMEASURED"
        fi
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

# The state file is TAB-delimited, not space-delimited: a mount point may
# legally contain a space (`/mnt/my disk`), and a space-delimited key
# would never round-trip — `$1 == m` could not match, so de-duplication
# would be permanently off for exactly that mount while the file filled
# with unparseable rows.
last_field() {  # mount field-index -> value (0 when unknown)
    [ "$state_usable" = 1 ] || { echo 0; return; }
    awk -F'\t' -v m="$1" -v f="$2" '$1 == m {v=$f} END {print (v == "" ? 0 : v)}' \
        "$STATE_FILE" 2>/dev/null || echo 0
}

remember_tier() {  # mount tier ts
    [ "$state_usable" = 1 ] || return 0
    # The temp file goes NEXT TO the state file, not in $WORK. On the
    # hand-run path $WORK can land in a tmpfs $TMPDIR, and `mv` across
    # devices is not atomic — it fails outright here, swallowed by
    # `|| true`, silently disabling de-duplication. Same directory means
    # the rename is always atomic, which is what the scratch comment
    # above claims.
    local tmp
    tmp=$(mktemp "${STATE_FILE}.new.XXXXXX" 2>/dev/null) || return 0
    awk -F'\t' -v m="$1" '$1 != m' "$STATE_FILE" >"$tmp" 2>/dev/null || : >"$tmp"
    printf '%s\t%s\t%s\n' "$1" "$2" "$3" >>"$tmp"
    mv -f "$tmp" "$STATE_FILE" 2>/dev/null || rm -f "$tmp"
}

# subject body -> 0 delivered | 1 configured channel, send FAILED
#                 | 3 no channel configured, nothing attempted
# The caller MUST keep 1 and 3 apart; see the CONTRACT note at the top.
# Set beside every `return 3` so note_delivery can say WHICH of the three
# nothing-was-attempted states happened. Only the notifier's own rc 3
# establishes anything about configuration; the other two are this
# probe's own machinery being broken, and reporting them as "no channel
# is configured" tells an operator with a working token to go set one.
deliver_reason=""

deliver() {
    local subject="$1" body="$2"
    echo "ALERT: $subject"
    printf '%s\n' "$body" | sed 's/^/  | /'
    # No delivery library on this host at all: nothing is configured and
    # nothing was attempted, which is the 3 case, not the 1 case. Calling
    # it a send failure would put a dev box into permanent red.
    if [ ! -r "$WEBHOOK_LIB" ]; then
        deliver_reason="the delivery library ${WEBHOOK_LIB} is not readable, so nothing was attempted"
        return 3
    fi
    # shellcheck disable=SC1090
    source "$WEBHOOK_LIB"
    if ! command -v telegram_notify >/dev/null 2>&1; then
        deliver_reason="${WEBHOOK_LIB} defines no telegram_notify, so nothing was attempted"
        return 3
    fi
    deliver_reason="NO notification channel is configured on this host"
    # SIBYL_TELEGRAM_FAST belongs on the CALL, not on `source`. Bash drops
    # an assignment prefix when the sourced file returns — measured
    # 2026-09-11: `FOO=1 source ./lib.sh; echo "${FOO:-unset}"` prints
    # `unset` — so the previous `SIBYL_TELEGRAM_FAST=1 source "$WEBHOOK_LIB"`
    # set nothing telegram_notify could read at call time, and every disk
    # alert went down the OpenClaw gateway path (a 1.6 GB Node spawn,
    # ~28 s of CPU) that the flag exists to skip.
    #
    # `< /dev/null`: deliver() is called from inside a `while read`
    # loop whose stdin is the df stream. Anything in the delivery path
    # that read stdin would eat mount lines, and the remaining mounts
    # would never be evaluated — invisibly, since the webhook is
    # stubbed in tests.
    SIBYL_TELEGRAM_FAST=1 telegram_notify "$subject" "$body" </dev/null
    return $?
}

# Journal exactly one line per message handed to deliver(), naming what
# became of it. No line here asserts anything deliver() did not return —
# that is the whole point of the section, and the reason "(webhook fired)"
# is gone. stderr for the two failures so they carry the journal's error
# priority; the operator's one working channel on this host is the
# journal, so the journal must not be tactful about it.
note_delivery() {  # rc kind mount
    case "$1" in
        0)
            echo "DELIVERED: ${2} for ${3} was accepted by the notification channel"
            delivered=$((delivered + 1))
            ;;
        3)
            # The reason is quoted from deliver(), not assumed here. An
            # unreadable library is not evidence about the host's channels.
            echo "NOT DELIVERED: ${2} for ${3} reached no one — ${deliver_reason}." \
                 "It exists only in this journal." >&2
            unconfigured=$((unconfigured + 1))
            ;;
        *)
            echo "NOT DELIVERED: ${2} for ${3} reached no one — the notification channel IS" \
                 "configured and the send FAILED (rc=${1}). It exists only in this journal." >&2
            undeliverable=$((undeliverable + 1))
            ;;
    esac
}

# ── evaluate every monitored mount ────────────────────────────────────

alerted=0
suppressed=0      # over threshold, but inside the de-duplication cooldown
over=0            # over threshold this run, whether or not it was paged
delivered=0       # messages a channel accepted
undeliverable=0   # a channel was configured and the send failed  -> exit 1
unconfigured=0    # no channel on this host, nothing attempted    -> exit 0
evaluated=0
monitored=${#MOUNT_LIST[@]}   # how many mounts we were ASKED to measure
now=$(date -u +%s)

while IFS= read -r line; do
    [ -n "$line" ] || continue
    pct=$(printf '%s\n' "$line" | awk '{print $5}' | tr -d '%')
    used=$(printf '%s\n' "$line" | awk '{print $3}')
    avail=$(printf '%s\n' "$line" | awk '{print $4}')
    mount=$(printf '%s\n' "$line" | awk '{for (i=6; i<=NF; i++) printf "%s%s", $i, (i<NF ? " " : "")}')
    [ -n "$pct" ] && [ -n "$mount" ] || continue
    [ "$pct" -eq "$pct" ] 2>/dev/null || continue
    evaluated=$((evaluated + 1))

    tier=$(tier_of "$pct")
    prev=$(last_field "$mount" 2)
    prev_ts=$(last_field "$mount" 3)

    if [ "$tier" -eq 0 ]; then
        if [ "$prev" -gt 0 ] && [ "$pct" -le $((THRESHOLD_PCT - RECOVERY_MARGIN_PCT)) ]; then
            # Recovery records tier 0 REGARDLESS of delivery, and that
            # asymmetry with the alert path is deliberate. Recording an
            # alert ARMS suppression, so doing it on an undelivered
            # message buys silence nobody asked for. Recording a recovery
            # RE-ARMS paging. If a recovery notice fails to send and the
            # tier stayed >0, a mount that refills inside the cooldown
            # would be suppressed as "already notified" — a genuinely new
            # incident, unpaged. Each branch records in the direction that
            # errs toward alerting.
            deliver "gmk runner disk ${mount} recovered (${pct}%)" \
                "Mount ${mount} is back to ${pct}% ($(human "$avail") free). Previous alert tier was ${prev}%."
            note_delivery "$?" "recovery" "$mount"
            remember_tier "$mount" 0 "$now"
        fi
        continue
    fi

    # Counted BEFORE the suppression branch: whether this mount gets a
    # message and whether it is over threshold are two different facts,
    # and the headline may only ever report the second one as health.
    over=$((over + 1))

    # Escalation re-alerts at once; a steady tier waits out the cooldown.
    if [ "$state_usable" = 1 ] && [ "$tier" -le "$prev" ] && [ $((now - prev_ts)) -lt "$COOLDOWN_SEC" ]; then
        echo "SUPPRESSED: ${mount} at ${pct}% (tier ${tier}, last notified $(( (now - prev_ts) / 3600 ))h ago)"
        suppressed=$((suppressed + 1))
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
        # "measured", not "actual". The probe walks Docker, _work, opam
        # and uv; models/, data/lob and the _diag logs are on /home too
        # and are NOT measured. Claiming the largest ACTUAL consumer would
        # be false the day one of those blows up — and an over-claiming
        # alert is what this whole change exists to stop.
        body="${body}"$'\n'"Largest measured consumer: ${t_name} — $(human "$t_size")"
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

    # Record the tier ONLY once the alert is actually out. Recording it
    # regardless would spend the de-duplication budget on a message nobody
    # received: red for one run, then `tier <= prev` inside the cooldown
    # suppresses every retry and the unit goes green for 24 h with the
    # disk still filling. Telegram being down is CORRELATED with the box
    # being in trouble, so this is not a hypothetical ordering.
    deliver "$subject" "$body"
    rc=$?
    note_delivery "$rc" "alert" "$mount"
    if [ "$rc" -eq 0 ]; then
        remember_tier "$mount" "$tier" "$now"
    fi
    alerted=$((alerted + 1))
done < <(df -B1 -P "${MOUNT_LIST[@]}" 2>/dev/null | tail -n +2)

if [ "$state_usable" != 1 ]; then
    echo "NOTE: state dir ${STATE_DIR} unwritable — de-duplication disabled (alerting on every run)"
fi

# A probe that measured NOTHING must not report health. `df` writes to
# stderr and we discard it, so a failed df, a bad mount list or a df that
# changed its output shape would otherwise print "all monitored
# filesystems healthy" and exit 0 — blind, and green.
if [ "$evaluated" -eq 0 ]; then
    echo "ERROR: no filesystem evaluated (df -B1 -P ${MOUNT_LIST[*]} returned nothing usable)" >&2
    exit 1
fi

# The headline may only claim what the run ESTABLISHED, and there are two
# ways the old compositor claimed more than that. Both were printed, not
# theorised — measured against this script with a stubbed df:
#
#   1. SUPPRESSION IS NOT HEALTH. The cooldown branch `continue`s before
#      `alerted` is incremented, so a mount sitting at 97% inside its 24 h
#      window produced:
#          SUPPRESSED: /home at 97% (tier 95, last notified 0h ago)
#          RESULT: all monitored filesystems healthy (1 evaluated)
#      With COOLDOWN_SEC=86400 against a 6-hourly timer that is THREE OF
#      EVERY FOUR RUNS — the steady state after the first delivered page,
#      on exactly the mount that filled. It is the "(webhook fired)" defect
#      wearing a different string: that one asserted a delivery nobody had
#      checked, this one asserts a health nobody had checked.
#
#   2. "ALL MONITORED" IS A COVERAGE CLAIM. Nothing compared `evaluated`
#      against how many mounts were asked for; only `evaluated -eq 0` was
#      fatal. With df answering for /home and failing on /data:
#          RESULT: all monitored filesystems healthy (1 evaluated)
#      Two monitored, one measured, and the word "all" is false.
#
# So: over-threshold mounts are reported even when no message went out, and
# the word "all" survives only when every requested mount was measured.
# Both stay exit 0 — being over threshold is the alert's job, and a
# coverage gap is not worth pinning the unit red — but neither may read as
# health. Counting ROWS (not distinct mount names) is deliberate: df prints
# exactly one row per operand it can answer, whereas two operands that
# legitimately share one filesystem (`/` and a `/tmp` that is not its own
# mount) would make a distinct-name count cry wolf on a healthy host.
if [ "$over" -gt 0 ]; then
    result="RESULT: ${over} fs(s) over threshold (${alerted} alerted, ${suppressed} suppressed; ${evaluated} evaluated)"
    # A coverage shortfall does not stop being established just because
    # something ELSE was also found. The over-threshold branch used to drop
    # it entirely: /home at 97% with /data unmeasurable printed
    #     RESULT: 1 fs(s) over threshold (1 alerted, 0 suppressed; 1 evaluated)
    # and never said that half the monitored mounts were never looked at. The
    # count is then a FLOOR — the unmeasured mounts could be over threshold
    # too — and reporting a floor as a total is the same over-claim as the two
    # above, on the run where the operator is most likely to act on it.
    #
    # "a FLOOR: the true total MAY be higher", not "not the total" — the
    # unmeasured mounts might all be fine, in which case the count IS the
    # total, and this run established nothing either way. Saying "not the
    # total" would be the same species of over-claim the branch exists to
    # remove, one clause later.
    if [ "$evaluated" -lt "$monitored" ]; then
        result="${result} — but only ${evaluated} of ${monitored} monitored mount(s) were measured, so that count is a FLOOR: the true total may be higher"
    fi
elif [ "$evaluated" -lt "$monitored" ]; then
    result="RESULT: no evaluated filesystem over threshold, but only ${evaluated} of ${monitored} monitored mount(s) were measured — coverage incomplete, NOT a clean bill of health"
else
    result="RESULT: all monitored filesystems healthy ($evaluated evaluated)"
fi
# NEVER "(webhook fired)". That parenthesis was printed unconditionally
# beside a send whose exit status had been discarded, so it asserted a
# delivery the script had taken care not to find out about. A tally of
# what each message actually returned cannot over-claim, and it is only
# appended when a message was actually attempted so a quiet run stays
# quiet.
#
# `not-attempted`, NOT `no-channel`. The counter aggregates three rc-3 states
# and only one of them is about configuration; the other two are an unreadable
# $WEBHOOK_LIB and a library defining no telegram_notify, i.e. this probe's own
# machinery being broken. The per-message stderr lines were taught to name
# which one applied, but this line — the one an operator skims — still labelled
# all three "no channel", so a host with a working token and a mode-stripped
# checkout read `no-channel 1` and was told to go and set a token it already
# had. "Nothing was attempted" is the only thing all three establish, and it is
# exactly what the exit contract calls rc 3.
messages=$((delivered + undeliverable + unconfigured))
if [ "$messages" -gt 0 ]; then
    result="${result} — delivered ${delivered}, send-failed ${undeliverable}, not-attempted ${unconfigured}"
fi
echo "$result"

if [ "$undeliverable" -gt 0 ]; then
    echo "ERROR: ${undeliverable} message(s) could not be delivered by a CONFIGURED" \
         "notification channel" >&2
    exit 1
fi

if [ "$unconfigured" -gt 0 ]; then
    # exit 0 ON PURPOSE — see the CONTRACT note at the top. An unconfigured
    # host cannot fix itself on the next run, so exit 1 here would hold the
    # unit red forever and train the operator to ignore it. The stderr
    # shouts above are the signal, and because nothing was recorded in the
    # de-duplication state they repeat at every tick rather than fading.
    # The summary does not re-assert a cause either. `unconfigured` now
    # aggregates three states — no channel on the host, an unreadable
    # delivery library, a library that defines no telegram_notify — and
    # only the first is about configuration. The per-message NOT DELIVERED
    # lines above name which one applied; this line counts them.
    echo "WARNING: ${unconfigured} message(s) reached no one — nothing was attempted for them," \
         "so the alert(s) above exist only in this journal. The NOT DELIVERED line(s) above" \
         "name the reason for each. Where that reason is that no channel is configured: set" \
         "TELEGRAM_BOT_TOKEN in /etc/sibyl/env, or give the host a readable OpenClaw config," \
         "or accept that runner-health pages live in the journal alone." >&2
fi

exit 0
