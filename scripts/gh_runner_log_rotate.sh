#!/usr/bin/env bash
# Rotate /home/sibyl/gh-runner/_diag/ — delete Runner_*.log, Worker_*.log,
# and Telemetry_*.log files older than ``GH_RUNNER_LOG_RETAIN_DAYS``
# (default 7). Phase L.22 — was using 365MB across 1839 files spanning
# 9+ days because nothing pruned it.
#
# Run via systemd timer: deploy/systemd/sibyl-gh-runner-log-rotate.timer
# (daily at 03:30, persistent).

set -euo pipefail

diag_dir="${GH_RUNNER_DIAG_DIR:-/home/sibyl/gh-runner/_diag}"
retain_days="${GH_RUNNER_LOG_RETAIN_DAYS:-7}"

if [[ ! -d "$diag_dir" ]]; then
  echo "gh-runner-log-rotate: $diag_dir does not exist; nothing to do" >&2
  exit 0
fi

# Bytes before
before=$(du -sb "$diag_dir" | awk '{print $1}')
count_before=$(find "$diag_dir" -maxdepth 1 -type f | wc -l)

# Patterns to prune. The runner writes:
#   Runner_<YYYYMMDD-HHMMSS-utc>.log    — main listener
#   Worker_<YYYYMMDD-HHMMSS-utc>.log    — per-job worker
#   Telemetry_<YYYYMMDD-HHMMSS-utc>.log — telemetry uploads
# All match Runner_*.log, Worker_*.log, Telemetry_*.log.
deleted=0
for pattern in 'Runner_*.log' 'Worker_*.log' 'Telemetry_*.log'; do
  while IFS= read -r -d '' f; do
    rm -f -- "$f"
    deleted=$((deleted + 1))
  done < <(find "$diag_dir" -maxdepth 1 -type f -name "$pattern" -mtime "+$retain_days" -print0)
done

after=$(du -sb "$diag_dir" | awk '{print $1}')
count_after=$(find "$diag_dir" -maxdepth 1 -type f | wc -l)
freed=$((before - after))

echo "gh-runner-log-rotate: retained=${retain_days}d  deleted=${deleted}  files=${count_before}→${count_after}  size=${before}B → ${after}B  freed=${freed}B"
