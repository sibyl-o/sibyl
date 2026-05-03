---
name: freshness
description: Pipeline staleness check — which data feeds are stale and need attention. Use when the user asks about data freshness, stale feeds, or pipeline health.
allowed-tools: [mcp__sibyl__sibyl_data_freshness, mcp__sibyl__sibyl_ipc]
---

# /freshness — Data pipeline staleness

1. Call `mcp__sibyl__sibyl_data_freshness` for parquet / FRED / OHLCV / fundamentals state.
2. Call `mcp__sibyl__sibyl_ipc` for IPC heartbeat freshness (contract_edges, halt.json, etc.).

If everything is fresh: `🟢 all pipelines fresh` and stop.

Otherwise list each stale feed on its own line:
- `🟡 <feed_name> — Nh stale (last: <timestamp>)`  for warnings (1-12h)
- `🔴 <feed_name> — Nh stale (last: <timestamp>)`  for critical (>12h)

Cap at 8 stalest; if more, append `   + M more`.

End with one suggested action: `🔧 next: <feed_name>` if a critical one looks like a fix-and-forget; or `🔧 escalate: <feed_name>` if it needs operator decision.

Telegram-friendly.
