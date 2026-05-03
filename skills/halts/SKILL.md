---
name: halts
description: List currently-halted strategies with reason, layer, age, and recovery checklist. Use when the user asks about halts, kill switches, or what's currently blocked from trading.
allowed-tools: [mcp__sibyl__sibyl_risk_gates, mcp__sibyl__sibyl_get]
---

# /halts — Active halts + recovery

1. Call `mcp__sibyl__sibyl_get` with path `/api/portal/halts/active` to get the full HaltContext list.
2. Call `mcp__sibyl__sibyl_risk_gates` to show the layered gate state.

Reply Telegram-friendly. If `count == 0`, output `🟢 no active halts — all strategies live` and stop.

Otherwise, for each halt output a 2-line block:
- Line 1: `🛑 <strategy>  · <layer>  · <age_s>s ago`
- Line 2: `   reason: <reason truncated to 70 chars>`

Then a final line `🔧 next steps: <first item from recovery_checklist of the most-stale halt>`.

Cap output at 10 halts; if more exist say `+ N more — run "sibyl halts list" for full set`.
