#!/usr/bin/env bash
# Periodic disk-hygiene sweep — cleans up directories that grow
# unbounded without an external cleanup story.
#
# Driven by sibyl-disk-sweep.timer (daily 04:00 UTC). Writes
# data/disk_health.json with before/after sizes so the dashboard can
# show "saved X MB last night."
#
# Targets (kept conservative — only well-defined transient dirs):
#   - /home/sibyl/gh-runner-*/_work/_temp/      (job temp; gh restores
#                                                what it needs on next run)
#   - /home/sibyl/gh-runner-*/_diag/Runner_*.log older than 14d
#   - /home/sibyl/gh-runner-*/_diag/Worker_*.log older than 14d
#   - data/lob/**/*_book.parquet older than 60d (RL corpus retention)
#   - dangling ANONYMOUS docker volumes (CI-DISK-1, added 2026-09-11)
#
# DELIBERATELY NOT TOUCHED:
#   - paper_*_state.json (load-bearing application state)
#   - models/* (managed by models/CLEANUP_POLICY.md + cleanup-models timer)
#   - .venv, opam, dune caches (per-runner partitions; let them grow)
#   - NAMED docker volumes, docker images, docker build cache. The
#     production database lives in the named compose volume
#     `sibyl_sibyl-pgdata`; a bare `docker volume prune` would take it the
#     moment `sibyl-db-1` is stopped for a restart. See the volume block
#     below for the two filters that make that unrepresentable.
#
# Tier-2 audit follow-up (2026-05-21).

set -uo pipefail

if [ -n "${SIBYL_DATA_DIR:-}" ]; then
    OUTPUT_DIR="$SIBYL_DATA_DIR"
elif repo_root=$(git rev-parse --show-toplevel 2>/dev/null); then
    OUTPUT_DIR="$repo_root/data"
else
    OUTPUT_DIR="/home/sibyl/sibyl/data"
fi
mkdir -p "$OUTPUT_DIR" 2>/dev/null
OUTPUT="$OUTPUT_DIR/disk_health.json"
NOW=$(date -u +%FT%TZ)

# Helper: bytes used by a glob (sum of `du -sb`).
bytes_used() {
    local total=0
    for p in "$@"; do
        [ -e "$p" ] || continue
        local s
        s=$(du -sb "$p" 2>/dev/null | awk '{print $1}' || echo 0)
        total=$((total + s))
    done
    echo "$total"
}

# ── gh-runner _work/_temp ──
before_runner_temp=$(bytes_used /home/sibyl/gh-runner*/_work/_temp 2>/dev/null)
runner_temp_cleaned=0
for d in /home/sibyl/gh-runner*/_work/_temp; do
    [ -d "$d" ] || continue
    # Wipe contents (not the dir itself — gh recreates files as needed)
    find "$d" -mindepth 1 -mtime +0 -delete 2>/dev/null || true
    runner_temp_cleaned=$((runner_temp_cleaned + 1))
done
after_runner_temp=$(bytes_used /home/sibyl/gh-runner*/_work/_temp 2>/dev/null)

# ── gh-runner _diag/Runner_*.log older than 14d ──
runner_logs_removed=0
for d in /home/sibyl/gh-runner*/_diag; do
    [ -d "$d" ] || continue
    n=$(find "$d" -maxdepth 1 -name 'Runner_*.log' -mtime +14 -delete -print 2>/dev/null | wc -l)
    runner_logs_removed=$((runner_logs_removed + n))
    n=$(find "$d" -maxdepth 1 -name 'Worker_*.log' -mtime +14 -delete -print 2>/dev/null | wc -l)
    runner_logs_removed=$((runner_logs_removed + n))
done

# ── data/lob/**/*_book.parquet older than 60d ──
lob_root="${SIBYL_LOB_ROOT:-/home/sibyl/sibyl/data/lob}"
lob_removed=0
lob_freed=0
if [ -d "$lob_root" ]; then
    lob_freed=$(find "$lob_root" -name '*_book.parquet' -mtime +60 -printf '%s\n' 2>/dev/null | awk '{s+=$1} END {print s+0}')
    lob_removed=$(find "$lob_root" -name '*_book.parquet' -mtime +60 -delete -print 2>/dev/null | wc -l)
fi

# ── dangling ANONYMOUS docker volumes (CI-DISK-1, 2026-09-11) ──
#
# Delegated to scripts/reap_anon_docker_volumes.sh, which carries the two
# load-bearing filters, the age gate, and its own behavioral tests. It is
# a separate file precisely BECAUSE it is the destructive path: a test can
# drive it end-to-end against a stubbed docker without running the rest of
# this sweep, which deletes real runner state on the CI host.
docker_volumes_removed=0
docker_volumes_seen=0
docker_volumes_too_young=0
docker_volumes_error=1   # until a RESULT line proves otherwise
_reaper="$(dirname "$0")/reap_anon_docker_volumes.sh"
# `-r`, not `-x`: it is invoked with `bash`, so the execute bit is not
# required — and testing for it would mean a mode-stripped checkout or a
# `noexec` mount silently skips the reaper while the JSON below reports a
# clean "nothing dangling". A backstop that no-ops quietly is how the
# thing it backs up gets over-trusted.
if [ -r "$_reaper" ]; then
    # DRY_RUN is pinned rather than inherited: a stray DRY_RUN=1 in the
    # unit's environment would make `removed=N` mean "would remove" while
    # this JSON asserts the volumes are gone.
    _reap_out=$(DRY_RUN=0 bash "$_reaper" 2>&1) || true
    printf '%s\n' "$_reap_out" >&2
    _reap_result=$(printf '%s\n' "$_reap_out" | grep '^RESULT ' | tail -1 || true)
    if [ -n "$_reap_result" ]; then
        docker_volumes_seen=$(printf '%s' "$_reap_result" | sed -n 's/.*seen=\([0-9]*\).*/\1/p')
        docker_volumes_removed=$(printf '%s' "$_reap_result" | sed -n 's/.*removed=\([0-9]*\).*/\1/p')
        docker_volumes_too_young=$(printf '%s' "$_reap_result" | sed -n 's/.*too_young=\([0-9]*\).*/\1/p')
        docker_volumes_error=$(printf '%s' "$_reap_result" | sed -n 's/.*list_error=\([0-9]*\).*/\1/p')
    else
        echo "disk-sweep: reaper produced no RESULT line — recording error=1, not zeros" >&2
    fi
else
    echo "disk-sweep: ${_reaper} not readable — anonymous-volume backstop DID NOT RUN" >&2
fi
: "${docker_volumes_seen:=0}" "${docker_volumes_removed:=0}" \
  "${docker_volumes_too_young:=0}" "${docker_volumes_error:=1}"

# ── /tmp size for the dashboard ──
tmp_used_pct=$(df --output=pcent /tmp 2>/dev/null | tail -1 | tr -d ' %' || echo "?")

cat > "$OUTPUT" <<EOF
{
  "ts": "$NOW",
  "runner_temp": {
    "dirs_swept": $runner_temp_cleaned,
    "bytes_before": $before_runner_temp,
    "bytes_after": $after_runner_temp,
    "bytes_freed": $((before_runner_temp - after_runner_temp))
  },
  "runner_logs_removed": $runner_logs_removed,
  "lob": {
    "files_removed": $lob_removed,
    "bytes_freed": $lob_freed
  },
  "docker_anon_volumes": {
    "seen": $docker_volumes_seen,
    "removed": $docker_volumes_removed,
    "skipped_too_young": $docker_volumes_too_young,
    "error": $docker_volumes_error
  },
  "tmp_used_pct": "$tmp_used_pct"
}
EOF

echo "disk-sweep: $runner_temp_cleaned dirs cleaned, $runner_logs_removed logs removed, $lob_removed parquet pruned" >&2
echo "  docker anon volumes: $docker_volumes_removed removed of $docker_volumes_seen dangling ($docker_volumes_too_young too young)" >&2
echo "  bytes freed: runner_temp=$((before_runner_temp - after_runner_temp)) lob=$lob_freed" >&2
echo "  /tmp used: ${tmp_used_pct}%" >&2
exit 0
