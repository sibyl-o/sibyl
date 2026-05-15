# 06 — Festina (equities · value · options · futures)

Equities is the only ADR-002 production loop. This doc traces all 4 sub-streams of equities Festina, with status against ADR-002 / ADR-003 plans.

## Festina core (ADR-002)

```mermaid
flowchart LR
  S1[7+3 SignalSources] --> CC[ConvictionComposite.score]
  CC --> CS[ConvictionScore per ticker]
  CS --> VF[verdict_from_score → HOLD/WATCH/TRIM/EXIT]
  CS --> AL[ConvictionAllocator<br/>SLSQP convex QP]
  VF --> PO[plan_orders<br/>executor.py]
  AL --> PO
  PO --> CLI[sibyl festina execute]
  CLI --> BR[Public.com / Alpaca]
  BR --> SH[FestinaShadowPortfolio]
  BR --> RF[FestinaRunRepository PG]
  RF --> AUF[autofit_weights<br/>per-source IC IR refit]
  AUF --> CC
```

### Source roster (10 declared in `DEFAULT_WEIGHTS`, `trading/festina/__init__.py:74-87`)

| Source | Weight | Status | Adapter | OCaml/UW |
|---|---|---|---|---|
| `equities_v7` | **0.20** | **W (live)** | `equities_v7_source.py` (TODO: not in sources/) | Python — direct from `equities_v7` registry model |
| `accumulation` | **0.20** | S (shadow) | `_file_backed.py` | A/D line proxy; emitter on UW side |
| `dark_pool` | **0.15** | S (shadow) | `_file_backed.py` | UW `uw_flow_fetcher.py` |
| `analyst` | **0.13** | S (shadow) | `_file_backed.py` | FMP grades/growth/estimates |
| `options_flow` | **0.11** | S (shadow) | `_file_backed.py` | UW `uw_options_fetcher.py` |
| `fundamentals` | **0.11** | S (shadow) | `_file_backed.py` | FMP fundamental scores |
| `insider` | **0.10** | S (shadow) | `_file_backed.py` | UW `uw_insider_fetcher.py` |
| `vol_term` | **0.00** | M (waiting on OCaml writer) | `_file_backed.py` | OCaml `Live_surface.write_to_ipc` — **not yet written** |
| `vrp` | **0.00** | M (waiting on OCaml writer) | `_file_backed.py` | OCaml emitter — not yet written |
| `stress_headroom` | **0.00** | M (waiting on OCaml writer) | `_file_backed.py` | OCaml emitter — not yet written |

Sum of weights = 1.0 (verified by `tests/unit/trading/test_default_weights.py` per docstring).

### File-backed contract

Per `sources/_file_backed.py:14-22`:

```json
{
  "as_of": "2026-04-18T12:00:00+00:00",
  "source": "equities_v7",
  "scores": {"AAPL": 1.234, "MSFT": 0.891, ...}
}
```

Adapter behavior on missing/malformed artifact: log a warning and return `{}` (line 32-50). FestinaConfig's `min_sources` guard skips the run when sources < threshold. **Safe to deploy half-complete** — that's the documented Bucket A design.

### Scoring entry points

| Entry | Module | Cadence |
|---|---|---|
| `sibyl score-ocaml-vol-term --stub` / `--live` | `cli/score_ocaml_festina_cli.py` | `sibyl-festina-ocaml-scoring.timer` (system) |
| `sibyl score-ocaml-vrp --stub` / `--live` | same | same |
| `sibyl score-ocaml-stress-headroom --stub` / `--live` | same | same |
| `sibyl score-uw-insider` | `cli/score_uw_cli.py` | `sibyl-festina-uw-scoring.timer` |
| `sibyl score-uw-dark-pool` | same | same |
| `sibyl score-uw-options-flow` | same | same |

The OCaml `--live` path reads `${IPC_BASE_DIR:-/tmp/sibyl-dx}/{vol_term,vrp,stress_headroom}.json` written by `Live_surface.write_to_ipc` (line 22 of CLI module): *"Note: as of 2026-05, the OCaml-side IPC writers do not exist yet."* **Phase B item #5** (per the prior plan-ledger entry in the user's prompt).

### Run pipeline

`trading/festina/runner.py:run_pipeline` is purely functional — no I/O. Returns a `FestinaRunResult` with:
- `as_of`
- `scores: dict[ticker, ConvictionScore]`
- `verdicts: dict[ticker, HOLD/WATCH/TRIM/EXIT]`
- `sources_fired: tuple[str, ...]`
- `briefing_md` (rendered markdown)
- `config_hash`

`FestinaRunRepository` (`trading/festina/repo.py`) does the PG persistence: `insert_run_and_shadow` is atomic.

### Allocator

`ConvictionAllocator` (`trading/festina/allocator.py`) — long-only convex QP via scipy SLSQP. `AllocatorConfig`: max_position, max_positions, min_conviction, gross_exposure (inequality), sector_caps, turnover_penalty, prior_weights. `_feasible_x0` is sector-cap-aware greedy.

### Executor

`plan_orders` (`trading/festina/executor.py`) — pure planner. Reads target_weights + current_positions + prices + verdicts → OrderPlan. EXIT closes, TRIM actively reduces by 25%, HOLD/WATCH respects allocator. Reduce-only sells, sells-before-buys.

### Autofit

`autofit_weights` (`trading/festina/autofit.py`) — Bayesian-shrinkage IR-weighted refit with min-periods linear ramp; clips negative IR to 0.

**Until OCaml emitters ship**, the autofit ramp on `vol_term` / `vrp` / `stress_headroom` is starved of IC observations → weights stay at 0. Operator never has to make a manual keep/kill call: the data does (per the user's prompt-ledger insight).

### Festina systemd cadence

| Timer | When | Service |
|---|---|---|
| `sibyl-festina-run.timer` | weekly | runs the conviction → verdict pipeline |
| `sibyl-festina-execute.timer` | post-run | executes the OrderPlan |
| `sibyl-festina-backfill.timer` | weekly | runs `excess_forward_return` for IC backfill |
| `sibyl-festina-uw-scoring.timer` | nightly | writes UW source artifacts |
| `sibyl-festina-ocaml-scoring.timer` | nightly | writes OCaml source artifacts (stub mode today) |
| `sibyl-festina-v7-bootstrap.timer` | once | initial equities_v7 source bootstrap |
| `sibyl-festina-cohort-backfill.timer` (user) | weekly | 90d cohort partial-IC backfill |
| `sibyl-festina-composite-backfill.timer` (user) | daily 03:30 UTC | composite stats |
| `sibyl-festina-partial-ic-backfill.timer` (user) | weekly | 30d partial-IC cold-start companion |
| `sibyl-festina-ic-alert.timer` | weekly | IC alert if below floor |
| `sibyl-festina-nightly.timer` | nightly | composite stats rollup |

R-FEST-1 (PR #85) added the `festina_run_overdue` red banner to the dashboard if a Festina run misses its window.

## Value sub-stream (`equities/value_portfolio.py`)

`ValuePortfolioBuilder.build()` — takes cross-sectional rankings + quality data + sector map + regime state, returns a concentrated quality-filtered sector-diversified portfolio.

| Knob | Default | Effect |
|---|---|---|
| `n_positions` | 20 | concentration |
| `max_sector_pct` | 0.25 | sector cap |
| `min_piotroski_f` | 5 | quality floor |
| `min_altman_z` | 2.0 | bankruptcy floor |
| `equal_weight` | True | vs conviction-weighted |
| `max_position_weight` | 0.10 | name cap |
| `rebalance_threshold` | 0.15 | drift threshold |

**Status: W.** Used in quarterly value-style rebalances, separate from the weekly Festina cadence. Not wired to a systemd timer; called via `sibyl equities value-rebalance` CLI.

## Options sub-stream (`equities/options_signals.py`)

`OptionsSignalGenerator` — converts directional equity forecasts (from XGBoost or Claude analyst) into specific option contract signals. Writes to IPC for OCaml `sibyl-dx` to price, risk-manage, and execute.

Signal flow:
```
Python equities model.predict() → OptionsSignalGenerator
  → find ATM option ~30 DTE
  → write signal to IPC (/tmp/sibyl-dx/options_signals.json)
  → OCaml signal_consumer.ml reads
  → OCaml strategy (covered_call.ml / csp_strategy.ml / etc) executes
```

**OCaml strategies present (`ocaml/lib/trading/`):**
- `covered_call.ml` + `covered_call_strategy.ml` — sell CC on holds
- `csp_strategy.ml` — cash-secured puts on watches
- `collar_strategy.ml` — protective collar
- `protective_put_strategy.ml` — downside hedge
- `butterfly_strategy.ml`, `iron_condor_strategy.ml`, `calendar_spread_strategy.ml`, `dispersion_strategy.ml`, `ratio_spread_strategy.ml`, `earnings_straddle_strategy.ml`, `gamma_scalp_strategy.ml`, `put_write_strategy.ml`, `vrp_strategy.ml`
- `market_maker.ml` (Avellaneda-Stoikov)
- `delta_hedge.ml` + `deep_hedger.ml` (NN + analytical fallback)
- `vol_arb.ml` (SVI/SABR/Heston/Rough Heston)

**Status: W (covered_call / csp / collar wired; advanced strategies present but require operator config).** ADR-002 explicitly retired standalone retail options market-taking but kept overlays.

## Futures sub-stream (ADR-003)

### TSMOM (`trading/futures/tsmom_strategy.py`)

Moskowitz/Ooi/Pedersen (2012) Time-Series Momentum: at month-end, look at trailing 12-mo return on continuous-contract series; long if positive, short if negative. Vol-targeted multi-asset overlay.

### Equity-index beta hedge (`trading/futures/equity_index_beta_hedge.py`)

Hedges the Festina equity book's beta with a small short MES (or ES) position. Computes `dollar_beta = Σ (position_value × per_ticker_beta)`, divides by per-contract dollar exposure, clamps by `max_hedge_contracts`. Refuses to emit a long signal regardless of market direction (pure overlay).

### Wiring status

- **No `sibyl-futures-*.service` or `.timer` in `deploy/systemd*/`** — futures strategies present but not wired to a paper-trader service.
- **No `paper_futures.toml`** in `configs/`.
- **IBKR client supports CME futures** (`exchanges/ibkr/`) but futures runner not in `cli/factory.py`.
- **Per ADR-003 §Phased rollout**: phased deployment. Phase 1 = paper validation. Currently the strategies exist; need a `LiveTrader` wrapper config to start the paper soak.

**Verdict: S (code present, runtime not wired).** Phase B item #6: wire `sibyl-paper-futures.service` reading `configs/paper_futures.toml` calling `LiveTrader` with TSMOM + beta-hedge strategies registered. Per ADR-003: `futures_share=0.30` alongside `equity_share=0.70` in `PortfolioOrchestrator`.

## Findings

| # | Severity | Finding | Where |
|---|---|---|---|
| FE1 | BLOCK_DEPLOY | OCaml-side IPC writers for `vol_term` / `vrp` / `stress_headroom` not implemented. Three Festina sources stay at weight=0 because no artifact ever lands. Phase B item #5 / Bucket #15 in the user's plan-ledger. | `ocaml/lib/trading/live_surface.ml` (no `write_to_ipc`) |
| FE2 | WARN | Futures sub-stream code complete but no `LiveTrader` paper-runner. ADR-003 Phase 1 (paper validation) cannot start without a service. Phase B item #6. | `trading/futures/`, `deploy/systemd*/` (no futures service) |
| FE3 | WARN | `equities_v7_source.py` adapter name is referenced in `sources/__init__.py:36` docstring but the file is not in `trading/festina/sources/` — only `_file_backed.py` is present. Either equities_v7 reads via a different code path or this adapter is named-but-not-shipped. Verify on gmk. | `trading/festina/sources/` |
| FE4 | INFO | Festina shadow promotion: 4 entries in `DEFAULT_WEIGHTS` at weight 0.0 (`vol_term`, `vrp`, `stress_headroom`) — code-config docs the plan; ADR-002 §Session 2 work items still open. | `trading/festina/__init__.py:74-87` |
| FE5 | INFO | Festina has the cleanest dashboard story (per 2026-05-13 audit `festina.md`). PR #85 added `festina_run_overdue` banner. | PR #85 |
| FE6 | INFO | UW source emitters at `sibyl score-uw-*` CLIs implement the same FileBackedSource contract; nightly via `sibyl-festina-uw-scoring.timer` writes artifacts under `data/festina/uw_*.json`. | `cli/score_uw_cli.py`, `sibyl-festina-uw-scoring.timer` |
| FE7 | INFO | OCaml strategies are 16 in count; only 3 (covered_call / csp / collar) are exercise paths Festina would auto-route. The remainder need operator-explicit signal generation. | `ocaml/lib/trading/*.ml` |
