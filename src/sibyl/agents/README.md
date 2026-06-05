# Agents

Advisory oversight agents that wrap the trading pipeline — pre-trade signal validation, an optional Claude/heuristic decision overseer, continuous portfolio-health monitoring, and post-execution reconciliation. These are **advisory layers outside** `RiskManager.check_signal()`; they log, alert, and (only when explicitly configured) block, but the 6-layer risk hierarchy remains the authoritative gate.

## Component Table

| File / Module | Purpose |
|---------------|---------|
| `trading_validator.py` | `TradingValidator` / `ValidatorConfig` / `ValidationResult`: pre-trade sanity gate. Blocks signals with out-of-range price, suspiciously large edge, unknown contract prefix, excessive quantity, or out-of-bounds model probability; warns on borderline edge and (via injected `RiskManager.health_checker`) degraded feature health. Tracks validated/approved/blocked/warning stats. |
| `trade_overseer.py` | `ClaudeTradingOverseer` / `OverseerConfig` / `OverseerDecision`: opt-in pre-trade decision overseer. Calls Claude (optional `anthropic` dep) to approve/reject/reduce a signal package; falls back to a rule-based heuristic when the LLM is disabled, over budget, or errors. `advisory` (log-only) vs `blocking` mode. |
| `portfolio_monitor.py` | `PortfolioMonitor` / `MonitorConfig` / `HealthReport` / `HealthAlert`: polls `PnLTracker` + `DrawdownMonitor` for drawdown, daily loss, win rate, and position concentration breaches; emits tiered alerts (`warning`/`elevated`/`critical`) and optionally dispatches via `AlertManager`. |
| `execution_auditor.py` | `ExecutionAuditor` / `AuditorConfig` / `AuditResult`: async wrapper around `execution.reconciliation.Reconciler` for scheduled/on-demand reconciliation of local positions/balance/fills vs the exchange; alerts per discrepancy and tracks audit history. |

## Architecture / Data Flow

Each agent attaches to a different point of the trade lifecycle:

```
                       ┌──────────────────────┐
   Signal ───────────▶ │  TradingValidator    │  advisory pre-check
                       │  .validate()          │  (range/edge/prefix/prob/qty)
                       └──────────┬───────────┘
                                  │ approved
                                  ▼
                       ┌──────────────────────┐
                       │ ClaudeTradingOverseer │  opt-in approve/reject/reduce
                       │  .evaluate()          │  LLM → heuristic fallback
                       └──────────┬───────────┘
                                  │
                                  ▼
                    RiskManager.check_signal()  ← authoritative 6-layer gate
                                  │
                                  ▼
                             Execution / Fills
                                  │
        ┌─────────────────────────┴──────────────────────────┐
        ▼                                                     ▼
┌──────────────────┐                              ┌──────────────────────┐
│ PortfolioMonitor │  polls PnLTracker +          │  ExecutionAuditor     │
│ .check_health()  │  DrawdownMonitor             │  .run_audit() (async) │
└────────┬─────────┘                              └──────────┬───────────┘
         │ alerts                                            │ discrepancies
         └──────────────────▶ AlertManager ◀─────────────────┘
```

- **Validator** runs synchronously per signal (or `validate_batch`) and short-circuits on the first hard block; warnings (borderline edge, degraded feature health) never block.
- **Overseer** only fires for trades whose `|edge_cents| >= min_edge_cents_to_review`; below that it auto-approves. `should_block()` returns `True` only in `blocking` mode on a `reject` decision.
- **PortfolioMonitor** and **ExecutionAuditor** both reuse `monitoring.alert_manager.AlertManager` for dispatch — they raise alerts, they do not execute trades.

## Operative Thresholds / Knobs / Gotchas

**`ValidatorConfig`** (`trading_validator.py`): `max_edge_cents=30` (edge above this hard-blocks as a suspected data error; edge `> 20` only warns), `min_price_cents=1`/`max_price_cents=99`, `known_prefixes=["KXNFL", "KXNBA"]` (an unknown prefix blocks — narrow default, widen per deployment), `max_quantity=200`, `min_model_prob=0.01`/`max_model_prob=0.99`, `require_features=True` (a missing `features` dict blocks **only** when a `RiskManager` is injected), `enabled=True`.

**`OverseerConfig`** (`trade_overseer.py`): `enabled=False` (**opt-in** via the `[claude_overseer]` config section), `mode="advisory"` (log-only) vs `"blocking"`, `model="claude-haiku-4-5-20251001"`, `max_tokens=300`, `temperature=0.0`, `max_daily_cost_usd=0.25`, `min_edge_cents_to_review=3`. API key resolves from `OverseerConfig.api_key` then the `ANTHROPIC_API_KEY` env var; the LLM path activates only when `enabled and _HAS_ANTHROPIC and bool(api_key)`. Fail-modes degrade to the heuristic: optional `LLMBudgetTracker` denies a `0.004` spend, the running `_daily_cost_usd` hits `max_daily_cost_usd`, or the Claude call raises (logged, auto-approves to the heuristic). Heuristic flags extreme edge (`> 25¢`), extreme probability (`>0.95`/`<0.05`), large quantity (`>100` → reduce to 100); `>=2` flags → halve quantity. LLM `adjusted_quantity` is clamped to `[0, signal.quantity]` — the overseer can only hold size flat or cut it.

**`MonitorConfig`** (`portfolio_monitor.py`): `drawdown_warning_pct=0.05` / `drawdown_elevated_pct=0.10` / `drawdown_critical_pct=0.15`, `max_daily_loss_pct=0.08` (a daily-loss breach is raised as **critical**), `min_win_rate=0.40` gated on `min_trades_for_win_rate=10` (no win-rate alert below 10 trades), `max_position_concentration_pct=0.30`. `elevated` and `warning` both map to `AlertLevel.WARNING`; only `critical` maps to `AlertLevel.CRITICAL`.

**`AuditorConfig`** (`execution_auditor.py`): `balance_tolerance_cents=100`, `balance_tolerance_rel_pct=0.0001` (1bp relative leg, per Reconciler D16), `alert_on_any_discrepancy=True`, `auto_fix=False` (passed through to `Reconciler.run(auto_fix=...)` — leave off unless you intend the reconciler to mutate state).

All monetary values are in **cents** (no floats for money). `TradingValidator`, `PortfolioMonitor`, and `ExecutionAuditor` each expose a `summary()` returning a stats dict; `ClaudeTradingOverseer` has no `summary()` — its stats surface via the `decision_count` / `daily_cost_usd` / `rejection_rate` properties.

## See Also

- CLAUDE.md Module Map → `src/sibyl/agents/` ("Trading validator, portfolio monitor, execution auditor").
- `docs/KEY_CLASSES.md` — full class catalog.
- `src/sibyl/risk/README.md` — the authoritative 6-layer `RiskManager` gate these agents sit beside.
- `src/sibyl/monitoring/README.md` — `AlertManager`, `PnLTracker`, and the broader observability layer these agents feed.
