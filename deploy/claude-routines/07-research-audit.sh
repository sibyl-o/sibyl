#!/usr/bin/env bash
# Research-loop AUDIT routine — drains one AUDIT ticket per invocation.
#
# Cron: weeknights at 02:00 LOCAL time (America/New_York on gmk). NOTE:
# an older version of this header said "02:00 UTC (22:00 ET)" — that was
# wrong. gmk's cron evaluates schedule fields in the machine's LOCAL
# timezone, so the `0 2 * * 1-5` line in crontab.txt fires at 02:00 ET,
# not 22:00 ET. The schedule value itself is deliberately unchanged here
# (retune the crontab.txt fields separately if a different local hour is
# wanted). Runs alongside 08-hypothesis (Tue/Thu 03:00 local) for
# concurrency=2 on overlap nights. Each invocation is single-threaded;
# FOR UPDATE SKIP LOCKED in the queue prevents two routines (or one
# routine on two boxes) from claiming the same ticket.
#
# Isolation (2026-08): ALL claude edit / branch / commit / PR work happens
# in a THROWAWAY git worktree under $WORKTREE_ROOT — never in the shared
# /home/sibyl/sibyl checkout. The prod checkout's pre-commit session guard
# forbids commits from the main checkout (correctly so); the old in-place
# flow branched and edited the prod checkout, had its commit blocked, and
# stranded uncommitted claude edits as dirty drift on main every night —
# while the still-claimed ticket was re-claimed nightly. Now:
#   * the worktree is based on origin/main (local main as offline fallback),
#   * commits happen IN the worktree (the session guard allows worktree
#     commits), `gh pr create` runs FROM the worktree (repo convention),
#   * the worktree is removed on success AND in the EXIT trap on failure,
#   * a claimed ticket that cannot complete is failed-with-retry (budget-
#     capped by ResearchQueue: dead-letters at max_retries) instead of
#     being left claimed forever.
# The main checkout is never branched, never edited, never committed in.
#
# Auto-PR policy: claude self-classifies findings by risk. LOW-risk
# findings (formatting, type hints, dead code, docstring fixes,
# NaN handling that doesn't change semantics) get a PR opened via
# `gh pr create`. HIGH-risk findings (lookahead bias, point-in-time
# violations, leakage, exception-swallowing in trading paths) stay as
# digest entries for human review only.
#
# Cost: claude --print invocation per ticket. With Anthropic Max plan
# this counts against the rolling 5-hour quota (shared with Mac dev),
# in the overnight window so user's working hours stay snappy.

set -euo pipefail

export PATH="$HOME/.local/bin:/home/sibyl/.nvm/versions/node/v24.15.0/bin:$PATH"
export ROUTINE=07-research-audit

MAIN_CHECKOUT=/home/sibyl/sibyl

# Worktrees live on real disk, NOT /tmp — gmk /tmp is tmpfs and wiped on
# reboot, which would orphan git's worktree metadata mid-run.
WORKTREE_ROOT="${RESEARCH_AUDIT_WORKTREE_ROOT:-/home/sibyl/.cache/sibyl-routines/worktrees}"

# Pinned prod venv for the claude_invoke calls that run with cwd = the
# worktree: `uv run` there would resolve the WORKTREE as a project and
# build a fresh venv. The main venv's editable sibyl install is only used
# for invoker plumbing, not the audited target code.
PYBIN="${SIBYL_PYBIN:-$MAIN_CHECKOUT/.venv/bin/python}"
[ -x "$PYBIN" ] || PYBIN="$(command -v python3)"

LOGDIR=/home/sibyl/claude-routines/logs
mkdir -p "$LOGDIR"
LOG="$LOGDIR/$ROUTINE-$(date -u +%FT%H%M%S).log"

cd "$MAIN_CHECKOUT"

# IPv4-first DNS for Telegram api (NucBox IPv6 → external times out).
export NODE_OPTIONS="--dns-result-order=ipv4first"

log() { printf '[%s] %s\n' "$(date -u +%FT%T)" "$*" | tee -a "$LOG"; }

# shellcheck disable=SC1091
source "$(dirname "$0")/_lib_lessons.sh"

WORKTREE=""
TICKET_ID=""
TICKET_RESOLVED=0

_remove_worktree() {
    [ -n "$WORKTREE" ] && [ -e "$WORKTREE" ] || return 0
    # Guard Rule 0: never remove the worktree you're inside. The parent
    # shell never cds into it (worktree ops use `git -C` / subshells), but
    # belt-and-suspenders: pin cwd outside before removing.
    cd "$MAIN_CHECKOUT" 2>/dev/null || cd /
    git -C "$MAIN_CHECKOUT" worktree remove --force "$WORKTREE" >>"$LOG" 2>&1 \
        || { rm -rf "$WORKTREE"; git -C "$MAIN_CHECKOUT" worktree prune >>"$LOG" 2>&1 || true; }
}

# EXIT trap: (a) the throwaway worktree is removed on EVERY exit path;
# (b) a claimed-but-unresolved ticket is failed-with-retry so a wedged
# ticket can't sit claimed forever and retry-loop silently for weeks.
# Replaces the old _restore_main_checkout trap — nothing here touches the
# main checkout's branch or working tree.
_cleanup() {
    local rc=$?
    _remove_worktree
    if [ "$rc" -ne 0 ] && [ -n "$TICKET_ID" ] && [ "$TICKET_RESOLVED" != "1" ]; then
        uv run sibyl research queue fail "$TICKET_ID" \
            --error "07-research-audit exited rc=$rc before resolving the ticket; see $LOG" \
            --retry >>"$LOG" 2>&1 || true
    fi
}
trap _cleanup EXIT

# ─── 1. Claim a ticket ────────────────────────────────────────────────
log "claiming next AUDIT ticket"
TICKET_JSON=$(uv run sibyl research queue claim --kind AUDIT --json 2>/dev/null) || EXIT=$?
EXIT=${EXIT:-0}
if [ "$EXIT" = "99" ]; then
    log "no AUDIT tickets queued — exiting clean"
    exit 0
fi
if [ "$EXIT" -ne 0 ]; then
    log "ERROR: claim failed with exit $EXIT"
    exit 1
fi

TICKET_ID=$(echo "$TICKET_JSON" | jq -r '.ticket_id')
PAYLOAD=$(echo "$TICKET_JSON" | jq -c '.payload')
TARGET=$(echo "$PAYLOAD" | jq -r '.path // "src/sibyl/"')

log "claimed ticket=$TICKET_ID target=$TARGET"

# ─── 2. Throwaway worktree — every claude invocation and all git
#        mutation happen here, never in the main checkout ──────────────
mkdir -p "$WORKTREE_ROOT"
git worktree prune >>"$LOG" 2>&1 || true  # clear metadata from crash-removed worktrees
BRANCH="research-audit/ticket-$TICKET_ID-$(date -u +%Y%m%d)"
WORKTREE="$WORKTREE_ROOT/ticket-$TICKET_ID-$(date -u +%Y%m%dT%H%M%S)-$$"
BASE=origin/main
if ! git fetch -q origin main >>"$LOG" 2>&1; then
    log "WARN: git fetch failed; basing worktree on local main"
    BASE=main
fi
log "worktree: $WORKTREE (branch=$BRANCH base=$BASE)"
if ! git worktree add -B "$BRANCH" "$WORKTREE" "$BASE" >>"$LOG" 2>&1; then
    log "ERROR: git worktree add failed"
    uv run sibyl research queue fail "$TICKET_ID" \
        --error "git worktree add failed; see $LOG" --retry >>"$LOG" 2>&1 || true
    TICKET_RESOLVED=1
    exit 4
fi

# claude_invoke.py reads/writes its circuit-breaker state at the
# cwd-relative data/llm_provider_stats.json. data/ is gitignored (absent in
# a fresh worktree), so symlink the shared stats file in — otherwise the
# 24h breaker would be blind to this routine's provider outcomes.
mkdir -p "$WORKTREE/data" "$MAIN_CHECKOUT/data"
ln -sf "$MAIN_CHECKOUT/data/llm_provider_stats.json" "$WORKTREE/data/llm_provider_stats.json"

# ─── 3. Build the claude prompt that delegates to domain-auditor ──────
read -r -d '' PROMPT <<EOF || true
Use the domain-auditor subagent (or read .claude/agents/domain-auditor.md and act on its
checklist) to audit ${TARGET} for these specific risks:
  • Lookahead / future-data leakage in feature extractors
  • Point-in-time violations (read of post-effective-date data)
  • NaN / inf handling that could silently corrupt downstream signals
  • Train-test contamination in backtests
  • Exception-swallowing in trading-critical paths

Output format: a single JSON object on stdout, no other text. Schema:
{
  "status": "PASS|WARN|FAIL",
  "summary": "1-sentence headline",
  "findings": [
    {
      "severity": "HIGH|MEDIUM|LOW",
      "risk_class": "lookahead|pit|nan|leakage|exception_swallow|other",
      "file": "<repo-relative path>",
      "line": <int or null>,
      "description": "<≤200 chars>",
      "suggested_fix": "<≤300 chars>",
      "auto_fix_safe": <true if and only if this is a LOW-severity formatting/dead-code/docstring/non-semantic-NaN-handling fix that can be merged without semantic review>
    }
  ],
  "n_files_examined": <int>,
  "elapsed_seconds": <int>
}
Stop after producing the JSON. Do not modify files yet — that's the next step
performed by the routine if and only if auto_fix_safe is true.
EOF

# ─── 4. Run claude (wrapper handles Ollama fallback + circuit breaker) ─
# cwd = the WORKTREE: the audit phase is read-only by instruction, but an
# LLM that ignores the instruction now scribbles on a throwaway tree, not
# the prod checkout.
log "invoking claude (with Ollama fallback) — may take 5-30 minutes"
CLAUDE_OUT="$LOGDIR/$ROUTINE-$TICKET_ID-out.txt"
if ! (cd "$WORKTREE" && "$PYBIN" scripts/claude_invoke.py <<< "$PROMPT" > "$CLAUDE_OUT" 2>>"$LOG"); then
    log "ERROR: claude_invoke exited non-zero (both providers failed?)"
    uv run sibyl research queue fail "$TICKET_ID" --error "claude_invoke exited non-zero; see $CLAUDE_OUT" --retry || true
    TICKET_RESOLVED=1
    exit 2
fi
log "LLM returned $(wc -c < "$CLAUDE_OUT") bytes"

# Extract the JSON object — claude often wraps in code fences.
OUTCOME_JSON=$(awk '/^\{/,/^\}/' "$CLAUDE_OUT" | head -c 200000)
if ! echo "$OUTCOME_JSON" | jq -e . >/dev/null 2>&1; then
    log "ERROR: claude output is not valid JSON; will not auto-fix"
    log "first 500 bytes: $(head -c 500 "$CLAUDE_OUT")"
    uv run sibyl research queue fail "$TICKET_ID" --error "claude output not valid JSON" --retry || true
    TICKET_RESOLVED=1
    exit 3
fi

# ─── 5. Optionally auto-open PR for LOW-risk findings ─────────────────
# Entirely inside the worktree: commit there (session guard allows it),
# push the branch, `gh pr create` from the worktree. Every step is
# guarded so a blocked/failed PR phase degrades to "no PR" and the ticket
# still completes with the audit outcome (the old in-place flow died at a
# blocked commit and left the ticket claimed).
N_LOW_AUTO=$(echo "$OUTCOME_JSON" | jq '[.findings[]? | select(.severity == "LOW" and .auto_fix_safe == true)] | length')
N_HIGH=$(echo "$OUTCOME_JSON" | jq '[.findings[]? | select(.severity == "HIGH")] | length')
log "findings: low_auto=$N_LOW_AUTO high=$N_HIGH"

PR_URL=""
if [ "${N_LOW_AUTO:-0}" -gt 0 ] && [ "${RESEARCH_AUTO_PR:-1}" = "1" ]; then
    # Apply each auto_fix_safe finding by asking claude to make the change.
    FIX_PROMPT=$(jq -n --arg out "$OUTCOME_JSON" --arg target "$TARGET" \
        '{instructions: "Apply ONLY the findings with auto_fix_safe=true from the JSON below to the target. Do not touch anything else. Stop after the edits.", target: $target, audit_result: ($out | fromjson)}')
    # --no-fallback: code edits require claude's tool-use; Ollama
    # cannot reliably modify production files.
    if (cd "$WORKTREE" && "$PYBIN" scripts/claude_invoke.py --no-fallback <<< "$FIX_PROMPT" >> "$LOG" 2>&1); then
        # Stage code changes only — never the runtime data/ + reports/ trees
        # (defense-in-depth alongside .gitignore; auto_commit.sh house style).
        git -C "$WORKTREE" add -A -- . ':!data' ':!reports' >>"$LOG" 2>&1 || true
        if ! git -C "$WORKTREE" diff --cached --quiet; then
            if git -C "$WORKTREE" commit -m "research-audit/$TICKET_ID: auto-fix $N_LOW_AUTO low-risk findings in $TARGET" >>"$LOG" 2>&1; then
                if git -C "$WORKTREE" push -u origin "$BRANCH" >>"$LOG" 2>&1; then
                    PR_URL=$(cd "$WORKTREE" && gh pr create \
                        --title "research-audit/$TICKET_ID: low-risk fixes in $TARGET" \
                        --body "$(printf 'Auto-generated by deploy/claude-routines/07-research-audit.sh\n\nTicket: %s\nTarget: %s\nLow-risk auto-fixes applied: %s\nHigh-severity findings: %s\n\nFull outcome:\n```json\n%s\n```\n' "$TICKET_ID" "$TARGET" "$N_LOW_AUTO" "$N_HIGH" "$OUTCOME_JSON")" \
                        --label "research-loop,auto-audit" 2>>"$LOG") || PR_URL=""
                    log "opened PR: ${PR_URL:-<none>}"
                else
                    log "WARN: git push failed; PR not opened"
                fi
            else
                log "WARN: commit failed in worktree; PR not opened"
            fi
        else
            log "claude proposed no changes despite $N_LOW_AUTO auto-fix findings"
        fi
    else
        log "WARN: claude fix-apply phase failed; PR not opened"
    fi
fi

# Done with the worktree (the EXIT trap is the backstop for failure paths).
_remove_worktree

# ─── 6. Mark ticket completed ─────────────────────────────────────────
ENRICHED=$(echo "$OUTCOME_JSON" | jq --arg pr "$PR_URL" '. + {pr_url: $pr}')
EVIDENCE="${PR_URL:-$CLAUDE_OUT}"
uv run sibyl research queue complete "$TICKET_ID" --outcome "$ENRICHED" --evidence "$EVIDENCE"
TICKET_RESOLVED=1
log "completed ticket=$TICKET_ID evidence=$EVIDENCE"

# ─── Emit lesson row ──────────────────────────────────────────────────
ROUTINE_SUMMARY="07-audit completed ticket=$TICKET_ID${PR_URL:+ (pr=$PR_URL)}"
ROUTINE_DETAIL_JSON=$(echo "$OUTCOME_JSON" | jq -c --arg pr "$PR_URL" --arg ev "$EVIDENCE" --argjson tid "$TICKET_ID" '. + {ticket_id: $tid, pr_url: $pr, evidence: $ev}')
LESSON_DOMAIN="meta"
LESSON_LINKS_JSON=$(jq -nc --argjson tid "$TICKET_ID" --arg pr "$PR_URL" --arg log "$LOG" '{ticket_id: $tid, pr_url: $pr, log_path: $log}')
emit_lesson_routine_outcome
