---
name: research
description: Research registry coverage — total ideas, how many implemented vs still proposed, and the most-active categories. Use when the user asks about research status, the research backlog, or how much of the registry is shipped.
allowed-tools: [mcp__sibyl__sibyl_research_queue]
---

# /research — Research registry coverage

Call `mcp__sibyl__sibyl_research_queue`. Despite the tool name it returns the
research-**registry** aggregate: `total` / `implemented` / `proposed` /
`superseded` plus per-`categories` counts (not a live ticket queue).

Telegram-friendly: no markdown bold/italic, no code fences. Numbers verbatim.

If `total == 0`: output `🟢 research registry empty` and stop.

Otherwise:
1. Header: `🔬 research: <implemented>/<total> implemented · <proposed> proposed` (append ` · <superseded> superseded` only if > 0).
2. Top 3 `categories` by proposed-count (the live backlog), one line each:
   `   • <category> — <proposed> proposed / <implemented> impl`

End with `🎯 biggest backlog: <category> (<proposed> proposed)`.
