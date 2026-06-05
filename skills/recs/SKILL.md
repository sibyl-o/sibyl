---
name: recs
description: Open/pending trade recommendations plus a tail of recent fills. Use when the user asks "what's it recommending", "any pending trades to approve", "what did we trade", or "what's in the queue".
allowed-tools: [mcp__sibyl__sibyl_recommendations, mcp__sibyl__sibyl_recent_trades]
---

# /recs — Pending recommendations + recent trades

1. Call `mcp__sibyl__sibyl_recommendations` for open/pending TradeRecommendations.
2. Call `mcp__sibyl__sibyl_recent_trades` with `limit=10` for the recent fill tail.

Telegram-friendly: no markdown bold/italic, no code fences. Pull every number verbatim from the responses — never estimate a price, qty, or P&L. Prices are in cents.

If `count == 0` AND there are no recent trades: output `🟢 no pending recs, no recent fills` and stop.

Otherwise:
1. Header: `📋 N pending recs` (N = recommendations `count`).
2. One line per pending rec, most-confident first, cap at 5 (then `   + M more`):
   `   • <ticker> <side> <qty> @<est_price>¢ · <confidence> · <strategy>`
3. `🧾 recent fills:` then one line per recent trade, cap at 5:
   `   • <ticker> <side> <qty> @<price>` (append `  <±pnl>` only if the trade is settled).

End with `🎯 most-urgent: <ticker> (<request_id>)` — the pending rec closest to its `expires_at`. Omit the line if nothing is pending.
