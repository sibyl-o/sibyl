# shellcheck shell=bash
# Shared systemd target discovery — the ONE list of daemons a deploy touches.
#
# Why this file exists (2026-07-31)
# ---------------------------------
# There were FIVE mutually-inconsistent discovery mechanisms across
# deploy-local.sh, restart_stale_daemons.sh and deploy/rollback.sh. One of them
# carried a comment claiming it "mirrors the glob set in deploy/rollback.sh" —
# which was already false (5 globs + --state=active vs 6 + --all).
#
# That divergence is not cosmetic. An expert panel reviewing the 2026-07-31
# incident (a deploy that printed "Deploy complete" while every daemon kept
# running the previous day's code) named the governing constraint: a checker
# that discovers targets DIFFERENTLY from the actuator does not verify the
# actuator — it verifies a different set and reports green. That is exactly how
# the monitoring watchdog produced a false all-clear earlier the same week.
#
# So: the restart loop and the postcondition check must call the SAME function.
# Source this; do not re-implement.

# List running, PERSISTENT (non-oneshot, non-transient) sibyl-*.service units
# for one scope. Oneshot units re-exec on their own (timer-driven) and hold no
# stale code in memory, so they are skipped — only long-running daemons can go
# stale. TRANSIENT units (systemd-run) are skipped too: they have no installed
# definition to converge onto, and "restart" re-runs their command from
# scratch — on 2026-08-14 the post-merge hook swept sibyl-rsi-run3.service (a
# transient unit hosting the run-3 null suite) as a stale daemon and destroyed
# ~23 h × 12 cores of compute by relaunching it from rep 0.
#   $@ = systemctl scope args: `--user` for user scope, nothing for system.
# Exit: 0 = asked successfully (output may legitimately be EMPTY), 2 = COULD NOT ASK.
#
# The distinction is the point. `mapfile -t x < <(f)` swallows f's exit status
# entirely, so a scope whose query FAILED was indistinguishable from a scope
# with no running units — and the deploy would then certify a fleet it never
# saw half of. An earlier revision guarded only TOTAL discovery failure (zero
# units across both scopes); a PARTIAL failure — user scope fine, system scope
# erroring — still passed silently. That is the original incident one level
# down, so the status has to survive the call.
#
# Also note the old final line was `[ "${#out[@]}" -gt 0 ] && printf ...`, which
# returned 1 for a legitimately EMPTY scope — making "empty" and "broken"
# indistinguishable in the other direction too.
sibyl_list_persistent_units() {
    local -a scope=("$@")
    local u typ trans raw rc
    local -a out=()

    # `rc=0; ... || rc=$?` rather than a bare `rc=$?` on the next line. Both read
    # the same under the CURRENT caller, which invokes this inside `$( )` — and a
    # command substitution suppresses `set -e` for the callee's whole body, so
    # `rc=$?` is reached. Measured:
    #   f() { raw="$(false)"; rc=$?; echo reached; return 2; }
    #   out="$(f)"   -> prints "reached", rc 2      <- today's call site
    #   f            -> prints NOTHING, rc 1        <- set -e killed it at the assignment
    # So the documented "2 = COULD NOT ASK" contract held only by grace of how
    # the caller spelled the call: a future bare `sibyl_list_persistent_units`
    # would return systemctl's raw status instead, and a caller checking `-eq 2`
    # would read that as success. The `|| rc=$?` form is exempt from `set -e` by
    # construction, so the contract is now a property of this function rather
    # than of its call sites.
    rc=0
    raw="$(systemctl "${scope[@]}" list-units --type=service --state=running --no-legend 2>/dev/null)" || rc=$?
    if [ "$rc" -ne 0 ]; then
        return 2
    fi

    while IFS= read -r u; do
        [ -n "$u" ] || continue
        typ="$(systemctl "${scope[@]}" show "$u" -p Type --value 2>/dev/null || true)"
        [ "$typ" = "oneshot" ] && continue
        # An UNREADABLE property fails toward SKIPPING (panel of #1808 — the
        # first draft failed open, and its comment argued the wrong asymmetry):
        # a persistent unit wrongly skipped stays stale for ONE sweep and
        # converges on the next; a transient unit wrongly kept in scope gets
        # restarted and loses its compute — the incident itself. Loud on
        # stderr either way, so a systemd too old to answer produces 40 warn
        # lines per sweep, never a silent no-op.
        if trans="$(systemctl "${scope[@]}" show "$u" -p Transient --value 2>/dev/null)"; then
            if [ "$trans" = "yes" ]; then
                echo "systemd_targets: skipping transient $u (no installed definition — restart would re-run it from scratch)" >&2
                continue
            fi
        else
            echo "systemd_targets: cannot read Transient for $u — skipping it this sweep (fail toward NOT restarting)" >&2
            continue
        fi
        out+=("$u")
    done < <(
        printf '%s\n' "$raw" |
            # Glyph-agnostic: `list-units` prefixes a `●` on a failed unit's line
            # even with --no-legend, which shifts the name out of $1. A bare
            # `awk '{print $1}'` would capture the glyph and try to act on a
            # bogus "●.service". restart_stale_daemons.sh had the bare form and
            # never received the hardening deploy-local.sh got; this is the
            # merged, hardened version.
            awk '{for (i = 1; i <= NF; i++) if ($i ~ /\.service$/) {print $i; break}}' |
            grep -E '^sibyl-.*\.service$' | sort
    )
    [ "${#out[@]}" -gt 0 ] && printf '%s\n' "${out[@]}"
    return 0
}

# Would stopping this unit make it FLATTEN POSITIONS IN A SHARED ACCOUNT?
#
# Exit: 0 = unsafe to restart, 1 = safe, 2 = COULD NOT ASK.
#
# The hazard, reproduced live on 2026-07-30 during the Alpaca account cutover:
# the OCaml `paper-alpaca` engines all trade ONE shared broker account, and
# `graceful_shutdown` -> `flatten_positions` closes every `us_option` position
# the account returns — not the ones that engine owns. `trader.ml` syncs each
# engine's book from the FULL account list, so ownership does not exist yet
# (tracked as #7). An engine that was halted at pre-flight and owned nothing
# still placed two buy-to-close orders against a sibling's short puts. Both were
# cancelled by hand.
#
# Nine such engines are running today (sibyl-dx-paper + 8 sibyl-strat@*), so a
# convergence pass that SIGTERMs them is nine flatten attempts against one
# account. That is a live-order side effect from a deploy script, and it is the
# one failure in this file's blast radius that money can leak through.
#
# DERIVED, not a name list. `sibyl-strat@` is a template — instances are created
# by adding a config, and a hardcoded roster would silently fail to cover the
# next one. Two properties decide it:
#   * ExecStart runs the `paper-alpaca` subcommand -> it is one of those engines
#     (`serve`, the dx-kernel, holds no positions and is safe).
#   * KillSignal is SIGKILL -> `graceful_shutdown` never runs, so the flatten
#     cannot happen. This is exactly what the existing
#     `95-no-graceful-flatten.conf` drop-in does, which means the operator's
#     path to re-enabling convergence for a unit is to protect it the same way,
#     and this predicate notices automatically.
sibyl_unit_flattens_on_stop() {
    local unit="$1"; shift
    local -a scope=("$@")
    local exec_line kill_sig rc

    rc=0
    exec_line="$(systemctl "${scope[@]}" show "$unit" -p ExecStart --value 2>/dev/null)" || rc=$?
    [ "$rc" -ne 0 ] && return 2
    case "$exec_line" in
        *paper-alpaca*) ;;
        *) return 1 ;;
    esac

    rc=0
    kill_sig="$(systemctl "${scope[@]}" show "$unit" -p KillSignal --value 2>/dev/null)" || rc=$?
    [ "$rc" -ne 0 ] && return 2
    # systemd renders this as a name (SIGKILL) or a number (9) depending on
    # version; accept both rather than betting on one.
    case "$kill_sig" in
        SIGKILL|KILL|9) return 1 ;;
        *) return 0 ;;
    esac
}

# The SHA a running unit actually exec'd with, or "" if it cannot be read.
#
# Reads /proc/<MainPID>/environ rather than a health endpoint or a restart
# timestamp, for three reasons:
#   * systemd pins the environment at exec, so this is the build the process is
#     genuinely running — not what a stamp file currently claims.
#   * it works identically for Python and OCaml daemons, with no per-language
#     endpoint to build and keep in sync.
#   * ActiveEnterTimestamp has a false-FAILURE mode here: the post-merge hook can
#     legitimately restart a unit BEFORE a deploy starts, so a perfectly current
#     unit fails a naive "restarted after T0" check.
#
# Returns empty when MainPID is 0/unknown or /proc/<pid>/environ is unreadable
# (it is owner-or-root only). Callers MUST treat empty as "unverified", never as
# "stale" — see the three-bucket contract in deploy-local.sh.
# TOTAL BY CONSTRUCTION: status conveys nothing, stdout conveys everything.
#
# Every path ends `|| true` and the function always `return 0`. Its callers run
# under `set -euo pipefail`, and `got="$(sibyl_unit_build_sha ...)"` inherits the
# substitution's exit status — so ANY non-zero here kills the deploy MID-
# VERIFICATION: after the restarts, with no current/stale/unverified summary,
# and after pending-restart.json was already removed. Three real non-zero paths
# existed before this was made total:
#   * `sudo -n` denied -> pipefail makes the whole pipeline 1;
#   * a DUPLICATE SIBYL_BUILD_SHA line in environ (legal — systemd merges
#     Environment= and EnvironmentFile= entries) -> `sed` writes twice, `head -1`
#     exits, `sed` dies of SIGPIPE -> 141;
#   * TOCTOU: the pid exits between `[ -r ... ]` and the redirect (plausible
#     across 37 Restart=always units cycling) -> redirection failure.
sibyl_unit_build_sha() {
    local unit="$1"; shift
    local -a scope=("$@")
    local pid
    pid="$(systemctl "${scope[@]}" show "$unit" -p MainPID --value 2>/dev/null || true)"
    if [ -z "$pid" ] || [ "$pid" = "0" ]; then
        return 0
    fi
    # SIBYL_PROC_DIR is a test seam (default /proc): the fault-injection suite
    # must present a process environment, and macOS has no /proc at all —
    # without it the stale-daemon injection silently degrades to "unverified"
    # and would pass for the wrong reason.
    #
    # GATED on SIBYL_TESTING so it cannot be honored in production. A seam that
    # redirects where provenance is read from is a seam that can FABRICATE
    # `current`: anything exporting SIBYL_PROC_DIR into a deploy would point the
    # check at a directory of its choosing. Same reasoning as the ambient-DB
    # guard's two-condition arming — one stray env var must not be enough.
    local proc_dir="/proc"
    if [ "${SIBYL_TESTING:-}" = "1" ] && [ -n "${SIBYL_PROC_DIR:-}" ]; then
        proc_dir="$SIBYL_PROC_DIR"
    fi
    local environ="$proc_dir/$pid/environ"
    if [ -r "$environ" ]; then
        { tr '\0' '\n' < "$environ" 2>/dev/null || true; } |
            { sed -n 's/^SIBYL_BUILD_SHA=//p' || true; } | { head -1 || true; }
        return 0
    fi
    # System-scope units run as root; best-effort non-interactive sudo.
    { sudo -n cat "$environ" 2>/dev/null || true; } |
        { tr '\0' '\n' || true; } |
        { sed -n 's/^SIBYL_BUILD_SHA=//p' || true; } | { head -1 || true; }
    return 0
}

# Is this unit EXPECTED to report a build SHA?
#
# This is what stops "unverified" from being a success bucket. Derived from the
# unit's LOADED definition rather than a hardcoded list, so it stays correct as
# more units get wired — and, critically, it is false when the EnvironmentFile=
# line exists on disk but has not been daemon-reloaded into memory, which is
# exactly the state that would otherwise make every unit silently unverifiable.
# Exit: 0 = wired, 1 = genuinely not wired, 2 = COULD NOT ASK.
#
# The third code matters. The old form was `systemctl ... | grep -q ... || return 1`,
# which collapsed "no match" and "systemctl died" into the same answer — so a
# dbus hiccup mid-verification silently downgraded every wired unit to the
# passing bucket. Fail-open, in the one predicate the whole gate rests on.
#
# It is also NOT a pipeline any more. Under `pipefail`, `cmd | grep -q` returns
# non-zero when grep MATCHES and exits early enough to SIGPIPE cmd — i.e. the
# success case can report failure. The output here is ~100 bytes and would fit
# the pipe buffer in practice, but the construct is wrong and the fix is free.
#
# Substring match is deliberate. Verified against the live host, one entry per
# LINE, each rendered `PATH (ignore_errors=no)`:
#     /etc/sibyl/env (ignore_errors=no)
#     /etc/sibyl/alpaca-dx.env (ignore_errors=no)
# so a whole-line match (`grep -x`) would match nothing and send every wired
# unit to `unstamped` — the very bug this predicate exists to prevent. The `-`
# optional prefix is consumed by the unit parser into `ignore_errors=yes` and
# never appears in the path, so it cannot break the match either.
sibyl_unit_expects_build_sha() {
    local unit="$1"; shift
    local -a scope=("$@")
    local files rc
    files="$(systemctl "${scope[@]}" show "$unit" -p EnvironmentFiles --value 2>/dev/null)"
    rc=$?
    if [ "$rc" -ne 0 ]; then
        return 2
    fi
    case "$files" in
        *build.env*) return 0 ;;
        *) return 1 ;;
    esac
}
