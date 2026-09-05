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
# Exit codes (this script's own):
#     0  PASS
#     1  WARN
#     2  HALT     — verdict corroborated by a fresh sentinel
#     3  ADVISORY — HALT classified but deliberately not actuated (the CLI's
#                   HALT_AUTHORITY is off; a single retrain draw is too noisy to
#                   stop the book). Pages; writes no sentinel; expects none.
#    10  BROKEN   — the instrument could not run, could not be believed, or
#                   claimed HALT without evidence
#
# HOW THE CLI'S CODES MAP HERE:
#     CLI  0 / 1 / 3  -> pass through, with 3's state claim verified (below)
#     CLI  2          -> 2 only if a FRESH sentinel corroborates it, else 10
#     CLI 10          -> 10. The CLI has its own BROKEN code now (a missing or
#                        malformed metadata.json, a failed retrain, an unhandled
#                        crash). Those used to exit 2 and were rescued only by
#                        the sentinel check above — an accident that would have
#                        evaporated the moment HALT_AUTHORITY was re-armed. The
#                        value is shared on purpose: one vocabulary, not two.
#     anything else   -> 10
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
        # Correctly does NOT demand a FRESH sentinel — actuation is off by
        # design, so requiring corroboration here would invert the check.
        #
        # But "no sentinel is demanded" is not "the sentinel state was checked",
        # and the unit renders this code to Slack. The advisory branch makes one
        # narrow, verifiable claim: THIS RUN wrote nothing and left the executor
        # untouched. So verify exactly that against the snapshot taken before the
        # CLI ran — the same corroborate-the-alarm-against-the-state rule the
        # exit-2 branch applies, pointed at the claim this branch actually makes.
        halt_now=0
        [[ -f "$HALT_FILE" ]] && halt_now=1

        # A CHANGE falsifies the claim -> BROKEN. Not because the verdict is
        # wrong (it is still in the journal above and in model_revalidations),
        # but because "classified, not actuated" describes a state that no longer
        # holds, and this script exists to refuse reports it cannot corroborate.
        if (( halt_existed == 0 && halt_now == 1 )); then
            log "BROKEN: HALT ADVISORY, but a sentinel APPEARED at $HALT_FILE during"
            log "  this run. The advisory contract is 'this gate wrote nothing and the"
            log "  executor is untouched'; that claim is now false. Not reporting it as"
            log "  the routine advisory verdict."
            exit "$EXIT_BROKEN"
        fi
        if (( halt_existed == 1 && halt_now == 0 )); then
            log "BROKEN: HALT ADVISORY, but a pre-existing sentinel at $HALT_FILE was"
            log "  REMOVED during this run — an unexplained change to the very state"
            log "  this verdict claims not to touch."
            exit "$EXIT_BROKEN"
        fi
        if (( halt_existed == 1 && halt_now == 1 )); then
            if (( snap_ok == 0 )); then
                # NOT broken, and the asymmetry with the exit-2 branch is
                # deliberate. There, an unreadable sentinel makes a HALT CLAIM
                # unprovable, so refusing it withholds an assertion. Here the
                # advisory verdict stands on its own arithmetic and does not rest
                # on this file at all; calling it BROKEN would SUPPRESS a reading
                # — the failure mode of board #2010, where a blessed exit code
                # made a real verdict look clean for three days.
                log "UNVERIFIED: a sentinel pre-existed at $HALT_FILE but could not be"
                log "  read, so 'unchanged during this run' is unprovable. The advisory"
                log "  verdict stands. A foreign halt may be stopping Festina right now."
            elif cmp -s "$SNAP" "$HALT_FILE"; then
                log "NOTE: a sentinel pre-existed at $HALT_FILE and is UNCHANGED. This"
                log "  gate did not write it and did not touch it — but TRADING IS NOT"
                log "  CONTINUING while it is there. Clear it separately; it is not this"
                log "  verdict's to clear."
            else
                log "BROKEN: HALT ADVISORY, but the pre-existing sentinel at $HALT_FILE"
                log "  CHANGED during this run. The advisory contract is 'this gate wrote"
                log "  nothing'; that claim is now false."
                exit "$EXIT_BROKEN"
            fi
        fi
        log "HALT CLASSIFIED, not actuated (CLI HALT_AUTHORITY is off). Triage manually."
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
    "$EXIT_BROKEN")
        # The CLI's OWN instrument-failure code, passed through rather than
        # falling into `*)`. Explicit so it is a contract, not a coincidence.
        log "BROKEN: the CLI reported an instrument failure (exit $rc) — no verdict"
        log "  was reached. This is NOT a decay reading and NOT a band."
        exit "$EXIT_BROKEN"
        ;;
    *) log "BROKEN: unexpected exit $rc"; exit "$EXIT_BROKEN" ;;
esac
