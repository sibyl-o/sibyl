#!/bin/bash
# borg_backup.sh — Sibyl backup + DR (item 5).
#
# Daily borg snapshot of working data + a fresh pg_dump of the `sibyl`
# database from the `sibyl-db-1` Docker container. Retention: 7 daily,
# 4 weekly, 6 monthly. Archive name: sibyl-<ISO8601 timestamp>.
#
# Reads /etc/sibyl/borg.env (mode 0600):
#   BORG_REPO              path to repo (default /home/sibyl/backups/borg-repo)
#   BORG_PASSPHRASE        repokey passphrase (NEVER logged)
#   BACKUP_SIZE_WARN_GB    soft cap, default 45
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
# where no archive was written. It never fabricates success: a dropped
# connection also fails this `borg list`, so the genuine-failure path still
# aborts. Pure-bash line match (no `grep -q` pipe) to sidestep the SIGPIPE +
# pipefail interaction that could false-negative an early-exiting grep.
# ---------------------------------------------------------------------------
archive_committed() {
    local name="$1" listing line
    listing="$(borg list --short "$BORG_REPO" 2>/dev/null)" || return 1
    while IFS= read -r line; do
        if [ "$line" = "$name" ]; then
            return 0
        fi
    done <<< "$listing"
    return 1
}

# ---------------------------------------------------------------------------
# run_prune — `borg prune` with the per-repo-configurable retention.
#
# Retention is tunable via BORG_KEEP_{DAILY,WEEKLY,MONTHLY} (defaults 7/4/6)
# so a quota-capped repo can keep far fewer restore points than the primary.
# Wrapped in run_borg so a warning (exit 1) is non-fatal; call guarded:
#     rc=0; run_prune "borg prune" || rc=$?
# ---------------------------------------------------------------------------
run_prune() {
    run_borg "$1" prune \
        --keep-daily="$BORG_KEEP_DAILY" \
        --keep-weekly="$BORG_KEEP_WEEKLY" \
        --keep-monthly="$BORG_KEEP_MONTHLY" \
        "$BORG_REPO"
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
# Retention is per-repo tunable (default 7 daily / 4 weekly / 6 monthly). The
# quota-capped offsite repo overrides these DOWN via its unit's Environment=
# (a 10 GB borgbase free-tier cap can't hold the generous primary-repo history;
# OPS #2441) — the TrueNAS + external repos keep the defaults. borg.env does not
# set these, so a per-unit Environment= value (already in the process env) wins.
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

TS="$(date -u +%Y-%m-%dT%H:%M:%S)"
PG_DUMP_FILE="/tmp/sibyl-pg-dump-${TS}.dump"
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

# 2) borg create. Exit 1 (warning, e.g. a source file changed mid-read) is
# non-fatal — the archive was still created; only >=2 aborts. See run_borg.
log INFO "step 2/6 borg create"
CREATE_START=$(date +%s)
CREATE_RC=0
CREATE_RECOVERED=0
# Capture create's stderr to a temp file so we can distinguish a storage-quota
# rejection (recoverable — see branch (b) below) from other failures, while
# still surfacing borg's full output to the journal.
CREATE_ERR="$(mktemp)"
run_borg "borg create" create --stats --compression zstd,6 \
    "${BORG_REPO}::${ARCHIVE_NAME}" \
    "${CREATE_SOURCES[@]}" 2>"$CREATE_ERR" || CREATE_RC=$?
cat "$CREATE_ERR" >&2
if [ "$CREATE_RC" -ne 0 ]; then
    # (a) A remote (ssh://) repo can COMMIT the archive — borg prints its --stats
    # block (Repository / Archive name / Archive fingerprint) — and THEN exit
    # >=2 when the final repository commit or the SSH channel drops on a flaky
    # link (the offsite borgbase repo over home upload; OPS #2407, 2026-07-25).
    # The archive is safely in the repo, so aborting here both cries wolf AND
    # skips prune/compact — which lets the quota-capped offsite repo grow
    # unreclaimed toward its cap, a self-reinforcing failure. If the archive
    # provably committed, log loudly and continue (prune/compact reclaim space);
    # otherwise it is a genuine failure and we abort. A dropped connection also
    # fails archive_committed, so the truly-broken case still aborts here.
    # Remote-only: a local-repo create error is likelier a real disk fault worth
    # failing loud on, and mirrors the ssh:// size-check split at step 5.
    if [[ "$BORG_REPO" == ssh://* ]] && archive_committed "$ARCHIVE_NAME"; then
        log WARN "borg create exited ${CREATE_RC} but archive ${ARCHIVE_NAME} committed to the remote repo (transient final-commit/teardown blip) — continuing to prune/compact"
        CREATE_RECOVERED=1
    # (b) A remote repo can REJECT the create outright because its storage quota
    # is full (the offsite borgbase free tier's 10 GB cap; OPS #2441, 2026-07-27:
    # "The storage quota (10.00 GB) has been exceeded"). borg runs create BEFORE
    # prune, so a full quota-capped repo can NEVER self-heal — create aborts
    # before prune ever reclaims, wedging the unit red every day. Break the
    # deadlock: reclaim space NOW (prune to the configured retention + compact,
    # which returns freed segments to the quota) and retry create ONCE. If the
    # archive still won't fit, abort loud — the operator must tighten the offsite
    # retention further (BORG_KEEP_* in the unit) or raise the repo quota.
    # Remote-only + quota-signature-gated so no other failure mode changes.
    elif [[ "$BORG_REPO" == ssh://* ]] && grep -qiE 'storage quota|quota .*exceeded' "$CREATE_ERR" 2>/dev/null; then
        log WARN "borg create exited ${CREATE_RC}: remote repo storage quota exceeded — reclaiming space (prune ${BORG_KEEP_DAILY}d/${BORG_KEEP_WEEKLY}w/${BORG_KEEP_MONTHLY}m + compact) and retrying create once"
        RECLAIM_PRUNE_RC=0
        run_prune "borg prune (quota reclaim)" || RECLAIM_PRUNE_RC=$?
        if [ "$RECLAIM_PRUNE_RC" -ne 0 ]; then
            rm -f "$PG_DUMP_FILE" "$CREATE_ERR"
            abort "borg prune failed during quota reclaim (exit ${RECLAIM_PRUNE_RC})" 3
        fi
        # compact is what actually returns pruned space to the borgbase quota —
        # without it prune only marks archives deleted and the retry still fails.
        borg compact "$BORG_REPO" || log WARN "borg compact returned non-zero during quota reclaim (continuing)"
        CREATE_RETRY_RC=0
        run_borg "borg create (retry)" create --stats --compression zstd,6 \
            "${BORG_REPO}::${ARCHIVE_NAME}" \
            "${CREATE_SOURCES[@]}" || CREATE_RETRY_RC=$?
        # A retry that exits >=2 but committed is the same benign teardown blip
        # as branch (a); only a genuinely-absent archive is fatal here.
        if [ "$CREATE_RETRY_RC" -ne 0 ] && ! archive_committed "$ARCHIVE_NAME"; then
            rm -f "$PG_DUMP_FILE" "$CREATE_ERR"
            abort "borg create still failed after quota reclaim (exit ${CREATE_RETRY_RC}) — tighten offsite retention (BORG_KEEP_*) or raise the repo quota" 2
        fi
        CREATE_RECOVERED=1
    else
        rm -f "$PG_DUMP_FILE" "$CREATE_ERR"
        abort "borg create failed (exit ${CREATE_RC})" 2
    fi
fi
rm -f "$CREATE_ERR"
CREATE_DURATION=$(( $(date +%s) - CREATE_START ))
log INFO "borg create complete (dur=${CREATE_DURATION}s, recovered=${CREATE_RECOVERED})"

# 3) borg prune. Same tri-state exit handling as create: exit 1 is a warning
# (prune still ran), >=2 is a real failure.
log INFO "step 3/6 borg prune (keep ${BORG_KEEP_DAILY}d/${BORG_KEEP_WEEKLY}w/${BORG_KEEP_MONTHLY}m)"
PRUNE_START=$(date +%s)
PRUNE_RC=0
# On a quota-reclaim recovery run (branch (b)) this is a second, cheap prune —
# the reclaim already pruned to make room for the retry create; this trims the
# freshly-created archive's excess back to the retention floor. Idempotent.
run_prune "borg prune" || PRUNE_RC=$?
if [ "$PRUNE_RC" -ne 0 ]; then
    abort "borg prune failed (exit ${PRUNE_RC})" 3
fi
PRUNE_DURATION=$(( $(date +%s) - PRUNE_START ))
log INFO "borg prune complete (dur=${PRUNE_DURATION}s)"

# 4) borg compact.
log INFO "step 4/6 borg compact"
COMPACT_START=$(date +%s)
borg compact "$BORG_REPO" || log WARN "borg compact returned non-zero (continuing)"
COMPACT_DURATION=$(( $(date +%s) - COMPACT_START ))
log INFO "borg compact complete (dur=${COMPACT_DURATION}s)"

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
exit 0
