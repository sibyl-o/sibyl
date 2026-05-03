---
name: pnl
description: Show current NAV, day P&L, gross exposure, and active halt count. Use this when the user asks about P&L, equity, exposure, or how Sibyl is doing right now.
allowed-tools: [mcp__sibyl__sibyl_status]
---

# /pnl — Quick P&L snapshot

Call `mcp__sibyl__sibyl_status` once and reply with EXACTLY 3 lines, Telegram-friendly (no markdown bold/italic, no code fences):

1. `💰 NAV $X,XXX  day $±YY (±Z%)`
2. `📊 N positions / day fills: M / blocked: K`
3. `🚦 N halts active` (or `🟢 no halts` if none)

Pull the numbers verbatim from the response — do not estimate or hallucinate. If `total_pnl_dollars` is missing, say "P&L unavailable" rather than making one up.

Skip the regular preamble. Output ONLY the 3 lines.
