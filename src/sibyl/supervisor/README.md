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

## Runtime evidence

`runtime_receipts.py` checks `LiveTrader` lifecycle receipts against a read-only
Linux `/proc` census and the operator's `expected_books.json` declaration in the
control directory. Watcher summaries and Architect snapshots expose the result.
The declaration is required: observed processes cannot silently shrink the cohort
when a required daemon disappears. Missing declarations produce unknown evidence;
this change creates no deployed declaration or receipt.

Each declared book needs absolute `book_id` (checkpoint path), `config_path`,
`config_sha256` (canonical SHA256 of the declared input configuration), sorted `domains`,
and `mode`. The top-level JSON is `{"schema_version": 1, "books": [...]}`.
An optional `models` map per book binds a domain to `model_id`, integer `version`,
and `artifact_sha256`. A label without the content expectation cannot confirm
serving. Runtime receipts include requested labels separately from loaded hashes.
The declaration should come from the reviewed intended fleet/config/artifacts;
do not regenerate it from whichever receipts happen to be present.

Set the same absolute `SIBYL_SUPERVISOR_CONTROL_DIR` for traders, Watcher and
Architect. Confirmation is limited to the local host's `sibyl run` books;
unsupported paper unit/script processes make it incomplete. Both systemd scopes
are observed through kernel processes. Unreadable census, reused PIDs, stale or
future receipts, duplicate owners, stopped/missing books and config mismatches
refuse confirmation. Freshness is 60 seconds; LiveTrader updates every 15 seconds,
independently of trading cadence. Per-book cancellation observations must match
the current request and remain fresh themselves.

This is point-in-time evidence. It does not fence future process starts, discover
untracked venue orders, retract already in-flight submissions, or certify other
hosts. Restart-request receipts and promotion outcomes still do not themselves
confirm serving. The first complete artifact adapter covers NFL; other domains
retain explicit incomplete evidence until their entire consumed artifact path is
covered.

## Effective configuration coverage

`config_sha256` identifies declared input only (`config_identity_scope` is
`declared_input`). Factory sidecars and later strategy/risk overrides can change
running behavior without changing that hash. `serving[domain].artifact_confirmed`
reports only complete inventory plus matching loaded artifact evidence. The
stronger `confirmed` and `configuration_confirmed` remain false with
`effective_configuration_unattested`, even when every artifact matches. Effective
strategy/risk configuration adapters and revision-bound override acknowledgments
remain required follow-up work; this slice does not certify those settings.


`reloads` now carries per-book TOML and configured-sidecar observations with the
original application time, source-content digest and applied/unapplied field
paths. Unsupported TOML fields require restart. These are bounded application
receipts; broad `configuration_confirmed` remains false. `config_digest` excludes
private reload counters/timestamps: use this helper when preparing new expected
book declarations, since hashes made by the older bookkeeping-inclusive helper
are not interchangeable. See `execution/runtime_reload.py` and the execution
README for supported recipients and limits.
