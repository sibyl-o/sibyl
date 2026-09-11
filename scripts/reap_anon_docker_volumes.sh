#!/usr/bin/env bash
# CI-DISK-1 — reap LEAKED anonymous docker volumes. Backstop only.
#
# The primary fix is in .github/workflows/integration.yml: each
# integration job now removes its own postgres service container WITH
# `--volumes`, because the self-hosted runner's post-job step removes it
# WITHOUT `-v` and orphans the anonymous volume that
# `timescale/timescaledb:latest-pg16` declares. This script exists for the
# case that step never runs — a runner killed mid-job, which is exactly
# what the 2026-09-11 disk-full outage did to all 8 of them. By then the
# leak had reached 2783 volumes / 378.9 GB and /home was at 0 bytes.
#
# Called by scripts/disk_sweep.sh (sibyl-disk-sweep.timer, daily 04:00
# UTC). Safe to run by hand; `DRY_RUN=1` prints what it would remove.
#
# ── WHAT THIS MAY NEVER TOUCH ─────────────────────────────────────────
# The production database is the NAMED compose volume
# `sibyl_sibyl-pgdata`. Two filters keep it unreachable, and NEITHER is
# optional:
#
#   --filter dangling=true                     excludes every volume any
#                                              container references
#   --filter label=com.docker.volume.anonymous excludes every NAMED volume
#
# `docker volume prune` is NOT equivalent and is never used here: with
# `--all` it takes unused named volumes on every Docker version, and a
# bare `prune` does so on Docker < 23. Verified on gmk 2026-09-11 —
# `docker volume ls` listed 8 volumes (5 anonymous, plus the named
# sibyl_sibyl-pgdata, sibyl-grafana-data and sibyl-prometheus-data) and
# the two filters together returned 1.
#
# ── AND WHY AGE MATTERS ───────────────────────────────────────────────
# `dangling=true` is a point-in-time read: a volume counts as dangling
# for as long as no container references it, which includes the window
# while a job is starting up. On a box taking 27-49 integration jobs a
# day, deleting a minutes-old volume could take one from a starting
# postgres — a cleanup causing the flake it exists to prevent. Anything
# this should reclaim was orphaned by a job that is long over (the job
# timeout is 50 minutes), so the default 2 h costs nothing.
#
# An UNREADABLE creation time counts as TOO YOUNG. On a destructive path
# the conservative direction is to skip: the volume is reconsidered on
# the next run, having cost one day of disk.
#
# Output: a final `RESULT seen=<n> removed=<n> too_young=<n>` line.
# Exit 0 unless the arguments are unusable.
set -uo pipefail

MIN_AGE_MIN="${DOCKER_VOL_MIN_AGE_MIN:-120}"
DRY_RUN="${DRY_RUN:-0}"

seen=0
removed=0
too_young=0

if ! command -v docker >/dev/null 2>&1; then
    echo "reap-anon-volumes: docker CLI not present — nothing to do" >&2
    echo "RESULT seen=0 removed=0 too_young=0"
    exit 0
fi

now_epoch=$(date -u +%s)

# Docker renders CreatedAt as RFC3339 with a numeric offset
# (2026-08-31T20:24:46-04:00). GNU date parses that directly; this
# script's host (gmk) is Linux, and the sibling disk_sweep.sh already
# requires GNU coreutils (`du -sb`, `df --output=`).
epoch_of() { date -u -d "$1" +%s 2>/dev/null; }

while IFS= read -r vol; do
    [ -n "$vol" ] || continue
    seen=$((seen + 1))

    created=$(timeout 10 docker volume inspect "$vol" --format '{{.CreatedAt}}' 2>/dev/null || true)
    age_min=-1
    if [ -n "$created" ]; then
        created_epoch=$(epoch_of "$created")
        if [ -n "$created_epoch" ]; then
            age_min=$(( (now_epoch - created_epoch) / 60 ))
        fi
    fi

    if [ "$age_min" -lt "$MIN_AGE_MIN" ]; then
        too_young=$((too_young + 1))
        echo "skip (age ${age_min}m < ${MIN_AGE_MIN}m): $vol"
        continue
    fi

    if [ "$DRY_RUN" = "1" ]; then
        echo "would remove (age ${age_min}m): $vol"
        removed=$((removed + 1))
        continue
    fi
    # Per-volume, not one batch `docker volume rm a b c`: a concurrent CI
    # job can attach a volume between the `ls` and the `rm`, and
    # per-volume means one refusal ("volume is in use") is skipped rather
    # than aborting the rest of the sweep.
    if timeout 30 docker volume rm "$vol" >/dev/null 2>&1; then
        removed=$((removed + 1))
        echo "removed (age ${age_min}m): $vol"
    else
        echo "refused (still in use?): $vol"
    fi
done < <(timeout 60 docker volume ls -q \
    --filter dangling=true \
    --filter label=com.docker.volume.anonymous 2>/dev/null || true)

echo "RESULT seen=${seen} removed=${removed} too_young=${too_young}"
exit 0
