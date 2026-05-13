# Section Audit: Risk (#risk)

**Template:** `src/sibyl/monitoring/static/portal/pages/risk.html`
**Purpose:** Portfolio risk view — VaR, stress, equity curves, per-strategy drawdown
**Sidebar key:** `g r` · sidebar position 3

---

## Panels

| Panel | API endpoint | Backing data | Current state |
|---|---|---|---|
| Stat strip (VaR-95 / VaR-99 / Worst / Concentration) | `/api/risk-report` | risk report JSON (computed from position book + market data) | NAV $4,539.08, conc 1.02%, 275 positions, worst scenario "Regime Change" = $680.21 loss (15%) |
| Stress scenarios | `/api/risk-report` (reads `r.scenarios[]`) | pre-computed scenarios (Regime Change, Flash Crash, COVID Crash, FTX Collapse) | 4 scenarios populated |
| Domain exposure | `/api/risk-report` (reads `r.domain_exposure{}`) | position book grouped by domain | economics $4,186 / mlb $315 / nhl $35 / equities $0 / vrp $0.66 |
| Equity curves (30d) | `/api/portal/risk/series?days=30` | `pnl_history[]` from paper_*_state.json | populated |
| Drawdown table | `/api/portal/risk/series` (reads `s.strategies[]`) | computed drawdown_pct per strategy | populated |
| Per-strategy risk table | `/api/portal/risk/series` | sharpe_30d + sortino_30d + dd_pct | populated |

## Code path

- `get_risk_report` (`ops_dashboard.py:2325`) — try/except returns empty dict on error
- `api_portal_risk_series` (`portal_routes.py:1884`) — try/except + graceful "no data" message
- `api_portal_risk_gates` (`portal_routes.py:2184`) — **lives on Live page** but reads same audit-trail source; covered separately in [live.md](./live.md)

## Log emission

| Concern | Status |
|---|---|
| VaR breaches log to audit trail | ✗ — `audit_trail.AuditTrail` defines `RISK_CHECK` event type but 0 rows in prod |
| Stress-test runs log to audit trail | ✗ — no event type defined; runs are stateless |
| Drawdown alerts | not observed — drawdown computation is read-only on this dashboard read path |
| Trace-ID for risk computations | N/A — risk report is portfolio-level, not request-scoped |

## Gaps specific to Risk

1. **VaR/CVaR breaches are not persisted as events.** When `CVaRGate` (one of the 7 risk layers) trips, it writes a `risk_breach` event to `trades.jsonl` (1,165 such events in last 3 days). It does **not** write to the audit trail or to `sibyl_events`. So the Risk page can show *current* VaR but cannot answer "how many breaches in last 7 days?"
2. **Stress scenarios are static.** The 4 scenarios (Regime Change / Flash Crash / COVID Crash / FTX Collapse) appear to be hardcoded references with fixed loss percentages (15%, 10%, 9.6%, 5%). They are not re-computed against current positions in real time — the `reference_date` field is `null` for two and historical for the others. The panel implies live computation; reality is closer to a static reference card.
3. **Equity curves trust paper_*_state.json's pnl_history array.** If a state file is corrupted or missing (as the 2026-05-13 cascade nearly produced), the curve goes silent without an error. No backup source.
4. **Domain exposure shows $4,186 in economics out of $4,539 NAV** — 92% economics concentration. The `concentration_pct` field reports 1.02% which is the *single largest position*, not domain concentration. The two metrics measure different things and the panel labels them ambiguously.

## Recommendations (scoped to Risk)

- **R-RISK-1 (P1).** Wire `CVaRGate` and `PositionLimits` to write `risk_breach` events to `sibyl_events` (similar to R-P0-1 for KillSwitch). Enables "Risk breaches in last N days" panel.
- **R-RISK-2 (P2).** Stress scenarios — either compute them live against current positions and surface `reference_date=<today>`, or label them as historical references. Today the panel is ambiguous.
- **R-RISK-3 (P2).** Distinguish "concentration: largest single position" from "concentration: largest domain" in the stat strip. The current single-number "concentration_pct" is mislabeled.
- **R-RISK-4 (P2).** Add a "data integrity" indicator if a paper-state file is missing or older than 1 hour. Today silent absence renders as silent absence.
