#!/usr/bin/env bash
# Quarterly equities revalidation, with the instrument checked before it is trusted.
#
# WHY THIS IS A SCRIPT AND NOT AN ExecStart BLOB. It used to be ~20 lines of
# escaped bash inside `sibyl-equities-revalidate.service`, and it invoked
# `sibyl revalidate-equities` — a command that does not exist (the real one is
# `sibyl equities revalidate`). Two of its three flags did not exist either.
# Nothing could run it, so nothing caught it; a systemd `ExecStart=` string is
# not reachable by any test. Moving it here makes the invocation assertable.
#
# THE DECOUPLING THIS EXISTS FOR. `sibyl equities revalidate` exits 2 to mean
# HALT — a real verdict that stops live trading. Typer ALSO exits 2 for "no such
# command". So a broken invocation and a decision to stop trading were the same
# observation, and the unit's case statement rendered both as ":red_circle:
# HALT" in Slack. The alarm reported a halt that never happened: the sentinel is
# written by the CLI, which never ran.
#
# An exit code alone cannot carry that distinction, so this does not ask it to.
# A genuine HALT leaves EVIDENCE — the `halt.json` sentinel the Festina executor
# reads. Exit 2 WITH a freshly written sentinel is a verdict; exit 2 WITHOUT one
# is a broken instrument. That is the repo's standing rule applied to a runner:
# corroborate the alarm against the state it claims to describe.
#
# Exit codes (this script's own, deliberately distinct from the CLI's):
#     0  PASS
#     1  WARN
#     2  HALT     — verdict corroborated by a fresh sentinel
#     3  ADVISORY — HALT classified but deliberately not actuated (the CLI's
#                   HALT_ACTUATES is off; a single retrain draw is too noisy to
#                   stop the book). Pages; writes no sentinel; expects none.
#    10  BROKEN   — the instrument could not run, or claimed HALT without evidence
set -uo pipefail

EXIT_PASS=0
EXIT_WARN=1
EXIT_HALT=2
EXIT_HALT_ADVISORY=3
EXIT_BROKEN=10

SIBYL_BIN="${SIBYL_BIN:-/home/sibyl/sibyl/.venv/bin/sibyl}"
HALT_FILE="${SIBYL_HALT_FILE:-/tmp/sibyl-dx/halt.json}"
TAG="${1:-quarterly_$(date -u +%Y%m%d)}"

log() { echo "[equities-revalidate] $*"; }

# PREFLIGHT. `--help` on the exact subcommand proves the path resolves before we
# depend on its exit code meaning anything. This is the check whose absence let a
# nonexistent command sit in a live unit for months.
if ! "$SIBYL_BIN" equities revalidate --help >/dev/null 2>&1; then
    log "BROKEN: '$SIBYL_BIN equities revalidate' is not invocable."
    log "  A renamed or missing subcommand exits 2, which is ALSO the HALT code,"
    log "  so this is reported as BROKEN rather than allowed to look like a verdict."
    exit "$EXIT_BROKEN"
fi

# Snapshot the sentinel's prior CONTENT so a PRE-EXISTING halt (from any source)
# is not mistaken for evidence that THIS run produced one.
#
# Content, not mtime. `stat -c %Y` is GNU-only and returns nothing on BSD/macOS,
# which silently emptied the "after" reading and reported a REAL halt as BROKEN —
# caught by running this script's own scenarios locally. A content compare is
# POSIX, and it also catches a same-second rewrite that an mtime check would miss.
SNAP="$(mktemp)"
trap 'rm -f "$SNAP"' EXIT
# THREE STATES, NOT TWO. "the file existed" and "I could snapshot it" are
# different facts, and conflating them creates a FALSE HALT: if the file is
# present but unreadable, `cp` fails, `halt_existed` stays 0, and a later
# `[[ -f ]]` then reads as "nothing before, something now" — reporting a halt
# for a run that wrote nothing. Unprovable freshness must be BROKEN, which is
# the same rule this script applies to the exit code.
halt_existed=0
snap_ok=0
if [[ -f "$HALT_FILE" ]]; then
    halt_existed=1
    cp "$HALT_FILE" "$SNAP" 2>/dev/null && snap_ok=1
fi

log "starting tag=$TAG"
"$SIBYL_BIN" equities revalidate --tag "$TAG"
rc=$?
log "cli exit=$rc"

case "$rc" in
    "$EXIT_PASS") log "PASS"; exit "$EXIT_PASS" ;;
    "$EXIT_WARN") log "WARN"; exit "$EXIT_WARN" ;;
    "$EXIT_HALT_ADVISORY")
        # Correctly expects NO sentinel — actuation is off by design, so
        # demanding corroboration here would invert the check.
        log "HALT CLASSIFIED, not actuated (CLI HALT_ACTUATES is off). Triage manually."
        exit "$EXIT_HALT_ADVISORY"
        ;;
    "$EXIT_HALT")
        fresh=0
        if [[ -f "$HALT_FILE" ]]; then
            if (( halt_existed == 0 )); then
                fresh=1                      # nothing there before, something now
            elif (( snap_ok == 0 )); then
                log "BROKEN: a sentinel pre-existed but could not be read, so"
                log "  freshness is unprovable. Refusing to call this a verdict."
                exit "$EXIT_BROKEN"
            elif ! cmp -s "$SNAP" "$HALT_FILE"; then
                fresh=1                      # content changed during this run
            fi
        fi
        if (( fresh == 1 )); then
            log "HALT: verdict corroborated by a fresh sentinel at $HALT_FILE"
            exit "$EXIT_HALT"
        fi
        log "BROKEN: exit 2 but no fresh sentinel at $HALT_FILE."
        log "  A real HALT writes one before returning. Exit 2 without it means the"
        log "  command failed to run (Typer uses 2 for usage errors), not that the"
        log "  model decayed. NOT reporting a trading halt on this evidence."
        exit "$EXIT_BROKEN"
        ;;
    *) log "BROKEN: unexpected exit $rc"; exit "$EXIT_BROKEN" ;;
esac
