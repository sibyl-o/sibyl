# Shared Infrastructure Audit Findings (S1-S9)
## Date: 2026-04-05 | Method: Claude+Gemini dual-model panel_analyze

**Total: 48 findings (18 CRITICAL, 14 HIGH, 11 MEDIUM, 5 LOW)**

## CRITICAL (18)

| ID | Finding | File:Lines | Found By |
|----|---------|-----------|----------|
| C1 | Weather consensus bypasses Kelly cap | directional.py:1955-1962 | Both |
| C2 | Race condition in group Kelly tracking | directional.py:1980-1982 | Both |
| C3 | Meta-classifier fails open to 1.0 | directional.py:1667-1669 | Both |
| C4 | PIN filter fails open silently | directional.py:559-560 | Both |
| C5 | Market price fallback to 50 cents | directional.py:1481 | Claude |
| C6 | No validation of model probability bounds | directional.py:712 | Claude |
| C7 | Kill switch day-boundary reset bypasses loss limits | kill_switch.py:202-210 | Both |
| C8 | Unsafe state restoration disables drawdown protection | kill_switch.py:381-401 | Both |
| C9 | Stale vol scaling makes kill switch limits 2x too loose | kill_switch.py:120-140 | Both |
| C10 | Risk manager scale factors can exceed 1.0 | risk_manager.py:416-528 | Gemini |
| C11 | fail_closed=False silently bypasses entire risk layers | risk_manager.py:350-362 | Gemini |
| C12 | Quality gate: ALL checks bypass on missing data | prediction_quality_gate.py:97-149 | Both |
| C13 | NaN ratio check configured but never implemented | prediction_quality_gate.py:39 | Both |
| C14 | Stale positions across contract loop | live_trader.py:361-429 | Both |
| C15 | Position fetch failure defaults to empty list | live_trader.py:362-365 | Both |
| C16 | Arb atomic check architecturally broken | live_trader.py:560-582 | Both |
| C17 | Fill dedup eviction is random not chronological | live_trader.py:764-767 | Gemini |
| C18 | Signal mutated after risk check | live_trader.py:648-700 | Both |
