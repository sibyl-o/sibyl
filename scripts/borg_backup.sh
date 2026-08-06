#!/bin/bash
# borg_backup.sh — Sibyl backup + DR (item 5).
#
# Daily borg snapshot of working data + a fresh pg_dump of the `sibyl`
# database from the `sibyl-db-1` Docker container. Retention defaults to
# 7 daily / 4 weekly / 6 monthly (per-repo tunable — see BORG_KEEP_* below).
# Archive name: sibyl-<ISO8601 timestamp>.
#
# Reads /etc/sibyl/borg.env (mode 0600):
#   BORG_REPO              path to repo (default /home/sibyl/backups/borg-repo)
#   BORG_PASSPHRASE        repokey passphrase (NEVER logged)
#   BACKUP_SIZE_WARN_GB    soft cap, default 45
#   BORG_KEEP_DAILY        prune retention, daily   (default 7)
#   BORG_KEEP_WEEKLY       prune retention, weekly  (default 4)
#   BORG_KEEP_MONTHLY      prune retention, monthly (default 6)
#
# BORG_KEEP_* let a quota-capped repo (the BorgBase offsite free 10 GB tier)
# hold tighter retention than the roomy TrueNAS/USB copies — the offsite unit
# sets 3/1/1. Provided by the systemd unit's Environment=; unset elsewhere
# means the 7/4/6 default, byte-identical to prior behavior.
#
# Exit codes:
#   0  success
#   1  pg_dump failed
#   2  borg create failed
#   3  borg prune failed
#   4  missing required env (BORG_PASSPHRASE)
#   5  required tool missing (live mode only)
#
# --dry-run: report what WOULD be backed up + estimated sizes; do not
# call borg or pg_dump. Safe to invoke without borg installed.
#
set -euo pipefail

DRY_RUN=0
for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=1 ;;
        -h|--help)
            sed -n '2,30p' "$0"
            exit 0
            ;;
        *) echo "unknown arg: $arg" >&2; exit 64 ;;
    esac
done

# ---------------------------------------------------------------------------
# Logging helpers (NEVER print BORG_PASSPHRASE).
# ---------------------------------------------------------------------------
log() {
    local lvl="$1"; shift
    printf '%s [%s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$lvl" "$*" >&2
}

abort() {
    log ERROR "$*"
    exit "${2:-1}"
}

# ---------------------------------------------------------------------------
# borg exit-code policy.
#
# borg's exit status is tri-state: 0 = success, 1 = WARNING (the operation
# still completed — typically a source file changed or vanished mid-read,
# which is routine on a live box where the paper trader writes data/ and many
# Claude sessions churn .claude/ during the multi-minute create), and >=2 = a
# real error (the operation did NOT complete). The original `if ! borg ...;
# then abort` treated warnings as fatal, so the backup spuriously "failed"
# (exit 2) and skipped prune/compact whenever any file moved under it — the
# recurring sibyl-borg-backup[-external] status-2 trips.
#
# run_borg runs `borg "$@"`, logs+swallows exit 1, and returns the borg exit
# code (>=2) on a real error so the caller can abort. Call it guarded so
# `set -e` doesn't fire before we inspect the code:
#     rc=0; run_borg "borg create" create ... || rc=$?
# ---------------------------------------------------------------------------
run_borg() {
    local label="$1"; shift
    local rc=0
    borg "$@" || rc=$?
    if [ "$rc" -ge 2 ]; then
        return "$rc"
    elif [ "$rc" -eq 1 ]; then
        log WARN "${label} completed with warnings (exit 1) — a source file likely changed or vanished mid-backup; the operation still completed"
    fi
    return 0
}

# ---------------------------------------------------------------------------
# archive_committed — is $ARCHIVE_NAME already present in $BORG_REPO?
#
# borg archives are ATOMIC: a name only appears in the repo manifest once its
# commit fully landed, so `borg list` presence proves a COMPLETE, valid archive
# even if the `borg create` PROCESS subsequently exited non-zero. On a remote
# (ssh://) repo borg can commit the archive — it prints its --stats block
# (Repository / Archive name / Archive fingerprint) — and THEN return >=2 when
# the final repository commit or the SSH channel drops on a flaky link (the
# offsite borgbase repo over home upload; OPS #2407). This lets the caller tell
# that recoverable blip (the backup DID happen) apart from a genuine failure
# where no archive was written.
#
# BOUNDED RETRY on an unreachable repo (OPS #2668): the confirmation `borg list`
# runs over the SAME flaky WAN link that just dropped `borg create`'s final
# commit, so a single unretried list often fails too — and then a genuinely
# committed archive false-negates and the caller aborts loud, re-creating the
# exact cry-wolf OPS #2407 set out to kill (the 2026-08-04 offsite trip: a full
# --stats block in the journal, yet "borg create failed (exit 2)"). So when the
# list itself FAILS to reach the repo, retry a bounded number of times before
# concluding failure. A reachable repo whose manifest simply lacks the archive
# is a DEFINITIVE "not committed" — return 1 at once, no retry (retrying cannot
# change a reachable repo's contents, and would only delay a real-failure
# abort). It never fabricates success: if EVERY attempt fails to reach the repo
# we still return 1 and the caller aborts. Attempts / inter-try sleep are
# env-tunable (SIBYL_BORG_CONFIRM_ATTEMPTS / SIBYL_BORG_CONFIRM_SLEEP; tests set
# sleep 0); defaults: 3 attempts with 2 inter-try sleeps of 5s (~10s of sleep; the
# bound is COUNT-based — each borg invocation additionally takes however long
# ssh/borg take to fail, so budget accordingly in the backup window). Pure-bash line match (no `grep -q`
# pipe) to sidestep the SIGPIPE + pipefail interaction that could
# false-negative an early-exiting grep.
# ---------------------------------------------------------------------------
archive_committed() {
    local name="$1" listing line rc attempt err first_err
    local attempts="${SIBYL_BORG_CONFIRM_ATTEMPTS:-3}"
    local sleep_s="${SIBYL_BORG_CONFIRM_SLEEP:-5}"
    # Panel round (7 legs, 2026-08-06): validate + clamp the env knobs. A
    # non-integer attempts makes `[ -ge ]` exit 2, which as an `if` condition
    # is merely FALSY under errexit — an infinite retry loop inside the backup
    # window. Clamp keeps the loud abort timely even under a fat-fingered env.
    case "$attempts" in ''|*[!0-9]*)
        log WARN "invalid SIBYL_BORG_CONFIRM_ATTEMPTS='${attempts}' — using 3"
        attempts=3 ;;
    esac
    [ "$attempts" -ge 1 ] || attempts=1
    [ "$attempts" -le 10 ] || attempts=10
    case "$sleep_s" in ''|*[!0-9]*)
        log WARN "invalid SIBYL_BORG_CONFIRM_SLEEP='${sleep_s}' — using 5"
        sleep_s=5 ;;
    esac
    attempt=1
    err="$(mktemp)"
    while : ; do
        rc=0
        listing="$(borg list --short "$BORG_REPO" 2>"$err")" || rc=$?
        if [ "$rc" -le 1 ]; then
            # A listing we can inspect (0 = clean, 1 = borg warning). POSITIVE
            # evidence is authoritative at either: an exact name match means
            # the archive committed, warnings notwithstanding. Exact match is
            # load-bearing — an interrupted create leaves "<name>.checkpoint"
            # in the manifest and must never count as committed.
            while IFS= read -r line; do
                if [ "$line" = "$name" ]; then
                    rm -f "$err"
                    return 0
                fi
            done <<< "$listing"
            if [ "$rc" -eq 0 ]; then
                # Clean listing WITHOUT the archive: definitive not-committed.
                # No retry — retrying cannot change a reachable manifest.
                rm -f "$err"
                return 1
            fi
            # rc=1 without the name: the warning listing may be PARTIAL, so
            # absence is NOT evidence — fall through to the unknown/retry path.
        fi
        first_err="$(head -n1 "$err" 2>/dev/null || true)"
        if [ "$attempt" -ge "$attempts" ]; then
            log WARN "archive confirmation: giving up after ${attempts} attempt(s), last exit ${rc}${first_err:+: ${first_err}} — treating as NOT committed"
            rm -f "$err"
            return 1
        fi
        log WARN "archive confirmation: borg list failed (exit ${rc}, attempt ${attempt}/${attempts})${first_err:+: ${first_err}} — retrying in ${sleep_s}s"
        attempt=$(( attempt + 1 ))
        sleep "$sleep_s" || true
    done
}

# ---------------------------------------------------------------------------
# Env loading.
# ---------------------------------------------------------------------------
# Capture any BORG_REPO already resolved in the environment (systemd merges
# EnvironmentFile=borg.env + Environment=BORG_REPO=... before exec, so the
# external/USB unit's Environment=BORG_REPO=/mnt/sibyl-external/... is live
# here) BEFORE we re-source borg.env — which also sets BORG_REPO and would
# otherwise clobber the per-unit override back to the primary (TrueNAS) repo.
# That bug silently routed the "external USB" backup to TrueNAS, leaving the
# second-copy repo stale.
_BORG_REPO_PRESET="${BORG_REPO:-}"
# Same preservation for BORG_RSH: borg.env carries the TrueNAS deploy key
# (`ssh -i /etc/sibyl/.ssh-borg/id_ed25519`), which clobbered the offsite
# unit's borgbase key + pinned known-hosts on every run — the identical bug
# class as the BORG_REPO note above, rediscovered 2026-07-12 for the offsite
# repo ("Host key verification failed" while every out-of-script probe passed).
_BORG_RSH_PRESET="${BORG_RSH:-}"

ENV_FILE="${SIBYL_BORG_ENV:-/etc/sibyl/borg.env}"
if [ -f "$ENV_FILE" ]; then
    # Tracing OFF while sourcing to avoid leaking the passphrase.
    set +x
    # shellcheck disable=SC1090
    . "$ENV_FILE"
fi

# A BORG_REPO provided by the environment (per-unit override or a manual
# `BORG_REPO=... borg_backup.sh`) wins over borg.env's value.
if [ -n "$_BORG_REPO_PRESET" ]; then
    BORG_REPO="$_BORG_REPO_PRESET"
fi
if [ -n "$_BORG_RSH_PRESET" ]; then
    BORG_RSH="$_BORG_RSH_PRESET"
fi
BORG_REPO="${BORG_REPO:-/home/sibyl/backups/borg-repo}"
BACKUP_SIZE_WARN_GB="${BACKUP_SIZE_WARN_GB:-45}"
# Prune retention — per-repo tunable via the systemd unit's Environment=.
# Defaults 7/4/6 (unchanged for the TrueNAS + external USB units, which have
# room for full history). The offsite unit sets 3/1/1: its BorgBase free-tier
# repo is capped at 10 GB, and `borg prune` frees NOTHING when keep-daily >=
# the archive count (only ~7 archives exist), so the roomy default wedges the
# quota-capped repo at its cap — create then aborts exit 2 every night with
# "storage quota (10.00 GB) exceeded" (OPS #2441/#2485, 4 straight days).
# Read from the process env AFTER borg.env (which never sets them), so the
# unit's Environment= value wins without the BORG_REPO-style preservation.
BORG_KEEP_DAILY="${BORG_KEEP_DAILY:-7}"
BORG_KEEP_WEEKLY="${BORG_KEEP_WEEKLY:-4}"
BORG_KEEP_MONTHLY="${BORG_KEEP_MONTHLY:-6}"
export BORG_REPO
# borg.env sets vars WITHOUT `export` and is sourced with a bare `.` — under
# systemd EnvironmentFile= exports everything anyway, but a manual run would
# leave BORG_RSH un-exported (borg falls back to plain `ssh`, wrong key).
# Same reason BORG_REPO/BORG_PASSPHRASE get explicit exports here.
if [ -n "${BORG_RSH:-}" ]; then
    export BORG_RSH
fi

# BORG_PASSPHRASE is required for encrypted repos. For `--encryption=none`
# repos (operator choice), set BORG_UNENCRYPTED=1 in /etc/sibyl/borg.env to
# skip the passphrase requirement. Borg itself will error if the repo is
# actually encrypted and we forgot to set a passphrase.
if [ "$DRY_RUN" -eq 0 ]; then
    if [ -z "${BORG_PASSPHRASE:-}" ] && [ "${BORG_UNENCRYPTED:-0}" != "1" ]; then
        abort "BORG_PASSPHRASE not set (load /etc/sibyl/borg.env) or set BORG_UNENCRYPTED=1" 4
    fi
    export BORG_PASSPHRASE
fi

# ---------------------------------------------------------------------------
# Source paths (whitelist — explicit, not recursive globs).
#
# /etc/sibyl/env.backup-only is the P1-5 env-split mirror (0600
# root:root, refreshed by /usr/local/bin/sibyl-backup each nightly
# run) — without it a TrueNAS-only restore has no env file at all.
# The runtime /etc/sibyl/env is deliberately NOT listed (archiving it
# is what motivated the perms change behind the 2026-05-13 outage).
# Missing paths are skipped (dev boxes don't have the mirror).
# ---------------------------------------------------------------------------
SOURCE_PATHS=(
    "/home/sibyl/sibyl/data"
    "/home/sibyl/sibyl/models"
    "/home/sibyl/sibyl/configs"
    "/home/sibyl/.config/sibyl"
    "/home/sibyl/.claude"
    "/etc/sibyl/env.backup-only"
)

# Per-repo exclude prefixes (2026-07-29): SIBYL_BORG_EXCLUDES is a
# colon-separated list of absolute path prefixes turned into borg
# `--exclude pp:<path>` args. Motivation: the quota-capped (10 GB free tier)
# BorgBase offsite repo cannot fit the full source set — data/dashboard-audit
# alone is ~9.6 GB of regenerable hourly visual-audit artifacts — while the
# TrueNAS primary has room for everything. Set in borg-offsite.env; unset
# (all other units) means no excludes, byte-identical to prior behavior.
EXCLUDE_ARGS=()
if [ -n "${SIBYL_BORG_EXCLUDES:-}" ]; then
    IFS=':' read -r -a _excludes <<< "$SIBYL_BORG_EXCLUDES"
    for _e in "${_excludes[@]}"; do
        if [ -n "$_e" ]; then
            # Typos fail open (backup succeeds, quota still blows) — warn.
            [ -e "$_e" ] || log WARN "SIBYL_BORG_EXCLUDES path does not exist: $_e"
            # ${_e#/}: borg stores archive paths WITHOUT the leading slash.
            # borg 1.4 normalizes the pattern too (verified empirically
            # 2026-07-29: both pp:/tmp/x and pp:tmp/x exclude), but stripping
            # here makes the match independent of that normalization.
            EXCLUDE_ARGS+=(--exclude "pp:${_e#/}")
        fi
    done
fi

TS="$(date -u +%Y-%m-%dT%H:%M:%S)"
# SIBYL_BORG_TMPDIR override (mirrors SIBYL_BORG_ENV / SIBYL_BORG_LOG_FILE):
# lets tests keep dumps inside their own sandbox instead of sharing /tmp —
# parallel test workers sweeping a shared /tmp deleted each other's live
# dumps. The $$ suffix additionally de-collides two real runs started in the
# same second (concurrent manual + timer run) — the DUMP FILE only: such runs
# still contend on borg's repo lock and on ARCHIVE_NAME (second-resolution),
# where the loser fails cleanly. Concurrent runs are tolerated, not supported.
PG_DUMP_FILE="${SIBYL_BORG_TMPDIR:-/tmp}/sibyl-pg-dump-${TS}-$$.dump"
ARCHIVE_NAME="sibyl-${TS}"

# Log destination (jsonl). Fall back to data/logs if /var/log not writable.
# SIBYL_BORG_LOG_FILE overrides the path (mirrors SIBYL_BORG_ENV — lets tests
# redirect the summary line to a temp file instead of /var/log).
LOG_FILE="${SIBYL_BORG_LOG_FILE:-/var/log/sibyl-borg-backup.jsonl}"
if ! { [ -w "$(dirname "$LOG_FILE")" ] || [ -w "$LOG_FILE" ]; } 2>/dev/null; then
    LOG_FILE="/home/sibyl/sibyl/data/logs/borg-backup.jsonl"
    mkdir -p "$(dirname "$LOG_FILE")" 2>/dev/null || true
fi

START_EPOCH=$(date +%s)

# ---------------------------------------------------------------------------
# Dry-run path: report and exit 0.
# ---------------------------------------------------------------------------
if [ "$DRY_RUN" -eq 1 ]; then
    log INFO "dry run: borg backup plan"
    log INFO "dry run: repo=${BORG_REPO}"
    log INFO "dry run: archive=${ARCHIVE_NAME}"
    log INFO "dry run: pg_dump target=${PG_DUMP_FILE} (sibyl-db-1: sibyl)"
    log INFO "dry run: retention ${BORG_KEEP_DAILY}d / ${BORG_KEEP_WEEKLY}w / ${BORG_KEEP_MONTHLY}m"
    log INFO "dry run: soft cap ${BACKUP_SIZE_WARN_GB} GB"
    log INFO "dry run: log file ${LOG_FILE}"
    log INFO "dry run: source paths:"
    for p in "${SOURCE_PATHS[@]}"; do
        if [ -e "$p" ]; then
            sz=$(du -sh "$p" 2>/dev/null | awk '{print $1}')
            log INFO "  - $p (size=${sz})"
        else
            log INFO "  - $p (MISSING — would skip on real run)"
        fi
    done
    log INFO "dry run: complete (no borg or pg_dump invoked)"
    exit 0
fi

# ---------------------------------------------------------------------------
# Live path. Verify required tools.
# ---------------------------------------------------------------------------
command -v borg   >/dev/null 2>&1 || abort "borg not installed (apt-get install -y borgbackup)" 5
command -v docker >/dev/null 2>&1 || abort "docker not installed (need sibyl-db-1 container)" 5

log INFO "borg backup starting (archive=${ARCHIVE_NAME}, repo=${BORG_REPO})"

# 1) pg_dump from the sibyl-db-1 Docker container.
log INFO "step 1/6 pg_dump (sibyl-db-1 → ${PG_DUMP_FILE})"
PG_START=$(date +%s)
if ! docker exec sibyl-db-1 pg_dump -Fc -U sibyl sibyl > "$PG_DUMP_FILE"; then
    rm -f "$PG_DUMP_FILE"
    abort "pg_dump failed" 1
fi
PG_DURATION=$(( $(date +%s) - PG_START ))
PG_SIZE=$(du -sh "$PG_DUMP_FILE" 2>/dev/null | awk '{print $1}')
log INFO "pg_dump complete (size=${PG_SIZE}, dur=${PG_DURATION}s)"

# Build the borg create source list (only existing paths + the dump).
CREATE_SOURCES=()
for p in "${SOURCE_PATHS[@]}"; do
    if [ -e "$p" ]; then
        CREATE_SOURCES+=("$p")
    else
        log WARN "source missing — skipping: $p"
    fi
done
CREATE_SOURCES+=("$PG_DUMP_FILE")

# 2) borg prune BEFORE create (2026-07-29 reorder). When the offsite repo hits
# its BorgBase quota, `borg create` fails first and the old create→prune order
# meant prune NEVER ran — 10 straight days of failures with zero reclamation
# (the quota-full flavor of the same self-reinforcing failure the OPS #2407
# note below describes). Prune-first makes every run self-healing: retention
# frees space before the new archive needs it. Cost: retention is evaluated
# without today's archive, so steady-state holds one extra daily until the
# next run — irrelevant next to a wedged repo. Tri-state exit handling: exit 1
# is a warning (prune still ran), >=2 is a real failure.
log INFO "step 2/6 borg prune (keep ${BORG_KEEP_DAILY}d/${BORG_KEEP_WEEKLY}w/${BORG_KEEP_MONTHLY}m)"
PRUNE_START=$(date +%s)
PRUNE_RC=0
# run_borg swallows borg's exit 1 (warning — prune still ran); only >=2 lands
# in PRUNE_RC. Do not "simplify" this to a raw `borg prune`.
run_borg "borg prune" prune \
    --keep-daily="$BORG_KEEP_DAILY" \
    --keep-weekly="$BORG_KEEP_WEEKLY" \
    --keep-monthly="$BORG_KEEP_MONTHLY" \
    "$BORG_REPO" || PRUNE_RC=$?
PRUNE_FAILED=0
if [ "$PRUNE_RC" -ne 0 ]; then
    # Panel review 2026-07-29: do NOT abort here. Under prune-first, aborting
    # would cost tonight's archive on a transient prune error (ssh flake to
    # the offsite repo) — a harder failure semantic than create itself gets.
    # Defer: continue to compact+create so the backup still lands, then exit 3
    # at the end so the prune failure still pages.
    log WARN "borg prune failed (exit ${PRUNE_RC}) — continuing to create; run will exit 3"
    PRUNE_FAILED=1
fi
PRUNE_DURATION=$(( $(date +%s) - PRUNE_START ))
log INFO "borg prune complete (dur=${PRUNE_DURATION}s, failed=${PRUNE_FAILED})"

# 3) borg compact — actually reclaims the space prune freed (prune alone only
# marks segments; a quota counts the segments until compact rewrites them), so
# compact is load-bearing for the quota self-heal: if it fails, create may
# still hit the cap. Routed through run_borg (exit 1 = warning) and continues
# on >=2 — but loudly, so the next quota incident is diagnosable.
log INFO "step 3/6 borg compact"
COMPACT_START=$(date +%s)
COMPACT_RC=0
run_borg "borg compact" compact "$BORG_REPO" || COMPACT_RC=$?
if [ "$COMPACT_RC" -ne 0 ]; then
    log WARN "borg compact failed (exit ${COMPACT_RC}) — quota may NOT have been reclaimed; create may fail (continuing)"
fi
COMPACT_DURATION=$(( $(date +%s) - COMPACT_START ))
log INFO "borg compact complete (dur=${COMPACT_DURATION}s)"

# 4) borg create. Exit 1 (warning, e.g. a source file changed mid-read) is
# non-fatal — the archive was still created; only >=2 aborts. See run_borg.
# Log line stays byte-identical to prior behavior when no excludes are set
# (primary + external units); only the offsite unit gains the suffix.
if [ ${#EXCLUDE_ARGS[@]} -gt 0 ]; then
    log INFO "step 4/6 borg create (excludes=${SIBYL_BORG_EXCLUDES})"
else
    log INFO "step 4/6 borg create"
fi
CREATE_START=$(date +%s)
CREATE_RC=0
CREATE_RECOVERED=0
# ${arr[@]+...} idiom: plain "${EXCLUDE_ARGS[@]}" on an EMPTY array is an
# unbound-variable error under `set -u` on bash 3.2 (macOS /bin/bash, which
# the shell tests run under). Do not "simplify".
run_borg "borg create" create --stats --compression zstd,6 \
    ${EXCLUDE_ARGS[@]+"${EXCLUDE_ARGS[@]}"} \
    "${BORG_REPO}::${ARCHIVE_NAME}" \
    "${CREATE_SOURCES[@]}" || CREATE_RC=$?
if [ "$CREATE_RC" -ne 0 ]; then
    # A remote (ssh://) repo can COMMIT the archive — borg prints its --stats
    # block (Repository / Archive name / Archive fingerprint) — and THEN exit
    # >=2 when the final repository commit or the SSH channel drops on a flaky
    # link (the offsite borgbase repo over home upload; OPS #2407, 2026-07-25).
    # The archive is safely in the repo, so aborting here cries wolf (prune/
    # compact already ran at steps 2-3 under the 2026-07-29 prune-first order).
    # If the archive provably committed, log loudly and continue; otherwise it
    # is a genuine failure and we abort. A dropped connection also fails
    # archive_committed, so the truly-broken case still aborts here.
    # Remote-only: a local-repo create error is likelier a real disk fault worth
    # failing loud on, and mirrors the ssh:// size-check split at step 5.
    if [[ "$BORG_REPO" == ssh://* ]] && archive_committed "$ARCHIVE_NAME"; then
        log WARN "borg create exited ${CREATE_RC} but archive ${ARCHIVE_NAME} committed to the remote repo (transient final-commit/teardown blip) — continuing"
        CREATE_RECOVERED=1
    else
        rm -f "$PG_DUMP_FILE"
        abort "borg create failed (exit ${CREATE_RC})" 2
    fi
fi
CREATE_DURATION=$(( $(date +%s) - CREATE_START ))
log INFO "borg create complete (dur=${CREATE_DURATION}s, recovered=${CREATE_RECOVERED})"

# 5) Repo size check + soft cap warning.
log INFO "step 5/6 repo size check"
# 2026-05-26: remote SSH repos (ssh://...) can't be sized with `du`. Use
# `borg info --json` over the same SSH tunnel; falls back to 0 if borg
# info fails. The local-filesystem path keeps the du fast-path. The
# `|| echo 0` chain matters under `set -euo pipefail` — without it a
# remote-repo backup exits 1 at step 5/6 even though the archive was
# created successfully (the recurring 2026-05-25→26 borg-backup failures).
if [[ "$BORG_REPO" == ssh://* ]]; then
    REPO_BYTES=$(
        borg info --json "$BORG_REPO" 2>/dev/null \
            | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["cache"]["stats"]["unique_csize"])' 2>/dev/null \
            || echo 0
    )
else
    REPO_BYTES=$( (du -sb "$BORG_REPO" 2>/dev/null | awk '{print $1}') || echo 0)
fi
REPO_BYTES="${REPO_BYTES:-0}"
REPO_GB=$(awk -v b="$REPO_BYTES" 'BEGIN { printf "%.2f", b/1024/1024/1024 }')
log INFO "repo size: ${REPO_GB} GB (cap=${BACKUP_SIZE_WARN_GB} GB)"
OVER_CAP=$(awk -v g="$REPO_GB" -v c="$BACKUP_SIZE_WARN_GB" 'BEGIN { print (g > c) ? 1 : 0 }')
if [ "$OVER_CAP" = "1" ]; then
    log WARN "repo (${REPO_GB} GB) exceeds soft cap (${BACKUP_SIZE_WARN_GB} GB) — consider tightening retention"
fi

# Count archives after prune. The backup already succeeded by here, so a
# non-zero `borg list` (warning, or a transient remote hiccup) must NOT fail
# the whole run — `|| true` neutralizes it before pipefail propagates, same
# spirit as the `|| echo 0` size-check guards above. Falls back to 0.
ARCHIVES_AFTER=$( (borg list --short "$BORG_REPO" 2>/dev/null || true) | wc -l | tr -d ' ')
ARCHIVES_AFTER="${ARCHIVES_AFTER:-0}"

# 6) Cleanup the pg dump.
log INFO "step 6/6 cleanup tmp dump"
rm -f "$PG_DUMP_FILE"

TOTAL_DURATION=$(( $(date +%s) - START_EPOCH ))

# Summary JSONL line — single line, no secrets. create_recovered=true flags a
# run where borg create exited non-zero but the archive had committed to the
# remote repo (OPS #2407); recurring true values point at a chronically flaky
# offsite link or a repo nearing its quota cap.
if [ "$CREATE_RECOVERED" -eq 1 ]; then CREATE_RECOVERED_JSON=true; else CREATE_RECOVERED_JSON=false; fi
SUMMARY=$(printf '{"ts":"%s","archive_name":"%s","create_recovered":%s,"repo_size_gb":%s,"archives_after_prune":%s,"durations_sec":{"pg_dump":%s,"create":%s,"prune":%s,"compact":%s,"total":%s}}\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    "$ARCHIVE_NAME" \
    "$CREATE_RECOVERED_JSON" \
    "$REPO_GB" \
    "$ARCHIVES_AFTER" \
    "$PG_DURATION" \
    "$CREATE_DURATION" \
    "$PRUNE_DURATION" \
    "$COMPACT_DURATION" \
    "$TOTAL_DURATION")
printf '%s' "$SUMMARY" >> "$LOG_FILE" 2>/dev/null || log WARN "could not append summary to ${LOG_FILE}"

log INFO "backup complete (total=${TOTAL_DURATION}s, archives=${ARCHIVES_AFTER}, size=${REPO_GB} GB)"

# Deferred prune failure (see step 2): the archive landed, but retention did
# not run — exit 3 so the failure still pages instead of silently accruing
# archives toward the quota.
if [ "${PRUNE_FAILED:-0}" -eq 1 ]; then
    log ERROR "archive created OK but borg prune failed earlier — exiting 3"
    exit 3
fi
exit 0
