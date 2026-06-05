---
name: greeks
description: Live options-book net greeks (delta/gamma/vega/theta), position counts, P&L, and assignment/roll flags. Use when the user asks about greeks, the options book, delta exposure, or assignment risk. Only meaningful when the options overlay is running.
allowed-tools: [mcp__sibyl__sibyl_portfolio_greeks]
---

# /greeks — Options-book greeks snapshot

Call `mcp__sibyl__sibyl_portfolio_greeks` — net greeks + positions from the IPC
`portfolio_greeks.json`; `status` is `fresh`/`stale` by file age, and `*_cents`
fields are in cents (render dollars as `cents / 100`).

Telegram-friendly: no markdown bold/italic, no code fences. Numbers verbatim.

- If `status` is stale or `error` is set: output
  `🔴 greeks unavailable (<status>) — options pipeline producer down` and stop.
- If `n_options_positions == 0`: output `🟢 no options positions` and stop.

Otherwise:
1. `🧮 Δ<net_delta> Γ<net_gamma> V<net_vega> Θ<net_theta>`
2. `   <n_options_positions> opt / <n_equity_positions> eq · NAV $<nav_cents/100>`
3. `   uPnL $<unrealized_pnl_cents/100> · rPnL $<realized_pnl_cents/100>`
4. If `assignment_risk` is non-empty: `   ⚠️ assignment risk: <short summary>`
5. If `roll_candidates` is non-empty: `   🔁 roll: <count> candidate(s)`

End with one takeaway line — the dominant exposure, or the most-urgent flag
(assignment/roll) if one is set.
