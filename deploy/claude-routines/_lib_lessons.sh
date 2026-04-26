# shellcheck shell=bash
# Bash helper for claude-routines: emit a structured lesson row at the
# end of every routine. Sourced (not exec'd) so the calling routine can
# build $ROUTINE_SUMMARY / $ROUTINE_DETAIL_JSON / $LESSON_DOMAIN as it
# runs and have a single-line emit at the bottom.
#
# Usage in a routine script:
#
#     source "$(dirname "$0")/_lib_lessons.sh"
#     # ... routine work ...
#     ROUTINE_SUMMARY="07-research-audit drained 3 AUDIT tickets, 0 errors"
#     ROUTINE_DETAIL_JSON='{"tickets_drained":3,"errors":0,"log_path":"'$LOG'"}'
#     LESSON_DOMAIN="meta"
#     emit_lesson_routine_outcome
#
# All variables are optional. If $ROUTINE_SUMMARY is empty, no lesson is
# written (silent skip). Failures NEVER abort the routine — lessons
# are best-effort observability, not a correctness path.

# Resolve the sibyl CLI binary. Production deploys use a pinned venv;
# falling back to PATH for tests + dev runs.
_SIBYL_BIN="${SIBYL_BIN:-/home/sibyl/sibyl/.venv/bin/sibyl}"
if [ ! -x "$_SIBYL_BIN" ] && command -v sibyl >/dev/null 2>&1; then
    _SIBYL_BIN="$(command -v sibyl)"
fi

# emit_lesson_routine_outcome: writes one kind=routine_outcome row.
# Reads the following env / shell variables:
#   - ROUTINE              (required: the routine filename basename, e.g. 07-research-audit)
#   - ROUTINE_SUMMARY      (required: one-line headline; skipped if empty)
#   - ROUTINE_DETAIL_JSON  (optional: JSON object string, default '{}')
#   - LESSON_DOMAIN        (optional: e.g. equities | crypto | meta | infra)
#   - LESSON_LINKS_JSON    (optional: JSON object pointing to canonical artifacts)
#   - LESSON_CONFIDENCE    (optional: 0..1)
emit_lesson_routine_outcome() {
    local summary="${ROUTINE_SUMMARY:-}"
    if [ -z "$summary" ]; then
        return 0
    fi
    local routine="${ROUTINE:-unknown}"
    local source_label="gmk:${routine}"
    local detail="${ROUTINE_DETAIL_JSON:-{\}}"
    local domain="${LESSON_DOMAIN:-}"
    local links="${LESSON_LINKS_JSON:-}"
    local confidence="${LESSON_CONFIDENCE:-}"

    # Build args. Avoid passing empty string flags so typer doesn't
    # treat "" as a literal value.
    local args=(
        lessons emit
        --source "$source_label"
        --kind routine_outcome
        --summary "$summary"
        --detail "$detail"
    )
    [ -n "$domain" ]     && args+=(--domain "$domain")
    [ -n "$links" ]      && args+=(--links "$links")
    [ -n "$confidence" ] && args+=(--confidence "$confidence")

    # Best-effort; never propagate failure to the caller.
    "$_SIBYL_BIN" "${args[@]}" >/dev/null 2>&1 || true
}

# emit_lesson_generic: write any kind, for routines that produce
# multiple lessons (e.g. 09-research-tournament might emit one
# routine_outcome plus N synthesis rows for round summaries).
# Args: 1=kind 2=summary [3=detail-json] [4=domain] [5=links-json]
emit_lesson_generic() {
    local kind="$1"
    local summary="$2"
    local detail="${3:-{\}}"
    local domain="${4:-}"
    local links="${5:-}"
    local routine="${ROUTINE:-unknown}"
    local args=(
        lessons emit
        --source "gmk:${routine}"
        --kind "$kind"
        --summary "$summary"
        --detail "$detail"
    )
    [ -n "$domain" ] && args+=(--domain "$domain")
    [ -n "$links" ]  && args+=(--links "$links")
    "$_SIBYL_BIN" "${args[@]}" >/dev/null 2>&1 || true
}
