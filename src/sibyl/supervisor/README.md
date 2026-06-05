# Supervisor

Autonomous oversight loop for Sibyl paper trading. Scans per-domain paper state on a 5-minute timer, queues model refits when a Bayesian accuracy trigger fires, retrains→validates→deploys candidates as a niced subprocess, and produces a daily Claude Haiku diagnostic digest. Every action is logged as an `Intervention` and meta-learned (improved/worsened/neutral) so the loop tracks whether its own decisions help.

## Three-timer architecture

```
        sibyl-supervisor-watch.timer (OnUnitActiveSec=5min)
                        │  sibyl supervisor watch
                        ▼
   ┌──────────────────── Watcher ────────────────────┐
   │ 1. load paper_*_state.json → per-domain metrics  │
   │ 2. replay settlements.jsonl → BayesianRefitTrigger│
   │ 3. should_refit() & cooldown clear → PendingRefit │
   │ 4. drawdown > emergency_drawdown_pct → pause      │
   │ 5. evaluate_pending() → outcome ledger            │
   └──────────────────────────┬───────────────────────┘
                              │  queues PendingRefit into
                              ▼  data/supervisor_state.json
   ┌──────────── Retrainer (on-demand) ───────────────┐
   │ pop highest-confidence refit → train subprocess   │
   │ → validate_candidate() vs production → register   │
   │ → promote → cooldown → SIGUSR1 trader reload      │
   └──────────────────────────────────────────────────┘

        sibyl-supervisor-digest.timer (OnCalendar=06:00 daily)
                        │  sibyl supervisor digest
                        ▼
   Analyst: Claude Haiku diagnosis + heuristic fallback → data/supervisor_digest.json
```

State (`data/supervisor_state.json`) is the shared spine. All read-modify-write cycles go through `locked_state()`, which takes an exclusive `fcntl.flock` on an adjacent `.lock` file so Watcher / Retrainer / Analyst never corrupt each other. The Retrainer holds the lock only for short state mutations — the training subprocess itself runs **outside** the lock so the Watcher and Analyst aren't blocked for the whole training duration.

The `watch` CLI defers to the architect daemon: if a fresh architect heartbeat is present under the data dir, the timer-driven cycle skips itself (set `SIBYL_SUPERVISOR_FORCE=1` to override) so the two orchestrators don't double-run.

## Component table

| File / Module | Purpose |
|---------------|---------|
| `watcher.py` | `SupervisorWatcher.run_cycle()`: deterministic 5-min scan — loads `paper_*_state.json`, replays new `settlements.jsonl` lines into per-domain `BayesianRefitTrigger`s (high-water-mark offset), queues `PendingRefit`s, handles emergency drawdown via `ConfigAdjuster`, drives intervention evaluation. No LLM. |
| `retrainer.py` | `SupervisorRetrainer.process_queue()`: pops the highest-confidence refit, runs `uv run sibyl train <domain>` as a niced subprocess (local or SSH-remote), validates the candidate, registers+promotes via `ModelRegistry`, sets cooldown, sends `SIGUSR1` to the paper trader to reload. |
| `analyst.py` | `SupervisorAnalyst.generate_digest()`: daily Claude Haiku diagnosis ("why are models underperforming"), budget-gated via `LLMBudgetTracker`, heuristic fallback when the LLM is unavailable. Writes `data/supervisor_digest.json`. |
| `state.py` | `SupervisorState` (JSON-persisted: pending refits, active retrain, refit history, interventions, cooldowns) + `locked_state()` `fcntl.flock` context manager + stale-retrain auto-expiry. `PendingRefit` / `Intervention` dataclasses. |
| `config.py` | `SupervisorConfig` (thresholds, paths, analyst model/budget) + `RemoteTrainingConfig` (SSH GPU worker). Loaded from `[supervisor]` in `configs/supervisor.toml`. |
| `validation.py` | `validate_candidate()`: relative-to-production gates (accuracy / AUC / Brier / min-features). No production model ⇒ candidate passes (minus the min-features sanity check). |
| `intervention_tracker.py` | `InterventionTracker`: meta-learning. Per watch cycle, grades pending interventions once their per-trigger horizon elapses (`improved`/`worsened`/`neutral`) and appends to the outcome ledger. Also `check_sharpe_decay()` and `summarize_track_record()`. |
| `outcome_ledger.py` | Append-only labelled-outcome ledger (`data/intervention_outcomes.jsonl`) for downstream SSL (daily digest, Beta-posterior thresholds, RLAIF). Per-trigger `EVALUATION_HORIZONS_HOURS`, idempotent on `(timestamp, domain, trigger)`, plus `load_ledger()`/`summarize()`. |
| `autonomy_gates.py` | `GateEvaluator` + `AutonomyGateConfig`: 4-level autonomy ladder (observe→recommend→act-confirm→autonomous) gated on intervention success rate, maturity hours, calibration/accuracy health, and crisis regime. Stateless evaluator. *(Not yet wired into the live Watcher/Retrainer/Analyst loop — no module imports `GateEvaluator`.)* |
| `festina_check.py` | `FestinaStalenessCheck`: probes `festina_runs.run_at` and reports `FestinaStalenessReport(is_stale, probe_error, …)`. Pure probe (no side effects) the Watcher folds into its cycle summary — surfaces a broken weekly Festina cadence (ADR-002 discipline pattern #1). |
| `unix_runner.py` | `PipelineRunner` + `WatcherRunner`/`RetrainerRunner`/`AnalystRunner`: wraps each stage as a pure `run(RunInput) -> RunResult` for Unix-pipe-style composition with timeout/retry. Stub-compatible entry points for tests and composition. |

## Operative thresholds / knobs / gotchas

`SupervisorConfig` defaults (`config.py`) — override in `configs/supervisor.toml` `[supervisor]`:

| Key | Default | Notes |
|-----|---------|-------|
| `dry_run` | `True` | **Safe by default — no actions until explicitly enabled.** |
| `enabled` | `False` | Master enable. |
| `watch_interval_seconds` | `300.0` | 5 min (matches `OnUnitActiveSec=5min`). |
| `default_accuracy_threshold` | `0.52` | `BayesianRefitTrigger` accuracy floor. |
| `default_min_observations` | `30` | Min settlements before a refit can trigger. |
| `emergency_drawdown_pct` | `0.15` | Drawdown above this → emergency pause via `ConfigAdjuster`. |
| `emergency_intervention_cooldown_hours` | `6.0` | Dedup window: a sustained drawdown emits at most ~4 rows/day, not ~288. |
| `max_concurrent_retrains` | `1` | One retrain at a time. |
| `retrain_nice` | `10` | Niced via `os.setpriority` after `Popen`. |
| `analyst_model` | `"claude-haiku-4-5-20251001"` | Daily digest model. |
| `analyst_daily_budget_usd` | `0.01` | Budget-gated via `LLMBudgetTracker`. |
| `domain_cooldown_hours` | crypto 48 / nfl,nhl,mlb 168 / economics 24 / weather 72 / equities 72 | Per-domain post-deploy cooldown. |

Other gotchas:

- **Stale-retrain self-heal**: `STALE_RETRAINING_HOURS = 6` (`state.py`) — `locked_state(..., expire_stale_retraining=True)` clears `active_retraining` when its `started_at` is older than 6h, recovering from crashed training processes.
- **`_DB_DOMAINS = {"nfl", "mlb", "nhl"}`** (`retrainer.py`) require local PostgreSQL — they always train locally even when `remote_training.enabled`. Remote training falls back to local on unreachable host or failed data sync.
- **Settlement replay** reads from `logs/trading/settlements.jsonl` (preferred) then `data/settlements.jsonl`, tracking a high-water-mark offset (`_replay_offset.json`) so each line is replayed once. Null-numeric guard (`predicted_prob`/`realized_pnl_cents`) added after a 2026-05-13 crash on explicit `null` settlement fields.
- **Festina probe is opportunistic**: absence (dry runs, pre-migration deploys, missing `festina_runs` table) surfaces as `festina.enabled=False` in the cycle summary rather than a crash. `probe_error` is distinct from `is_stale` (DB-outage vs genuine staleness).
- **Analyst Claude backend**: defaults to the `claude` CLI (subscription-billed via Claude Code Max); set `SIBYL_CLAUDE_BACKEND=api` (with `ANTHROPIC_API_KEY`) for per-call SDK billing.
- **Retired paper books**: `paper_weather_fx_state.json` + `paper_equities_state.json` were dropped from `_PAPER_STATE_PATTERNS` on 2026-06-04 (orphan zombie books).
- All monetary values are **cents** (no floats for money).

## CLI

```bash
sibyl supervisor watch [--dry-run]          # one Watcher cycle (timer: every 5 min)
sibyl supervisor retrain [--dry-run]        # process one pending refit
sibyl supervisor digest                     # daily Analyst digest (timer: 06:00)
sibyl supervisor status                     # pending refits, cooldowns, track record
sibyl supervisor outcomes [--ledger PATH]   # per (domain,trigger) outcome summary
sibyl supervisor backfill-outcomes [--dry-run]
sibyl supervisor approve <domain>           # manual promote of a staged model
sibyl supervisor rollback <domain>          # revert to last deprecated model
```

Systemd: `sibyl-supervisor-watch.{service,timer}` (5 min), `sibyl-supervisor-digest.{service,timer}` (daily 06:00). Retrainer has no timer — it runs on demand.

## See also

- CLAUDE.md Module Map → `src/sibyl/supervisor/` row.
- `docs/KEY_CLASSES.md` for the full class catalog.
- `src/sibyl/architect/` wraps this supervisor with a DuckDB knowledge graph + LLM reasoning daemon (and the heartbeat that this loop defers to).
