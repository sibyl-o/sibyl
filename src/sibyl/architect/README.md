# Architect

Autonomous supervisory daemon. Wraps the existing supervisor (watcher / retrainer / analyst) with cross-domain awareness, a DuckDB knowledge graph, budget-gated LLM reasoning, and a causal feedback loop. It runs an adaptive-cadence tick loop that collects unified system state, ingests it into an analytical store, looks for shared drivers across domains, and — only when a trigger fires — escalates to LLM reasoning that proposes guardrail-checked actions.

## Tick Pipeline

Each `ArchitectDaemon.tick()` runs eight stages; LLM reasoning (stage 4) is conditional, which keeps most ticks deterministic and free.

```
StateCollector.collect()              ─ 1. unified SystemSnapshot from data/*.json + models/registry.json
        │
KnowledgeGraph.ingest_snapshot()      ─   per-domain rows → domain_snapshots (DuckDB)
        │
SupervisorWatcher.run_cycle()         ─ 2. deterministic checks (wraps legacy supervisor)
        │
CrossDomainCorrelator.analyze()       ─ 3. pairwise PnL corr, regime alignment, drawdown convergence → risk_flags
        │
DecisionEngine.needs_reasoning()      ─ 4. gate: any trigger? ──no──▶ skip LLM
        │ yes
ReasoningEngine.reason()              ─   Haiku/Sonnet tier → {actions, summary}  (heuristic fallback)
        │
ActionCatalog.execute()               ─ 5. guardrail-checked dispatch (skipped when dry_run)
        │                                  → log_decision() audit row
FeedbackLoop.evaluate_pending()       ─ 6. score matured interventions w/ confounder penalties
        │
write_heartbeat()                     ─ 7. claim orchestrator role (legacy timer no-ops while fresh)
        │
_append_log()                         ─ 8. JSONL tick log
```

Components are dependency-injected via the daemon's `wire_*` methods; the `sibyl architect start` CLI wires the concrete implementations (`architect_cli.py`).

## Component Table

| File / Module | Purpose |
|---------------|---------|
| `daemon.py` | `ArchitectDaemon`: async tick loop, the 8-stage orchestration above. `--once` (single tick, prints rich table, saves budget) vs continuous (SIGTERM graceful shutdown, SIGUSR1 status dump, `sdnotify` READY/WATCHDOG/STOPPING). `_compute_interval()` picks the adaptive cadence. |
| `config.py` | `ArchitectConfig` + nested `ArchitectLLMConfig` / `CrossDomainConfig` / `FeedbackConfig` / `GuardrailsConfig`. `from_dict()` loads the `[architect]` TOML section, filtering to known fields. |
| `state_collector.py` | `StateCollector`: reads `paper_*_state.json`, `allocation.json`, `llm_budget.json`, `supervisor_state.json`, `models/registry.json`, `refit_triggers/*.json`, and settlement JSONL into a `SystemSnapshot` of per-domain `DomainSnapshot`s (equity/drawdown/win-rate/positions/kill-switch). Money is in **cents**. |
| `knowledge_graph.py` | `KnowledgeGraph`: DuckDB store, 6 tables (`domain_snapshots`, `model_events`, `cross_domain_corr`, `interventions`, `decisions`, `research_performance`). Ingest + log helpers + trend/track-record/correlation queries. Falls back to a no-op (all queries empty) if DuckDB is absent or `db_path=":memory:"`. |
| `cross_domain.py` | `CrossDomainCorrelator`: pairwise Pearson PnL correlation (pure-Python `_pearson`), regime-alignment fraction, drawdown convergence, and `risk_flags`. Needs ≥2 active (traded) domains. |
| `decision_engine.py` | `DecisionEngine`: the budget chokepoint — `needs_reasoning()` returns True only on a trigger (PnL corr > threshold, watcher emergency, drawdown convergence, ≥2 risk flags, any kill switch, 6 AM UTC daily digest). `prioritize()` orders actions (pause/escalate first). |
| `reasoning.py` | `ReasoningEngine`: tiered LLM chains (Tier 1 Haiku routine, Tier 3 Sonnet deep) with budget routing, JSON-repair on truncated responses, and a rule-based `_heuristic_analysis` fallback. Pulls advisory playbooks from `sibyl.learning.playbook_vector` (fail-soft). |
| `feedback.py` | `FeedbackLoop`: scores pending interventions after a maturation window, detecting confounders (regime change, overlapping interventions) and penalizing causal confidence. Classifies `improved` / `worsened` / `neutral` / `confounded`. |
| `actions.py` | `ActionCatalog`: guardrail-enforced dispatch to existing infra — `retrain`→`SupervisorState` pending refit, `pause`/`resume`/`adjust_params`→`ConfigAdjuster`, `rebalance`→`PortfolioOrchestrator`, `escalate`→log/alert only. Daily counters cap retrains and param adjusts. |
| `heartbeat.py` | Atomic JSON marker (`architect_heartbeat.json`, `os.replace`). `is_active()` lets the legacy `sibyl supervisor watch` timer no-op while the architect is alive, so the supervisor cycle never double-runs. Best-effort — write failure never breaks the tick. |

## CLI

```bash
sibyl architect start --once --dry-run    # single tick, propose-only
sibyl architect start                      # continuous daemon (dry_run defaults True)
sibyl architect status                     # snapshot/decision counts + recent decisions + corrs
sibyl architect reason --query "..."       # manual Tier-3 deep analysis
```

## Operative Thresholds / Knobs / Gotchas

- **`dry_run` defaults `True`** (`ArchitectConfig.dry_run = True  # Default safe`). Actions are only *executed* when explicitly run live; in dry-run they're logged with `"dry_run": True`. `ActionCatalog` also short-circuits to log-only when `dry_run`.
- **Adaptive tick intervals** (`config.py`): `tick_interval_base_s=300.0` (5 min), `tick_interval_crisis_s=60.0` (any watcher emergency), `tick_interval_calm_s=1800.0` (no positions), `tick_interval_night_s=3600.0` (US markets closed, 1–13 UTC, only when non-crypto positions exist).
- **LLM budget** (`ArchitectLLMConfig`): `daily_budget_usd=2.00`, `reserve_pct=0.20` (keep 20% for emergencies), `max_reasoning_steps=5`. `tier1_model`/`tier2_model` = `claude-haiku-4-5-20251001`, `tier3_model` = `claude-sonnet-4-5-20250929`. Reasoning needs `ANTHROPIC_API_KEY` set *and* the `claude_cli` import available; otherwise (or when `LLMBudgetTracker.can_spend()` is False) it silently uses `_heuristic_analysis`.
- **Reasoning trigger threshold**: `DecisionEngine` uses `pnl_correlation_threshold=0.6` (note: distinct from `CrossDomainConfig.pnl_correlation_threshold=0.5`, which is the correlator's *flagging* threshold). The daily-digest trigger fires once at `hour == 6` UTC.
- **Guardrails** (`GuardrailsConfig`): `max_retrains_per_day=3`, `max_param_adjustments_per_day=10` (daily counters reset on UTC date change), `emergency_drawdown_pct=0.15`. `pause`/`resume`/`rebalance`/`escalate` are always permitted; only `retrain`/`adjust_params` are counted.
- **Heuristic escalation rules** (`reasoning.py`): drawdown `> 0.10` → escalate (confidence 0.7); kill switch on → escalate (0.9); a flagged correlated pair → rebalance (0.5).
- **Feedback** (`FeedbackConfig`): `confounder_window_days=7` (interventions are only evaluated after this maturation delay), `causal_confidence_threshold=0.5` (below this → outcome `confounded`), `min_interventions_for_track_record=10`. Confounder penalties: regime_change −0.3, multiple_interventions −0.2, fomc_event −0.2, vix_spike/data_event −0.15.
- **DuckDB optional**: no DuckDB (or `:memory:`) → knowledge graph is disabled (logged warning, all queries return empty); the daemon still ticks. Default `db_path="data/architect.duckdb"`, `log_path="data/architect_log.jsonl"`, `data_dir="data"`.
- **Heartbeat staleness**: `DEFAULT_STALE_AFTER_S = 600.0` (10 min, 2× base tick). A future-dated, corrupt, or unreadable heartbeat is treated as "not active" so the legacy timer keeps running.
- **Wiring is opt-in**: the daemon's collaborators are `None` until injected. Constructing `ArchitectDaemon` alone collects state + ingests to the graph but runs no watcher / cross-domain / reasoning / actions / feedback.

## See also

- CLAUDE.md Module Map — `src/sibyl/architect/`: "Autonomous supervisory daemon — wraps the supervisor with DuckDB knowledge graph + LLM reasoning + cross-domain causal loops."
- `docs/KEY_CLASSES.md` — full class catalog. Related: `src/sibyl/supervisor/` (the wrapped watcher/retrainer/analyst), `src/sibyl/monitoring/config_adjuster.py`, `src/sibyl/trading/portfolio_orchestrator.py`, `src/sibyl/learning/playbook_vector.py`.
