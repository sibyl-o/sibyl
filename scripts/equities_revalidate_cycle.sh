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

# THE VERDICT'S ONLY OPERATOR SURFACE LIVES HERE, NOT IN `ExecStart=`.
#
# It used to be a case statement inside the unit, and systemd ate it. Two
# separate expansions, both measured on gmk against the RENDERED ExecStart
# (`systemctl --user show -p ExecStart`), not the unit file:
#
#   `%s`  -> `/usr/bin/zsh`   `%s` is the user-shell specifier; `%%` is the
#                             escape. The Slack text rendered as "/usr/bin/zsh
#                             Sibyl Equities revalidation /usr/bin/zsh on tag
#                             /usr/bin/zsh".
#   `$?`  -> ``               systemd's $VAR parser consumes it, because `?` is
#                             not a valid variable-name character (`$$` is the
#                             escape). `EXIT=$?` rendered as `EXIT=`, so the
#                             case statement fell to `*) error` and `exit $EXIT`
#                             became a bare `exit` -- EVERY verdict, including a
#                             genuine actuating HALT, reported to systemd as 0.
#
# Of 274 user units on gmk, this was the only one that put `$?` in an ExecStart.
# The second bug survived the first fix: the branch that corrected `%s` still
# wrote `EXIT=$?`, so a repaired invocation would still have reported nothing.
#
# Escaping it (`$$?`) would have worked. Moving it here is better, because a
# systemd `ExecStart=` string is not reachable by any test -- which is this
# script's whole reason for existing, and the reason the escaping bug went
# unnoticed: re-introducing `%s` leaves all of the unit-file tests green.
# Down here `$?` is just bash, and the payload is asserted by the suite.
_verdict_name() {
    case "$1" in
        "$EXIT_PASS")          echo "PASS" ;;
        "$EXIT_WARN")          echo "WARN" ;;
        "$EXIT_HALT")          echo "HALT" ;;
        "$EXIT_HALT_ADVISORY") echo "HALT-ADVISORY" ;;
        "$EXIT_BROKEN")        echo "BROKEN" ;;
        *)                     echo "UNMAPPED" ;;
    esac
}

notify_slack() {
    local code="$1" icon status payload
    case "$code" in
        "$EXIT_PASS") icon=":white_check_mark:"; status="PASS" ;;
        "$EXIT_WARN") icon=":warning:"; status="WARN" ;;
        "$EXIT_HALT") icon=":red_circle:"; status="HALT (sentinel written - trading stopped)" ;;
        "$EXIT_HALT_ADVISORY") icon=":large_orange_diamond:"; status="HALT ADVISORY (classified, NOT actuated - this gate wrote no sentinel; check the journal for the sentinel-state line before assuming trading continues)" ;;
        "$EXIT_BROKEN") icon=":wrench:"; status="BROKEN (NOT a verdict - the gate did not run, or its state claim could not be corroborated)" ;;
        *) icon=":question:"; status="error (unmapped exit $code)" ;;
    esac
    [[ -n "${SLACK_WEBHOOK_URL:-}" ]] || return 0
    # $TAG reaches us from argv and lands INSIDE a JSON string literal; a quote
    # or backslash in it would produce malformed JSON that Slack drops silently.
    local safe_tag=${TAG//\\/\\\\}
    safe_tag=${safe_tag//\"/\\\"}
    payload=$(printf '{"text":"%s Sibyl Equities revalidation %s on tag %s. See model_revalidations and dashboard."}' \
                     "$icon" "$status" "$safe_tag")
    # --max-time, because this runs inside a unit with TimeoutStartSec=3600 and
    # a hung webhook would convert a finished verdict into a timeout-kill. And
    # the failure is LOGGED rather than swallowed: while HALT_AUTHORITY is off
    # the page IS the halt, so "posted nothing and said nothing" is the one
    # outcome this function must never have.
    # rc captured, not read from `$?` after an `if !` — the negation makes `$?`
    # the status of the TEST, which is always 0 on the failure branch. The first
    # draft of this line logged "rc=0" for every failure.
    # --fail, because without it curl exits 0 on ANY HTTP response: a rotated
    # webhook's 404/410 or a Slack 5xx counted as a delivered page, so only
    # transport failures (rc 7/28) ever reached the 3->10 escalation below and
    # the common "URL answers, Slack rejects" case left the advisory with no
    # surface at all. With it an HTTP error is rc=22 and escalates like any other
    # failed page. (Round-3 panel, 4 legs; body is discarded, so plain --fail.)
    local rc=0
    curl -sS --fail --max-time 10 -o /dev/null -X POST \
         -H "Content-type: application/json" \
         --data "$payload" "$SLACK_WEBHOOK_URL" 2>/dev/null || rc=$?
    if (( rc != 0 )); then
        log "WARNING: Slack post failed (curl rc=$rc) — this verdict was not paged"
        return 1
    fi
}

# ONE EXIT POINT. Every branch below leaves through here, so the journal line,
# the page and the process status cannot disagree about what the verdict was.
#
# The line names ONLY this run's verdict. The unit used to echo the whole legend
# ("0=PASS, 1=WARN, 2=HALT, 3=HALT-ADVISORY, 10=BROKEN") on every exit, so the
# word BROKEN appeared in the output of a perfectly clean run — which is exactly
# the sort of thing an operator greps for at 3am. The legend lives in the header
# comment, where it is read once.
_finished=0

# THE ABORT PATH ALSO HAS TO REPORT.
#
# Moving the page out of ExecStart bought testability and cost one thing: the
# old `/bin/bash -c` wrapper posted on ANY outcome, because it ran after the
# script whatever the script did. Routing every page through `finish()` means a
# bash-level abort — `set -u` on a typo'd variable, an OOM kill, a `cp` that
# dies under `set -o pipefail` — skips the page entirely and leaves only a
# failed unit. That is a strictly worse operator surface than the bug this
# commit fixes, so the EXIT trap closes it: anything that leaves without
# reaching `finish()` pages BROKEN, which is exactly what it is.
_on_exit() {
    local rc=$?
    rm -f "${SNAP:-}" 2>/dev/null || true
    if (( _finished == 0 )); then
        log "BROKEN: exited without reaching a verdict (rc=$rc) — the runner aborted"
        notify_slack "$EXIT_BROKEN"
    fi
}
trap _on_exit EXIT

# A BLESSED VERDICT MUST ACTUALLY HAVE BEEN PAGED.
#
# The unit blesses exit 3 (`SuccessExitStatus=0 3`), because with the retired
# bands every quarterly fire lands there and a guaranteed failed unit teaches
# the operator to ignore failed units. The cost of that blessing is that the
# advisory verdict loses its second surface: a clean unit plus a dead webhook
# is a verdict nobody sees — the exact board #2010 shape the blessing had to
# argue past.
#
# So the fallback is restored precisely when the primary surface fails, instead
# of being held in reserve at the price of a quarterly false alarm: if a page
# was ATTEMPTED and FAILED on the advisory, the verdict escalates to BROKEN,
# which is unblessed and fails the unit. An UNCONFIGURED webhook is left alone —
# that is a deployment choice (the unit supplies one via EnvironmentFile), not a
# failure, and treating it as one would make every local run BROKEN.
finish() {
    local code="$1" paged=0
    _finished=1
    log "verdict exit=$code ($(_verdict_name "$code"))"
    notify_slack "$code" || paged=1
    if (( code == EXIT_HALT_ADVISORY && paged == 1 )); then
        log "BROKEN: the advisory verdict could not be paged, and exit 3 is"
        log "  blessed by the unit — so this verdict would have no surface at"
        log "  all. Escalating to BROKEN so the failed unit reports it instead."
        exit "$EXIT_BROKEN"
    fi
    exit "$code"
}

# PREFLIGHT. `--help` on the exact subcommand proves the path resolves before we
# depend on its exit code meaning anything. This is the check whose absence let a
# nonexistent command sit in a live unit for months.
if ! "$SIBYL_BIN" equities revalidate --help >/dev/null 2>&1; then
    log "BROKEN: '$SIBYL_BIN equities revalidate' is not invocable."
    log "  A renamed or missing subcommand exits 2, which is ALSO the HALT code,"
    log "  so this is reported as BROKEN rather than allowed to look like a verdict."
    finish "$EXIT_BROKEN"
fi

# Snapshot the sentinel's prior CONTENT so a PRE-EXISTING halt (from any source)
# is not mistaken for evidence that THIS run produced one.
#
# Content, not mtime. `stat -c %Y` is GNU-only and returns nothing on BSD/macOS,
# which silently emptied the "after" reading and reported a REAL halt as BROKEN —
# caught by running this script's own scenarios locally. A content compare is
# POSIX, and it also catches a same-second rewrite that an mtime check would miss.
SNAP="$(mktemp)"  # cleanup is handled by the EXIT trap above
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
    "$EXIT_PASS") log "PASS"; finish "$EXIT_PASS" ;;
    "$EXIT_WARN") log "WARN"; finish "$EXIT_WARN" ;;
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
            finish "$EXIT_BROKEN"
        fi
        if (( halt_existed == 1 && halt_now == 0 )); then
            log "BROKEN: HALT ADVISORY, but a pre-existing sentinel at $HALT_FILE was"
            log "  REMOVED during this run — an unexplained change to the very state"
            log "  this verdict claims not to touch."
            finish "$EXIT_BROKEN"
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
                finish "$EXIT_BROKEN"
            fi
        fi
        log "HALT CLASSIFIED, not actuated (CLI HALT_AUTHORITY is off). Triage manually."
        finish "$EXIT_HALT_ADVISORY"
        ;;
    "$EXIT_HALT")
        fresh=0
        if [[ -f "$HALT_FILE" ]]; then
            if (( halt_existed == 0 )); then
                fresh=1                      # nothing there before, something now
            elif (( snap_ok == 0 )); then
                log "BROKEN: a sentinel pre-existed but could not be read, so"
                log "  freshness is unprovable. Refusing to call this a verdict."
                finish "$EXIT_BROKEN"
            elif ! cmp -s "$SNAP" "$HALT_FILE"; then
                fresh=1                      # content changed during this run
            fi
        fi
        if (( fresh == 1 )); then
            log "HALT: verdict corroborated by a fresh sentinel at $HALT_FILE"
            finish "$EXIT_HALT"
        fi
        log "BROKEN: exit 2 but no fresh sentinel at $HALT_FILE."
        log "  A real HALT writes one before returning. Exit 2 without it means the"
        log "  command failed to run (Typer uses 2 for usage errors), not that the"
        log "  model decayed. NOT reporting a trading halt on this evidence."
        finish "$EXIT_BROKEN"
        ;;
    "$EXIT_BROKEN")
        # The CLI's OWN instrument-failure code, passed through rather than
        # falling into `*)`. Explicit so it is a contract, not a coincidence.
        log "BROKEN: the CLI reported an instrument failure (exit $rc) — no verdict"
        log "  was reached. This is NOT a decay reading and NOT a band."
        finish "$EXIT_BROKEN"
        ;;
    *) log "BROKEN: unexpected exit $rc"; finish "$EXIT_BROKEN" ;;
esac
