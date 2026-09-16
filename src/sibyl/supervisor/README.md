# Supervisor

Paper-trading oversight: watchers queue refits and request domain pauses, retrainers stage candidates, and the analyst produces a daily diagnosis. Sports promotions use their domain gate; other supervisor candidates remain staged. The optional four-level autonomy evaluator is not a wired runtime control.

## Components

| Module | Purpose |
|--------|---------|
| `watcher.py` | `SupervisorWatcher` — runs every 5 min, deterministic (no LLM). Loads paper states, replays settlements into `BayesianRefitTrigger` per domain, queues `PendingRefit` when due + cooldown expired, handles emergency drawdown pauses. |
| `retrainer.py` | `SupervisorRetrainer` — `train → validate → stage` in a unique artifact directory. Sports use `auto_promote_domain`; other domains require a dedicated promotion path. Records registry outcome separately from serving confirmation, with cooldown and intervention history. |
| `analyst.py` | `SupervisorAnalyst` — daily Claude Haiku diagnosis + meta-learning (~$0.001/call), budget-gated with heuristic fallback. Emits `data/supervisor_digest.json`. |
| `state.py` | `SupervisorState` (persisted at `data/supervisor_state.json`) + `PendingRefit`/`Intervention` dataclasses; `locked_state` context manager guards read-modify-write with an `fcntl.flock`. |
| `config.py` | `SupervisorConfig` + `RemoteTrainingConfig` (SSH GPU-worker training dispatch). |
| `checkpoint_metrics.py` | Shared reader of trader checkpoint NAV, loss from initial capital and nested kill-switch state; used by the watcher, analyst and Architect. |
| `domain_control.py` | Atomic versioned domain pause/resume requests and per-process acknowledgments. Independent of risk kill switches; consumed at LiveTrader/TradeExecutor submission and cancellation boundaries. |
| `validation.py` | `validate_candidate` / `ValidationResult` — relative regression gates comparing a candidate's metrics to the current production model. |
| `autonomy_gates.py` | `GateEvaluator` + `AutonomyGateConfig`/`AutonomyState` — 4-level autonomy (0 observe → 3 autonomous) gating actions on intervention track record, model health, maturity, and volatility regime. |
| `intervention_tracker.py` | `InterventionTracker` — evaluates pending interventions once their per-trigger horizon elapses, classifies improved/worsened/neutral, appends to the outcome ledger. |
| `outcome_ledger.py` | Append-only, idempotent `data/intervention_outcomes.jsonl` ledger (`append_outcome`/`load_ledger`/`summarize`); labelled (state, action, reward) substrate for the digest, Beta-posterior thresholds, and RLAIF. |
| `festina_check.py` | `FestinaStalenessCheck` — side-effect-free probe (`FestinaStalenessReport`) detecting two missed Tuesday Festina runs (ADR-002 discipline pattern #1). |
| `unix_runner.py` | `PipelineRunner` + `WatcherRunner`/`RetrainerRunner`/`AnalystRunner` — wraps each stage as a pure `run(input) -> RunResult` for composable piping with timeout/retry/fan-out. |

## Notes

- State, ledger, and digest are file-backed under `data/`; all writes are atomic / lock-guarded.
- Per-trigger evaluation horizons live in `outcome_ledger.EVALUATION_HORIZONS_HOURS`.
