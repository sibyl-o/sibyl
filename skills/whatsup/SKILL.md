---
name: whatsup
description: Full ops digest — NAV, risk gates, recent lessons, pending operator actions, data freshness. Use when the user asks "what's up", "what's going on", "morning summary", or "give me the situation".
allowed-tools:
  - mcp__sibyl__sibyl_status
  - mcp__sibyl__sibyl_risk_gates
  - mcp__sibyl__sibyl_recent_lessons
  - mcp__sibyl__sibyl_chatops_actions
  - mcp__sibyl__sibyl_data_freshness
---

# /whatsup — Full ops digest

Same content as the daily-digest cron at 8 AM ET, just on demand. Compose 5 lines (one per emoji), Telegram-friendly, ≤ 80 chars each:

1. `💰 NAV / day P&L / week P&L` — from sibyl_status
2. `🚦 Risk gates state` (any tripped? any near threshold?) — from sibyl_risk_gates
3. `🧠 Most-significant lesson learned overnight` (or "no new lessons") — from sibyl_recent_lessons days=1 limit=20
4. `⚠️ Pending actions count + most urgent one` — from sibyl_chatops_actions
5. `🔍 Data freshness anomalies` (or "all pipelines fresh") — from sibyl_data_freshness

Output ONLY the 5 lines. No preamble, no markdown bold/italic, no commentary.
