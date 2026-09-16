# Architect

Autonomous supervisory daemon that wraps the existing supervisor (watcher/retrainer/analyst) with cross-domain awareness, a DuckDB knowledge graph, budget-routed LLM reasoning, and causal feedback loops. Most ticks are deterministic-only; LLM reasoning fires only on specific triggers to stay within a small daily budget.

## Components

| Module | Purpose |
|--------|---------|
| `config.py` | `ArchitectConfig` + sub-configs (LLM budget/model routing, cross-domain thresholds, feedback, guardrails). |
| `daemon.py` | `ArchitectDaemon` — async event loop with adaptive tick intervals; `--once` single-tick mode and continuous mode with systemd watchdog (LiveTrader-style signal handling). |
| `state_collector.py` | `StateCollector` → `SystemSnapshot`/`DomainSnapshot`; reads all Sibyl sources (paper state, allocation, settlements, refit triggers, LLM budget, supervisor state, model registry) into one snapshot. |
| `decision_engine.py` | `DecisionEngine` — decides when LLM reasoning is needed (PnL correlation, regime change, worsened interventions, ambiguous refit, daily digest, manual request) and prioritizes actions. |
| `cross_domain.py` | `CrossDomainCorrelator` — correlates positive finite NAV returns over matching timestamp intervals and detects concurrent drawdowns. Missing or constant evidence is null; market-regime alignment is unavailable. |
| `reasoning.py` | `ReasoningEngine` — multi-step Haiku/Sonnet chains with budget routing and heuristic fallback; injects matching playbooks. `anthropic` optional. |
| `actions.py` | `ActionCatalog` — daily limits and configured confirmation requirements; locked refit enqueue and scoped pause requests. Rebalance refuses without a portfolio data provider. |
| `feedback.py` | `FeedbackLoop` — causal analysis of interventions with confounder detection (regime/FOMC/VIX/data events), causal-confidence scoring, and track-record aggregation. |
| `knowledge_graph.py` | `KnowledgeGraph` — DuckDB-backed store (six tables: domain health, model events, correlations, interventions, decision audit, research-performance gaps). `duckdb` optional. |
| `heartbeat.py` | Orchestrator-active marker file (atomic JSON write) so the architect and the legacy `sibyl supervisor watch` timer coexist without double-running the supervisor cycle. |

## Notes

- LLM (`anthropic`) and `duckdb` are optional — modules degrade to heuristics / no-op when absent.
- New return correlations use `cross_domain_nav_return_corr`; legacy equity-level rows remain untouched in `cross_domain_corr` and are excluded from current summaries.
- Pause/resume writes a domain request under `data/domain_controls/`. LiveTrader blocks submissions and cancels tracked resting orders; `acks/<domain>-<pid>.json` reports that process's revision and cancellation status. An acknowledgment is not a fleet inventory. Resume never clears a risk kill switch.
- `heartbeat.py` is the coexistence lock: a fresh heartbeat makes the supervisor-watch timer exit as a no-op (stale after 600s default).
