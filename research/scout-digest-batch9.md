# Research Scout Digest — Batch 9
# Generated from infrastructure source sweep (GitHub releases, Jane Street blog, Anthropic research, r/LocalLLaMA) 2026-03-12

## Infrastructure

### 9.1 XGBoost 3.2 Multi-Target Vector Leaf Trees [Tier 1]
**Sources**: GitHub dmlc/xgboost release 3.2.0 (2026-02-10)
**Finding**: XGBoost 3.2.0 introduces multi-target vector leaf trees — a single booster can now output multiple targets simultaneously with shared tree structure, reducing model count and enabling correlated multi-output learning. Also: GPU CUDA async memory pool (lower latency), CPU 2x histogram speedup, Pandas 3.0 compatibility, and improved categorical feature handling. The multi-target feature is particularly relevant for Sibyl's multi-output prediction tasks (win/spread/total in sports, directional/magnitude in crypto).
**Action**: Upgrade XGBoost from 2.x to 3.2.0. Evaluate multi-target vector leaf for sports models that currently train separate win/spread/total boosters (MLB, NHL). A single multi-target model could capture cross-target correlations (e.g., high-scoring games correlate with spread patterns). Also enables joint probability estimation for distribution models. Update pyproject.toml version pin and verify all 7 domain trainers work with new API.
**Files**: `pyproject.toml`, `domains/mlb/trainer.py`, `domains/nhl/trainer.py`, `domains/crypto/trainer.py`
**Effort**: ~4 hrs
**Domains**: mlb, nhl, crypto, nfl

### 9.2 DuckDB 1.5 Non-Blocking Checkpointing and VARIANT Type [Tier 2]
**Sources**: GitHub duckdb/duckdb release 1.5.0 (2026-03-10)
**Finding**: DuckDB 1.5.0 introduces non-blocking checkpointing (17% TPC-H improvement — WAL flushing no longer blocks readers), native VARIANT type for semi-structured data (JSON-like nested structures stored columnar), GEOMETRY type promoted to core, PEG parser extension, and Azure write support. Non-blocking checkpointing is relevant for Sibyl's concurrent DuckDB usage (LogQueryEngine, AdverseSelectionAnalyzer, monitoring dashboards). VARIANT type could simplify storage of heterogeneous market data (different contract schemas across exchanges).
**Action**: Upgrade DuckDB to 1.5.0. Test non-blocking checkpoint behavior with LogQueryEngine (which does concurrent reads during monitoring inserts). Evaluate VARIANT type for settlement event storage (currently using JSON columns in trade_log). Benchmark query performance on existing analytics workloads.
**Files**: `pyproject.toml`, `monitoring/log_query_engine.py`, `monitoring/adverse_selection_analyzer.py`
**Effort**: ~2 hrs
**Domains**: crypto, nfl, economics

### 9.3 OCaml Algebraic Effects for Concurrent Exchange Handlers [Tier 3]
**Sources**: Jane Street Tech Blog — "Algebraic Effects in OCaml Hardcaml" (2026)
**Finding**: Jane Street's Hardcaml library uses OCaml 5's algebraic effects for composable concurrent I/O without monadic boilerplate. Effects allow handlers to intercept, resume, or redirect computations — ideal for exchange client retry/timeout/circuit-breaker patterns. Current sibyl-dx exchange clients use Lwt (callback-based concurrency). Algebraic effects would enable direct-style concurrent code with composable error handling (e.g., different retry policies per exchange without threading them through every function signature).
**Action**: Evaluate OCaml 5 algebraic effects for sibyl-dx exchange clients. Current Lwt-based clients (Deribit, Alpaca, Kalshi, Polymarket) use monadic style. A prototype using effects for the Deribit REST client would test: (1) direct-style vs Lwt performance, (2) composable retry/circuit-breaker effects, (3) structured concurrency for parallel orderbook fetches. This is exploratory — only proceed if OCaml 5 effects are stable enough for production.
**Files**: `ocaml/lib/exchange/deribit_rest.ml`, `ocaml/lib/exchange/exchange_client.ml`
**Effort**: ~8 hrs
**Domains**: crypto, equities

### 9.4 Unix-Style Single-Run Agent Architecture for Supervisor [Tier 2]
**Sources**: r/LocalLLaMA u/ai_muse (921 upvotes, "After months of building multi-agent systems, the most effective architecture I found was Unix-style: single run() method per agent, stdin/stdout piping, no shared memory")
**Finding**: Highly upvoted post describing a battle-tested agent architecture pattern: each agent has exactly one `run(input) -> output` method, agents compose via piping (output of one is input to next), no shared mutable state, and a supervisor that orchestrates via simple dispatch tables. The poster reports this outperformed every framework-heavy approach (LangGraph, CrewAI, AutoGen) for reliability and debuggability. Key insight: "the moment agents share memory or negotiate, you get emergent chaos."
**Action**: Refactor Supervisor pipeline toward Unix-style composition. Current Supervisor (Watcher → Retrainer → Analyst) already has sequential flow but uses shared InterventionTracker state. Evaluate: (1) making each component pure `run(input) -> output` with serializable I/O, (2) replacing shared state with explicit message passing (Watcher output → Retrainer input → Analyst input), (3) adding a dispatch table for supervisor actions. This would improve testability and make it easier to add new supervisor components.
**Files**: `supervisor/watcher.py`, `supervisor/retrainer.py`, `supervisor/analyst.py`, `supervisor/intervention_tracker.py`
**Effort**: ~5 hrs
**Domains**: crypto, nfl, economics

### 9.5 Anthropic Agent Autonomy Measurement Framework [Tier 2]
**Sources**: Anthropic Research — "Measuring the autonomy of AI agents" (2026-02-18)
**Finding**: Anthropic published a framework for quantifying agent autonomy along dimensions: scope of actions, reversibility of actions, human oversight frequency, and consequence severity. They propose an "Autonomy Level" classification (AL-0 through AL-4) analogous to self-driving levels. Sibyl's Supervisor already operates at ~AL-2 (automated monitoring + human-gated retraining). The framework provides a structured way to think about which supervisor actions should be autonomous vs human-gated.
**Action**: Add autonomy level annotations to Supervisor actions. Currently, Watcher auto-runs (AL-2) but Retrainer requires implicit human approval (checks via InterventionTracker). Formalize: (1) classify each supervisor action by autonomy level, (2) add configurable gates per action type (e.g., model refit = AL-2 auto, strategy parameter change = AL-3 needs approval, kill switch = AL-1 always auto), (3) log autonomy decisions for audit. This provides a principled escalation framework as we increase automation.
**Files**: `supervisor/watcher.py`, `supervisor/analyst.py`, `config/schema.py`
**Effort**: ~3 hrs
**Domains**: crypto, nfl, economics

### 9.6 Pandas 3.0 Copy-on-Write Migration [Tier 1]
**Sources**: GitHub dmlc/xgboost 3.2.0 release notes (Pandas 3.0 compat), Pandas 3.0 changelog
**Finding**: Pandas 3.0 enables Copy-on-Write (CoW) by default — chained indexing (df["a"]["b"] = x) now raises, and all DataFrame operations return views that only copy on mutation. XGBoost 3.2.0 already added Pandas 3.0 compatibility. Sibyl's 516 Python files heavily use pandas; upgrading is inevitable and the longer we wait, the more code will break. Key changes: `inplace=True` deprecated on many operations, `.values` returns read-only arrays, chained assignment is an error.
**Action**: Audit and prepare for Pandas 3.0 CoW migration. Run Pandas 3.0 compatibility check across codebase: (1) grep for chained indexing patterns (`df[col][idx] =`), (2) grep for `.values` usage that assumes writability, (3) grep for `inplace=True` on deprecated methods, (4) create a migration checklist per domain. Don't upgrade yet — just prepare the audit and fix the most critical patterns. This is defensive infrastructure work.
**Files**: `domains/*/feature_extractor.py`, `domains/*/trainer.py`, `learning/*.py`, `monitoring/*.py`
**Effort**: ~6 hrs
**Domains**: nfl, crypto, mlb, nhl, economics, equities

### 9.7 Structured Concurrency for LiveTrader WebSocket Lifecycle [Tier 3]
**Sources**: Jane Street Tech Blog — "Testing Strategies for Concurrent Systems" (2026), DuckDB 1.5.0 non-blocking architecture
**Finding**: Jane Street's testing post describes structured concurrency patterns for ensuring resource cleanup in concurrent systems — every spawned task has a well-defined lifetime tied to a parent scope. DuckDB 1.5.0's non-blocking checkpoint architecture demonstrates similar principles at the storage layer. Sibyl's LiveTrader and StreamingTrader use asyncio with manual WebSocket lifecycle management (connect, subscribe, reconnect on failure). Structured concurrency would guarantee that all WebSocket connections, background tasks, and heartbeats are cleanly cancelled when the trader shuts down.
**Action**: Evaluate Python structured concurrency (asyncio.TaskGroup from Python 3.11+, or trio/anyio) for LiveTrader. Current implementation uses manual task tracking and SIGTERM handlers. TaskGroup would guarantee: (1) all child tasks cancelled on parent exit, (2) exception propagation from any child kills the group, (3) no leaked WebSocket connections. Start with a prototype refactor of StreamingTrader's dual-mode (WS+REST) task management.
**Files**: `execution/live_trader.py`, `execution/streaming_trader.py`, `exchanges/kalshi/websocket.py`
**Effort**: ~6 hrs
**Domains**: crypto, nfl, economics
