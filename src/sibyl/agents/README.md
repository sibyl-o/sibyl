# Agents

Advisory trading agents that sit alongside the core pipeline rather than inside `RiskManager.check_signal()`. They validate signals before execution, oversee proposed trades, monitor portfolio health, and reconcile fills after the fact — each logs/alerts and is independently opt-in.

## Components

| Module | Purpose |
|--------|---------|
| `trading_validator.py` | `TradingValidator` — pre-trade sanity check on signals (edge/price/quantity/prob bounds, known prefixes, feature presence). Advisory: warns and can optionally block, but is NOT part of the RiskManager hierarchy. |
| `trade_overseer.py` | `ClaudeTradingOverseer` — pre-trade LLM decision layer (signal sanity, event awareness, risk context, sizing). Opt-in via `[claude_overseer]` config; log-only or approval-required. Budget-tracked; `anthropic` optional. |
| `portfolio_monitor.py` | `PortfolioMonitor` — polls `PnLTracker` + `DrawdownMonitor`, emits `HealthAlert`s at drawdown/concentration/daily-loss/win-rate thresholds via `AlertManager`. |
| `execution_auditor.py` | `ExecutionAuditor` — wraps `execution.reconciliation.Reconciler` for automated daily reconciliation (local vs exchange fills/balance), alerts on discrepancies, optional auto-fix. |

## Notes

- All four are advisory: they alert and log, and only `TradingValidator`/`ClaudeTradingOverseer` can optionally block — none replace the 6-layer `RiskManager`.
- `trade_overseer` requires the optional `anthropic` (claude) dependency; falls back gracefully when unavailable.
