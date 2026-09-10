#!/usr/bin/env bash
# SessionStart(startup|resume|compact) hook: the hooks' HEARTBEAT, and — on a
# compaction only — the re-injection of MEMORY.md + today's handoff.
#
# TWO JOBS, deliberately in one hook.
#
# 1. HEARTBEAT (startup|resume only). One row
#    {ts, hook: session_guards, predicate: session:loaded, command: "",
#    outcome: ok, source: startup|resume} written by the bash-only appender.
#    Without it the telemetry cannot tell "the hooks fired and nothing tripped"
#    from "the hooks were never installed in this session" — every other row is
#    a failure, so silence is ambiguous. It is deliberately NOT outcome
#    "blocked", so #2170's block-only fold ignores it (panel round 2, R20).
#    Round 3 (T15/O1) pinned two things: it carries the SAME schema as every
#    enforcement row (it used to emit an `event` key and no `predicate`, a second
#    schema in one file), and it does NOT fire on a compaction — a compaction is
#    not a new session, and the re-injection below is its own evidence.
# 2. RE-INJECTION (source == compact only), below.
#
# WHY (transcript forensics 2026-09-08/09): one auto-compaction at 15:28:57Z
# evicted MEMORY.md; it was never re-Read; every later `Edit` on it returned
# "file state is current in your context — no need to Read it back", which was
# FALSE — the Read had been dropped. Four lessons were written into a file the
# session could no longer see. The panel's verdict: that is a tool bug, and a
# tool bug is fixed with a hook that performs the Read, not a paragraph asking
# for one. This hook IS that Read.
#
# Emits (plain-text stdout → added to Claude's context by SessionStart):
#   1. one RE-INJECTED line, first, so it survives even if the rest is skimmed;
#   2. the HEAD of MEMORY.md (first 6 KB + a truncation line if larger). The
#      head, deliberately: this project's index is NEWEST-FIRST at the top, so
#      the head IS the live part. A test pins that convention, because the
#      choice is only correct while it holds (round 2, R11 / X3).
#   3. ONE handoff file from <project>/.claude/handoff/<today>/ (2.5 KB),
#      chosen by a STABLE preference, not by mtime — after a panel round the
#      newest file is the 70 KB raw dump: progress.md → newest *_record.md →
#      newest .md of at most 10 KB. The size cap applies at EVERY step
#      (round 2, R11): a *_record.md over HANDOFF_MAX_BYTES is skipped like any
#      other oversized candidate, and progress.md — which is APPENDED to, so
#      its head is the oldest 2.5 KB of a running log — is injected as its
#      TAIL when it exceeds the cap, marked [tail].
#   Total output ≤ 9,500 BYTES (TOTAL_CAP; `head -c` counts bytes, not
#   characters — the comment used to say characters, R21).
#   Panel round 1 (A12): one leg reports Claude Code caps plain hook stdout at
#   ~10,000 characters and spills the rest to a file — UNVERIFIED against the
#   docs at fold time; the budget is designed to it regardless, because a
#   25 KB emission that arrives as a file path is not a Read.
#
# Resolution (derived, never hardcoded): MEMORY.md lives at
# $CLAUDE_CONFIG_DIR/projects/<slug>/memory/MEMORY.md (~/.claude by default)
# where <slug> is the project dir with every non-alphanumeric byte → "-". A
# worktree's slug is tried first, then the MAIN checkout's (that is where
# auto-memory actually lives). Overrides for tests: SIBYL_MEMORY_DIR,
# SIBYL_HANDOFF_ROOT, SIBYL_TODAY.
#
# The source guard (skip unless the payload's "source" is "compact") is jq-free:
# jq when present, else a grep over the raw JSON — the matcher already scopes
# this hook; the guard only survives a misregistration.
#
# Hooks registered for one event run in PARALLEL, not in settings order: the
# two unmatched SessionStart hooks (session_start_assert, show_recent_plans)
# run alongside this one on a compaction and none of the three may depend on
# another's output.
#
# Fails OPEN: any error → exit 0 with a one-line stderr note. Never blocks.
# Bypass: SIBYL_COMPACT_REINJECT_DISABLE=1.
set -uo pipefail

if [[ -n "${SIBYL_COMPACT_REINJECT_DISABLE:-}" ]]; then
    exit 0
fi

# All four are BYTES: every cap below is enforced with `head -c` / `tail -c`.
MEMORY_CAP=6144        # 6 KB — the newest-first HEAD of the index
HANDOFF_CAP=2560       # 2.5 KB of the chosen handoff file
HANDOFF_MAX_BYTES=10240  # over this a candidate is a raw dump: skipped, or tailed
TOTAL_CAP=9500         # hard ceiling on everything this hook emits

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
# shellcheck source=/dev/null
if [[ -r "$here/_claude_hook_log.sh" ]]; then
    . "$here/_claude_hook_log.sh"
else
    hook_log_event() { :; }
    HOOK_OUTCOME_OK="ok"
fi

payload=""
if [[ ! -t 0 ]]; then
    payload=$(cat 2>/dev/null || true)
fi

# One string field out of the payload: jq when it is present and working, else a
# grep over the raw JSON. Neither is a full parser; both are enough for a flat
# string field, and the fallback exists because a broken jq must not silently
# turn a guard into "always".
json_field() {
    local name="$1" value=""
    [[ -z "$payload" ]] && return 0
    if command -v jq >/dev/null 2>&1; then
        value=$(printf '%s' "$payload" | jq -r --arg k "$name" '.[$k] // empty' 2>/dev/null || true)
    fi
    if [[ -z "$value" ]]; then
        value=$(printf '%s' "$payload" \
            | grep -oE "\"$name\"[[:space:]]*:[[:space:]]*\"[^\"]*\"" 2>/dev/null \
            | head -n 1 \
            | sed -E 's/.*:[[:space:]]*"([^"]*)"$/\1/' || true)
    fi
    printf '%s' "$value"
}

src=$(json_field source)
payload_cwd=$(json_field cwd)

# The project dir is the payload's `cwd` FIRST — the harness says where the
# session actually runs, and $CLAUDE_PROJECT_DIR can point at a different
# checkout entirely (Grok, R21; the same ordering _claude_hook_common.project_dir
# uses). Everything derived below — the slug, the memory dir, the log path —
# follows from this one choice.
proj="${payload_cwd:-${CLAUDE_PROJECT_DIR:-$(pwd -P)}}"
config_dir="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"

# ── 1. the heartbeat: a SESSION began or resumed ────────────────────
# One row per startup|resume, and deliberately NOT on a compaction: a compaction
# is not a new session, and the re-injection below is its own evidence. It is one
# row per EVENT, not per session — a session resumed five times writes five rows,
# so anything counting rows as sessions over-counts (round 3, T15).
if [[ "$src" == "startup" || "$src" == "resume" ]]; then
    HOOK_LOG_PROJECT_DIR="$proj" \
        hook_log_event session_guards session:loaded "$HOOK_OUTCOME_OK" "$src"
fi

# Defensive: if the payload names a source and it is not the compaction event,
# emit nothing (the matcher now admits startup|resume|compact; only a compaction
# needs the re-read).
if [[ -n "$src" && "$src" != "compact" ]]; then
    exit 0
fi

slug() { printf '%s' "$1" | sed -E 's/[^A-Za-z0-9]/-/g'; }

main_checkout=""
if command -v git >/dev/null 2>&1; then
    _common=$(git -C "$proj" rev-parse --git-common-dir 2>/dev/null || true)
    if [[ -n "$_common" ]]; then
        [[ "$_common" != /* ]] && _common="$proj/$_common"
        main_checkout=$(cd "$_common" 2>/dev/null && cd .. && pwd -P || true)
    fi
fi

# ── MEMORY.md ──────────────────────────────────────────────────────
memory_file=""
if [[ -n "${SIBYL_MEMORY_DIR:-}" ]]; then
    memory_file="$SIBYL_MEMORY_DIR/MEMORY.md"
else
    for root in "$proj" "$main_checkout"; do
        [[ -z "$root" ]] && continue
        cand="$config_dir/projects/$(slug "$root")/memory/MEMORY.md"
        if [[ -f "$cand" ]]; then memory_file="$cand"; break; fi
    done
fi

# ── today's handoff file: stable preference, never "newest by mtime" ──
today="${SIBYL_TODAY:-$(date +%F)}"
handoff_dir=""
if [[ -n "${SIBYL_HANDOFF_ROOT:-}" ]]; then
    handoff_dir="$SIBYL_HANDOFF_ROOT/$today"
else
    for root in "$proj" "$main_checkout"; do
        [[ -z "$root" ]] && continue
        if [[ -d "$root/.claude/handoff/$today" ]]; then handoff_dir="$root/.claude/handoff/$today"; break; fi
    done
fi

file_size() { wc -c < "$1" 2>/dev/null | tr -d ' ' || echo 0; }

pick_handoff() {
    # Prints "<path>\t<head|tail>".
    #   1. progress.md — ALWAYS preferred (it is the running record), but over
    #      HANDOFF_MAX_BYTES it is injected as its TAIL: a running log is
    #      APPENDED to, so its head is the OLDEST 2.5 KB, which is exactly the
    #      wrong slice (round 2, R11 — a 40 KB progress.md was injecting its
    #      first 2.5 KB).
    #   2. newest *_record.md ≤ HANDOFF_MAX_BYTES — a record is a document, so
    #      its HEAD is the meaningful part; an oversized one is skipped, not
    #      tailed. The cap applies here too: before R11 a 70 KB file named
    #      *_record.md won outright.
    #   3. newest .md ≤ HANDOFF_MAX_BYTES.
    local dir="$1" f
    if [[ -f "$dir/progress.md" ]]; then
        if [[ "$(file_size "$dir/progress.md")" -gt "$HANDOFF_MAX_BYTES" ]]; then
            printf '%s\t%s\n' "$dir/progress.md" tail
        else
            printf '%s\t%s\n' "$dir/progress.md" head
        fi
        return 0
    fi
    # ls -t is portable across BSD/GNU; names have no newlines here.
    while IFS= read -r f; do
        [[ -f "$f" ]] || continue
        if [[ "$(file_size "$f")" -le "$HANDOFF_MAX_BYTES" ]]; then
            printf '%s\t%s\n' "$f" head
            return 0
        fi
    done < <(ls -t "$dir"/*_record.md 2>/dev/null || true)
    while IFS= read -r f; do
        [[ -f "$f" ]] || continue
        if [[ "$(file_size "$f")" -le "$HANDOFF_MAX_BYTES" ]]; then
            printf '%s\t%s\n' "$f" head
            return 0
        fi
    done < <(ls -t "$dir"/*.md 2>/dev/null || true)
    return 1
}

emit() {
    local now_iso size chosen hsize picked mode
    now_iso=$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date)
    echo "RE-INJECTED AFTER COMPACTION at ${now_iso} — the harness's \"file state is current\" claim after an Edit is FALSE for files whose Read was evicted; Read before Edit."
    echo ""

    if [[ -n "$memory_file" && -f "$memory_file" ]]; then
        size=$(file_size "$memory_file")
        echo "--- MEMORY.md (${memory_file}, ${size} bytes; newest-first, head shown) ---"
        head -c "$MEMORY_CAP" "$memory_file" 2>/dev/null || true
        echo ""
        if [[ "${size:-0}" -gt "$MEMORY_CAP" ]]; then
            echo "[TRUNCATED: showed the first ${MEMORY_CAP} of ${size} bytes — Read the file for the rest]"
        fi
        echo "--- end MEMORY.md ---"
    else
        echo "[compact-reinject] MEMORY.md not found (looked under $config_dir/projects/<slug>/memory/)" >&2
    fi

    if [[ -n "$handoff_dir" && -d "$handoff_dir" ]]; then
        picked=$(pick_handoff "$handoff_dir" || true)
        chosen="${picked%%$'\t'*}"
        mode="${picked##*$'\t'}"
        if [[ -n "$chosen" && -f "$chosen" ]]; then
            hsize=$(file_size "$chosen")
            echo ""
            if [[ "$mode" == "tail" ]]; then
                # A running record APPENDS, so its newest 2.5 KB is the live part.
                echo "--- handoff: ${chosen} [tail] (last ${HANDOFF_CAP} of ${hsize} bytes) ---"
                tail -c "$HANDOFF_CAP" "$chosen" 2>/dev/null || true
            else
                echo "--- handoff: ${chosen} (first ${HANDOFF_CAP} of ${hsize} bytes) ---"
                head -c "$HANDOFF_CAP" "$chosen" 2>/dev/null || true
            fi
            echo ""
            echo "--- end handoff ---"
        fi
    fi
}

emit | head -c "$TOTAL_CAP"

exit 0
