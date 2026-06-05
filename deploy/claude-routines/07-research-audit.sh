#!/usr/bin/env bash
# Research-loop AUDIT routine — drains one AUDIT ticket per invocation.
#
# Cron: weeknights 02:00 UTC (22:00 ET). Runs alongside 08-hypothesis
# (Tue/Thu) for concurrency=2 on overlap nights. Each invocation is
# single-threaded; FOR UPDATE SKIP LOCKED in the queue prevents two
# routines (or one routine on two boxes) from claiming the same ticket.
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
# but only between 22:00–06:00 ET so user's working hours stay snappy.

set -euo pipefail

export PATH="$HOME/.local/bin:/home/sibyl/.nvm/versions/node/v24.15.0/bin:$PATH"
export ROUTINE=07-research-audit

LOGDIR=/home/sibyl/claude-routines/logs
mkdir -p "$LOGDIR"
LOG="$LOGDIR/$ROUTINE-$(date -u +%FT%H%M%S).log"

cd /home/sibyl/sibyl

# This routine runs IN-PLACE in the shared checkout and (below) may
# `git checkout -b research-audit/*` to open an auto-fix PR. With `set -e`,
# any failure between that branch switch and the happy-path `git checkout main`
# would strand the shared checkout on the feature branch with `git add`'d data.
# Guarantee restoration on EVERY exit path (and self-heal if a prior run was
# stranded): unstage, then return to main.
_restore_main_checkout() {
    git reset -q HEAD -- . 2>/dev/null || true
    git checkout -q main 2>/dev/null || git switch -q main 2>/dev/null || true
}
trap _restore_main_checkout EXIT

# IPv4-first DNS for Telegram api (NucBox IPv6 → external times out).
export NODE_OPTIONS="--dns-result-order=ipv4first"

log() { printf '[%s] %s\n' "$(date -u +%FT%T)" "$*" | tee -a "$LOG"; }

# shellcheck disable=SC1091
source "$(dirname "$0")/_lib_lessons.sh"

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

# ─── 2. Build the claude prompt that delegates to domain-auditor ──────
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

# ─── 3. Run claude (wrapper handles Ollama fallback + circuit breaker) ─
# The wrapper script (PR #51) gives this audit path Ollama fallback and
# 24h circuit-breaker semantics; if claude is unreachable, Ollama's
# reduced-quality output still drains the ticket queue rather than
# letting it pile up indefinitely.
log "invoking claude (with Ollama fallback) — may take 5-30 minutes"
CLAUDE_OUT="$LOGDIR/$ROUTINE-$TICKET_ID-out.txt"
if ! uv run python scripts/claude_invoke.py <<< "$PROMPT" > "$CLAUDE_OUT" 2>>"$LOG"; then
    log "ERROR: claude_invoke exited non-zero (both providers failed?)"
    uv run sibyl research queue fail "$TICKET_ID" --error "claude_invoke exited non-zero; see $CLAUDE_OUT" --retry || true
    exit 2
fi
log "LLM returned $(wc -c < "$CLAUDE_OUT") bytes"

# Extract the JSON object — claude often wraps in code fences.
OUTCOME_JSON=$(awk '/^\{/,/^\}/' "$CLAUDE_OUT" | head -c 200000)
if ! echo "$OUTCOME_JSON" | jq -e . >/dev/null 2>&1; then
    log "ERROR: claude output is not valid JSON; will not auto-fix"
    log "first 500 bytes: $(head -c 500 "$CLAUDE_OUT")"
    uv run sibyl research queue fail "$TICKET_ID" --error "claude output not valid JSON" --retry || true
    exit 3
fi

# ─── 4. Optionally auto-open PR for LOW-risk findings ─────────────────
N_LOW_AUTO=$(echo "$OUTCOME_JSON" | jq '[.findings[]? | select(.severity == "LOW" and .auto_fix_safe == true)] | length')
N_HIGH=$(echo "$OUTCOME_JSON" | jq '[.findings[]? | select(.severity == "HIGH")] | length')
log "findings: low_auto=$N_LOW_AUTO high=$N_HIGH"

PR_URL=""
if [ "${N_LOW_AUTO:-0}" -gt 0 ] && [ "${RESEARCH_AUTO_PR:-1}" = "1" ]; then
    BRANCH="research-audit/ticket-$TICKET_ID-$(date -u +%Y%m%d)"
    log "branching: $BRANCH"
    if git checkout -b "$BRANCH" 2>>"$LOG"; then
        # Apply each auto_fix_safe finding by asking claude to make the change.
        FIX_PROMPT=$(jq -n --arg out "$OUTCOME_JSON" --arg target "$TARGET" \
            '{instructions: "Apply ONLY the findings with auto_fix_safe=true from the JSON below to the target. Do not touch anything else. Stop after the edits.", target: $target, audit_result: ($out | fromjson)}')
        # --no-fallback: code edits require claude's tool-use; Ollama
        # cannot reliably modify production files.
        if uv run python scripts/claude_invoke.py --no-fallback <<< "$FIX_PROMPT" >> "$LOG" 2>&1; then
            # Stage code changes only — never the runtime data/ + reports/ trees
            # (defense-in-depth alongside .gitignore; auto_commit.sh house style).
            git add -A -- . ':!data' ':!reports'
            if ! git diff --cached --quiet; then
                git commit -m "research-audit/$TICKET_ID: auto-fix $N_LOW_AUTO low-risk findings in $TARGET" >>"$LOG" 2>&1
                git push -u origin "$BRANCH" >>"$LOG" 2>&1 || true
                PR_URL=$(gh pr create \
                    --title "research-audit/$TICKET_ID: low-risk fixes in $TARGET" \
                    --body "$(printf 'Auto-generated by deploy/claude-routines/07-research-audit.sh\n\nTicket: %s\nTarget: %s\nLow-risk auto-fixes applied: %s\nHigh-severity findings: %s\n\nFull outcome:\n```json\n%s\n```\n' "$TICKET_ID" "$TARGET" "$N_LOW_AUTO" "$N_HIGH" "$OUTCOME_JSON")" \
                    --label "research-loop,auto-audit" 2>>"$LOG") || PR_URL=""
                log "opened PR: $PR_URL"
            else
                log "claude proposed no changes despite $N_LOW_AUTO auto-fix findings"
            fi
        else
            log "WARN: claude fix-apply phase failed; PR not opened"
        fi
        git checkout main >>"$LOG" 2>&1 || true
    else
        log "WARN: failed to create branch; PR not opened"
    fi
fi

# ─── 5. Mark ticket completed ─────────────────────────────────────────
ENRICHED=$(echo "$OUTCOME_JSON" | jq --arg pr "$PR_URL" '. + {pr_url: $pr}')
EVIDENCE="${PR_URL:-$CLAUDE_OUT}"
uv run sibyl research queue complete "$TICKET_ID" --outcome "$ENRICHED" --evidence "$EVIDENCE"
log "completed ticket=$TICKET_ID evidence=$EVIDENCE"

# ─── Emit lesson row ──────────────────────────────────────────────────
ROUTINE_SUMMARY="07-audit completed ticket=$TICKET_ID${PR_URL:+ (pr=$PR_URL)}"
ROUTINE_DETAIL_JSON=$(echo "$OUTCOME_JSON" | jq -c --arg pr "$PR_URL" --arg ev "$EVIDENCE" --argjson tid "$TICKET_ID" '. + {ticket_id: $tid, pr_url: $pr, evidence: $ev}')
LESSON_DOMAIN="meta"
LESSON_LINKS_JSON=$(jq -nc --argjson tid "$TICKET_ID" --arg pr "$PR_URL" --arg log "$LOG" '{ticket_id: $tid, pr_url: $pr, log_path: $log}')
emit_lesson_routine_outcome
