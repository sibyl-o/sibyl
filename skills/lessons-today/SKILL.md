---
name: lessons-today
description: Show lessons captured in the last 24 hours, grouped by kind. Use when the user asks "what did we learn today", "any anomalies", "what happened overnight", or for a knowledge-store retrospective.
allowed-tools: [mcp__sibyl__sibyl_recent_lessons, mcp__sibyl__sibyl_lessons_search]
---

# /lessons-today — 24 hour lesson digest

Call `mcp__sibyl__sibyl_recent_lessons` with `days=1, limit=50`.

Group results by `kind`. For each kind, output one line:
- `🚨 anomalies (N)` followed by a bullet for each: `   • [id] summary[:80]`
- `🤖 auto_promotions (N)` if any
- `📝 manual / session_debrief / synthesis` (combined)

Cap each group at 5 most-recent items; if more, append `   + M more`.

If no lessons in window: output `🟢 no lessons logged in last 24h`.

End with a one-line takeaway: `🎯 most-recurring theme: <one-phrase summary of the dominant pattern>`. If unclear, omit.

Telegram-friendly: no markdown bold/italic, no code fences.
