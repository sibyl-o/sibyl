# shellcheck shell=bash
# The ONE writer of this deploy's build provenance.
#
# Why this file exists (2026-08-01)
# ---------------------------------
# Two paths converge daemons onto new code: `deploy-local.sh` (the deliberate
# deploy) and `restart_stale_daemons.sh` (the post-merge hook). Only the first
# wrote the stamp, so the second restarted daemons onto NEW code while
# `build.env` still carried the PREVIOUS sha — and because systemd pins
# `EnvironmentFile=` at exec, every one of those processes then reported the
# wrong build for its whole lifetime, in the exact ledger the 2026-08-19 look
# reads. A provenance field that is confidently wrong is worse than one that is
# absent: `build_sha()` returns None honestly, but a stale stamp lies.
#
# Two writers of one artifact drift. One function, called by both.
#
# ATOMIC by write-then-rename: a daemon can be exec'ing at any moment, and a
# half-written build.env would either fail to parse or, worse, parse to a
# truncated sha. The rename is the publish step.

# sibyl_write_build_provenance <repo-root> [uv_lock_sha256]
#
# Writes data/deploy/{build.env,build_stamp.json} and echoes the sha.
# Returns non-zero if anything failed to write — callers MUST check, because
# proceeding to restart daemons after a failed stamp write is how the wrong-sha
# state above is created.
#
# The two artifacts are NOT interchangeable and the difference is load-bearing:
#   build.env        pinned by systemd at exec, so it describes what a process
#                    IS running. Cannot over-claim.
#   build_stamp.json read at call time by src/sibyl/build.py for processes with
#                    no env injected, so a stale daemon reading a fresh file
#                    reports the NEW sha while running the old code. It CAN
#                    over-claim, which is why the postcondition reads
#                    /proc/<pid>/environ and never this file.
sibyl_write_build_provenance() {
    local root="$1"
    local uv_lock="${2:-}"
    local sha dir

    # Sha resolution failure is a WRITER failure (round-7 panel, unanimous):
    # a stamp confidently claiming sha="unknown" with exit 0 is a lying
    # provenance record — both callers already treat writer failure as fatal,
    # so failing here is free and leaves the previous honest stamp in place.
    sha="$(git -C "$root" rev-parse HEAD 2>/dev/null)" || return 1
    [ -n "$sha" ] || return 1
    dir="$root/data/deploy"
    mkdir -p "$dir" || return 1

    printf 'SIBYL_BUILD_SHA=%s\n' "$sha" > "$dir/build.env.tmp" || return 1
    mv -f "$dir/build.env.tmp" "$dir/build.env" || return 1

    printf '{"sha": "%s", "synced_at": "%s", "uv_lock_sha256": "%s"}\n' \
        "$sha" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$uv_lock" \
        > "$dir/build_stamp.json.tmp" || return 1
    mv -f "$dir/build_stamp.json.tmp" "$dir/build_stamp.json" || return 1

    printf '%s\n' "$sha"
}
