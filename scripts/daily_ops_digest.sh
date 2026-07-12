#!/usr/bin/env bash
# Daily Sibyl ops digest — posted to Telegram at 8 AM ET.
#
# Composes a 5-line morning summary by asking Claude (via the local
# `claude` CLI, NOT the Anthropic API) to read overnight state through
# the sibyl MCP plugin (status, lessons, halts, freshness, alpha funnel)
# and produce a tight Telegram-friendly bullet list.
#
# Wired up by:
#   ~/.config/systemd/user/sibyl-daily-digest.service (Type=oneshot)
#   ~/.config/systemd/user/sibyl-daily-digest.timer   (08:00 ET daily)
#
# Why a shell wrapper over a Python script: claude CLI's --mcp-config
# flag wires our local MCP server in for one shot — much simpler than
# routing through OpenClaw's gateway, which has its own session/auth
# state we'd otherwise have to carry.

set -uo pipefail

LOG_PREFIX="daily-digest"
log() { printf "[%s] %s\n" "$LOG_PREFIX" "$*" >&2; }

# Strip ANTHROPIC_API_KEY so claude CLI uses Max OAuth, not env-var auth.
# /etc/sibyl/env no longer carries it (purged 2026-05-03), but we belt-and-
# suspenders this in case anything sets it for the cron run.
unset ANTHROPIC_API_KEY

# Sibyl MCP server lives in src/sibyl/mcp/server.py and is callable as the
# `sibyl-mcp` console script. Wire it as an MCP server for this one-shot.
MCP_CONFIG=$(mktemp -t sibyl-digest-mcp.XXXXXX.json)
trap 'rm -f "$MCP_CONFIG"' EXIT
cat > "$MCP_CONFIG" <<EOF
{
  "mcpServers": {
    "sibyl": {
      "command": "/home/sibyl/sibyl/.venv/bin/sibyl-mcp",
      "args": [],
      "env": {
        "SIBYL_DASHBOARD_TOKEN": "${SIBYL_DASHBOARD_TOKEN:-}",
        "SIBYL_DASHBOARD_OPENCLAW_KEY": "${SIBYL_DASHBOARD_OPENCLAW_KEY:-${SIBYL_DASHBOARD_ADMIN_KEY:-}}"
      }
    }
  }
}
EOF

PROMPT='You are composing the morning ops digest for Sibyl, a quantitative trading system.

Use the available MCP tools to gather state:
- mcp__sibyl__sibyl_status        — total NAV, day P&L, ipc_active/stale, by_domain breakdown
- mcp__sibyl__sibyl_risk_gates    — current state of the 6 risk-gate layers
- mcp__sibyl__sibyl_recent_lessons days=1 limit=20  — what was learned overnight
- mcp__sibyl__sibyl_chatops_actions  — pending HALT/GATE/TRADE/PROMOTE awaiting approval
- mcp__sibyl__sibyl_data_freshness  — pipeline staleness

Then produce EXACTLY 5 lines, each prefixed with one emoji. Telegram-formatting only:
- no markdown bold/italic, no code fences
- ≤ 80 chars per line
- focus on what changed and what needs attention TODAY

Order:
1. 💰 NAV / day P&L / week P&L
2. 🚦 Risk gates state (any tripped? any near threshold?)
3. 🧠 Most-significant lesson learned overnight (or "no new lessons")
4. ⚠️ Pending operator actions count + the most urgent one
5. 🔍 Data freshness anomalies (or "all pipelines fresh")

Output ONLY the 5 lines. No preamble, no commentary, no trailing notes.'

# Ask Claude. Run from /tmp so the working dir's CLAUDE.md doesn't auto-load
# (saves ~19k tokens of cache_creation per call).
# timeout 240: the MCP-tool gathering loop legitimately runs 2-4 min when the
# portal is cold (observed expiries at 120 on 2026-07-11); the unit's
# TimeoutStartSec=420 stays above this so systemd never SIGTERMs first.
DIGEST=$(timeout 240 claude -p \
    --output-format json \
    --model haiku \
    --mcp-config "$MCP_CONFIG" \
    --allowed-tools 'mcp__sibyl__*' \
    --system-prompt 'You are a tight, no-fluff morning ops digest writer for Sibyl. Output exactly the 5 lines requested, nothing else. Use the MCP tools to gather facts; do not hallucinate numbers.' \
    "$PROMPT" 2>&1) || {
    # $DIGEST keeps whatever partial output the CLI produced before dying —
    # log its tail so the failure mode (timeout vs auth vs MCP error) is
    # diagnosable from the journal instead of a bare one-liner.
    log "claude CLI failed (timeout or error); output tail: $(printf '%s' "$DIGEST" | tail -c 400 | tr '\n' ' ')"
    exit 1
}

# Parse the JSON envelope and extract the .result text.
TEXT=$(echo "$DIGEST" | python3 /home/sibyl/sibyl/scripts/_extract_claude_result.py) || {
    log "could not extract digest text from claude output"
    exit 1
}

if [[ -z "$TEXT" ]]; then
    log "empty digest text"
    exit 1
fi

# Ship to Telegram via Sibyl's native helper.
HEADER="📊 Sibyl morning digest — $(date '+%Y-%m-%d %H:%M %Z')"
SIBYL_TELEGRAM_FAST=1 /home/sibyl/sibyl/scripts/lib/telegram_notify.sh \
    "$HEADER" "$TEXT" || log "telegram_notify failed"

log "ok"
exit 0
