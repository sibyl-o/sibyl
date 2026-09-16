# Supervisory brain: checkpoint and registry audit

Source base: `4213fe4cde18738060cc66292bddfc8ff9658751`. This is a source and
producer/consumer contract audit. No daemon, model, registry entry, override,
trading book or deployed configuration was changed.

## Conclusion

The supervisor and Architect read several real trader outputs incorrectly.
This draft corrects observation of those outputs. It does not establish that
the Architect can safely actuate all of its advertised actions.

## Corrections

| Boundary | Before | Draft behavior |
|---|---|---|
| PnLTracker checkpoint → watcher/Architect/analyst | NAV was `cash + unrealized`. Buying a $300 position from a $1,000 book produced a fictitious 30% loss; opening a short produced a fictitious gain. | Shared `checkpoint_metrics` uses the writer's `initial + realized + unrealized` identity. Legacy summaries without a realized-PnL field retain their cash convention. |
| KillSwitch checkpoint → watcher/Architect | Readers used flat `kill_switch_active`, while `PnLTracker.save_checkpoint` writes `kill_switch.triggered`. | Nested latch is authoritative; flat legacy field is a fallback. |
| Weather checkpoint → watcher/analyst | `paper_*_state.json` never matched the deployed `paper_state_weather_v2.json`. | A shared known-file map adds that filename to both readers. The analyst retains its broader legacy reporting glob, so ensemble/futures/commodity books remain visible without expanding watcher actions. |
| ModelRegistry → Architect | Reader expected a `models` list; real JSON is keyed by model ID. It also ignored the configured PostgreSQL backend. | Uses `ModelRegistry.list_all()` and serializes its entries. A PG failure is logged and returns unknown/empty, without substituting a stale file. The reasoning prompt reads nested registry metrics with a legacy flat fallback. |
| Multiple paper books → domain win rate | Counts accumulated while win rate stayed at the first file's value. | Recomputes rate from aggregate wins/trades. The existing equity aggregation convention is retained. |
| Registry → bounded reasoning prompt | Domain/version ordering let deprecated crypto experiments exhaust the prompt before later domains' serving models. | Lists production, paper-active and shadow models first; collection retains all entries. |

The supervisor configuration explicitly defines its emergency threshold as a
fraction of **initial capital** (`configs/supervisor.toml`). That basis is
preserved. Trading risk's high-water-mark drawdown is a separate measure; this
draft does not redefine the emergency policy while fixing NAV inputs.

## Main producer and consumer locations

- `monitoring/pnl_tracker.py::record_fill`, `total_equity_cents`,
  `save_checkpoint`: cash, realized PnL, open cost and mark-to-market semantics.
- `risk/kill_switch.py::snapshot_state`: nested triggered state.
- `supervisor/checkpoint_metrics.py`: shared read-only interpretation and the
  watcher/analyst checkpoint inventory.
- `supervisor/watcher.py::_load_paper_states` → `SupervisorWatcher.run_cycle`:
  deterministic observations, refit queue and emergency recommendations.
- `supervisor/analyst.py::_build_state_summary`: input to the daily diagnosis.
- `architect/state_collector.py::collect` → `KnowledgeGraph.ingest_snapshot` →
  `CrossDomainCorrelator.analyze` → `DecisionEngine.needs_reasoning` →
  `ReasoningEngine.reason` → `ActionCatalog.execute`.

## Remaining brain/control gaps

These are source-confirmed findings, not claims that an action ran on gmk.

1. **Pause/resume has no reliable domain actuation contract.**
   `architect/actions.py::_do_pause/_do_resume` writes the global
   `data/monitor_overrides.json` and ignores the action's domain. It does not
   signal a trader. `LiveTrader._apply_override_reload` runs only after
   SIGUSR1, triggers on true, and has no false/clear branch. The factory's
   startup override handling reads two strategy parameters, not this latch.
   A successful file write is therefore not proof of a paused/resumed domain.
   `SupervisorWatcher._handle_emergency` uses the same sidecar.
2. **Supervisor retraining does not reload model weights.**
   `SupervisorRetrainer._deploy_model` changes the production registry label;
   `_signal_trader_reload` sends SIGUSR1. `LiveTrader._apply_config_reload`
   updates mutable config and poll interval, without reconstructing a plugin
   or resolving its model path. The newer sports/autopilot promotion paths use
   `autopilot/serving_restart.py`; the supervisor path does not. These are
   separate promotion routes and need common gate/actuation semantics.
3. **Advertised action safeguards are incomplete.**
   `GuardrailsConfig.require_confirmation_for` is not consulted by
   `ActionCatalog._guardrails_permit`; `supervisor/autonomy_gates.py` has no
   runtime caller in the inspected supervisor/Architect construction.
   `_do_retrain` uses unlocked load/save despite the shared `locked_state`
   contract. Missing adjustment inputs and caught rebalance exceptions can
   still result in `execute()` returning success. No new action path is
   enabled by this draft.
4. **Cross-domain analysis does not measure the quantities its labels imply.**
   `CrossDomainCorrelator._get_equity_series` drops timestamps, then
   `_compute_pnl_correlations` correlates truncated equity levels by array
   position. Unequal calendars and common trends can masquerade as shared
   returns. `_compute_regime_alignment` substitutes kill-switch agreement for
   a market regime: all healthy domains yield alignment 1.0. These should be
   labeled explicitly or replaced with timestamp-aligned return/regime data.
5. **File inventory is not process liveness.** Known filename maps retain
   historical books and omit other independently running books. This draft
   fixes the observed versioned weather filename but does not infer active
   books from every file under `data/`. A future inventory should use declared
   checkpoint ownership plus fresh process evidence.
6. **Optional dependency coverage:** the local DuckDB tests skip when DuckDB
   is unavailable. Passing deterministic-reader tests does not certify a live
   knowledge graph, LLM call, or action execution.

## Verification

Regression tests use actual `PnLTracker`, `KillSwitch`, `DrawdownMonitor` and
`ModelRegistry` writers, then consume their files through the real readers.
Open YES/NO/long/short positions, nested halts, legacy summaries, weather-file
discovery and both registry backends are covered. Initial failures included
8 incorrect-NAV cases, 2 invisible halts, missing weather discovery and both
registry contracts. The separate peak-drawdown experiment was **not adopted**:
the configuration explicitly specifies initial-capital loss.

Independent review found two further producer/consumer gaps: nested registry
metrics disappeared from the reasoning prompt, and the analyst still omitted
the versioned weather file. Both are corrected. Five new assertions failed
before implementation; a flat-metrics compatibility control passed. Regression
tests now carry real registry metrics through to the prompt and a real weather
checkpoint with an open position through to the analyst. Nested zero-valued
metrics remain authoritative. The shared inventory continues to be a declared
file list, not evidence that every included historical book is active.

```bash
PYTHONPATH=/private/tmp/sibyl-pipeline-brain-20260915/src \
  /Users/dro/rice/sibyl/.venv/bin/python -m pytest \
  tests/unit/architect tests/unit/supervisor \
  -o addopts='' --disable-socket --allow-unix-socket -q --tb=short
```

Final review followups preserve the analyst's existing glob-supported ensemble,
futures and commodity books, and prioritize serving identities before the
reasoning prompt's character limit. Four regressions first failed against the
initial draft. Final brain suites returned **322 passed, 15 skipped in 7.10s**;
Ruff and whitespace checks passed. Generated stats/module map were refreshed
from the tracked tree. `just pre-push` remains blocked by the baseline NFL
`season_week.py` documentation-coverage issue. Further independent review is
recorded in the overall pipeline audit and draft PR.
This audit cannot validate historical forecasts, station/contract
meaning, model quality, or the deployed book's economic performance.
