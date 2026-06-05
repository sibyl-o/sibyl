---
name: perf
description: Per-domain model + strategy performance — equities (IC, P&L%, positions) and crypto (model metrics, kill-switch, equity). Use when the user asks "how's the model doing", "how's performance", "what's our IC", or "how are equities/crypto performing".
allowed-tools: [mcp__sibyl__sibyl_equities_performance, mcp__sibyl__sibyl_crypto_performance]
---

# /perf — Model & strategy performance

1. Call `mcp__sibyl__sibyl_equities_performance` — production model `metrics`, `equity_curve`, `total_pnl_pct`, `open_positions`.
2. Call `mcp__sibyl__sibyl_crypto_performance` — model `metrics`, kill-switch flag, equity, trade count.

Telegram-friendly: no markdown bold/italic, no code fences. Pull metrics verbatim from each response — if a field is missing, say `n/a` rather than inventing one.

Output one block per domain (skip a domain entirely if its response `status` is error/unavailable). Lead with the headline metric for that domain — Rank IC for equities, accuracy for crypto:

`📈 equities <model_id>`
`   IC <ic> · P&L <±total_pnl_pct>% · <open_positions> positions`

`🪙 crypto <model_id>`
`   acc <accuracy> · equity $<…> · <🟢 live | 🔴 kill-switch tripped>`

End with one takeaway line: `🎯 <which domain is outperforming, or a flag if a kill-switch is tripped>`.
