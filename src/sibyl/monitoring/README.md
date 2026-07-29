# Monitoring

Observability layer: P&L tracking, structured trade logging, alerting, calibration diagnostics, SHAP drift monitoring, log querying, and performance reporting.

## Architecture

```
                         Fills / Settlements
                              │
              ┌───────────────┼───────────────┐
              ▼               ▼               ▼
       ┌──────────┐   ┌──────────────┐  ┌──────────────┐
       │   PnL    │   │    Trade     │  │    Alert     │
       │ Tracker  │   │   Logger     │  │   Manager    │
       │(FIFO P&L)│   │  (JSONL)     │  │  (webhook)   │
       └────┬─────┘   └──────┬───────┘  └──────────────┘
            │                │
            ▼                ▼
       Checkpoint        trades.jsonl ──▶ LogQueryEngine
       (JSON)                              (DuckDB)
            │
            ▼
       DrawdownMonitor ──▶ CVaRGate (tail risk)
            │
            ▼
       PerformanceReport (summary stats)

                    Offline Analysis
                         │
              ┌──────────┼──────────┐
              ▼          ▼          ▼
       ┌──────────┐ ┌─────────┐ ┌──────────┐
       │Calibration│ │  SHAP   │ │   Log    │
       │  Auditor  │ │ Monitor │ │  Query   │
       │(Brier,ECE)│ │(KS test)│ │ (DuckDB) │
       └──────────┘ └─────────┘ └──────────┘
```

## PnL Tracker

Real-time P&L aggregation from fills, positions, and settlements using FIFO matching.

### Key Mechanics

- **Cash tracking**: starts at `initial_equity_cents`, decremented on buys, incremented on sells
- **FIFO matching**: closing fills match against oldest open fill for realized P&L
- **Settlement**: `record_settlement(contract_id, payout)` closes entire position at payout price
- **Flip detection**: FIFO warns if closing side exceeds open quantity (position flip)
- **Checkpoint**: `save(path)` / `load(path)` for crash recovery, includes KillSwitch + DrawdownMonitor state

### Equity Computation

```
total_equity = cash_cents + unrealized_pnl_cents
unrealized_pnl = sum(position_qty * (current_price - avg_entry))
```

## Trade Logger

Structured JSONL logging with automatic rotation via `RotatingFileHandler`.

### Event Types

| Event | Fields |
|-------|--------|
| `signal` | contract_id, side, quantity, price, edge, model_prob, confidence, strategy, risk_result |
| `fill` | contract_id, side, price, quantity, pnl_cents |
| `reject` | contract_id, reason, layer |
| `kill_switch` | reason, value, threshold, equity |
| `equity_snapshot` | cash, unrealized, total, positions |

### Trace ID Injection

`LiveTrader` sets a UUID trace ID per poll cycle via `structlog.contextvars.bind_contextvars(trace_id=...)`. The `TradeLogger` reads this from the context, enabling end-to-end signal-to-fill tracing across JSONL entries.

As of 2026-05-13 (audit R-P1-1), `SettlementEvent` carries `trace_id` and `PgEventBus._serialize_settlement` persists it into `sibyl_events.payload.trace_id` — so cross-process subscribers (calibration tracker, learning loop, supervisor watcher) can correlate settlements back to their originating signal trace via PG join, not just `(contract_id, time window)` fuzzy match.

**Remaining gap** (audit R-P1-2, deferred): the Python↔OCaml IPC messages at `src/sibyl/ipc/message.py` (`MLSignal`, `PositionEntry`, `PositionLedger`, `HaltState`, `Heartbeat`, `RegimeIPC`) do not yet carry a `correlation_id`, so OCaml-side actions (delta hedge, deep-hedge fills) cannot be linked back to the originating Python trace by ID — only by wall-clock timestamp + instrument.

### Health Monitoring

`TradeLogger` tracks I/O failures via `_MonitoredRotatingHandler`. The `is_healthy` property returns False when recent write failures exceed a threshold, signaling the LiveTrader to raise an alert.

### Configuration (`TradeLoggerConfig`)

| Parameter | Default | Description |
|-----------|---------|-------------|
| `log_dir` | "logs/trading" | JSONL output directory |
| `max_file_size_mb` | 50 | Rotate after 50MB |
| `rotate_count` | 10 | Keep 10 rotated files |

## Alert Manager

Dispatches alerts with per-title cooldown. Always logs locally; optionally POSTs to a webhook (Slack, Discord, PagerDuty).

| Feature | Description |
|---------|-------------|
| **Cooldown** | Per-title, default 300s (prevents alert fatigue) |
| **Retry** | 3-attempt webhook POST with backoff |
| **Levels** | `INFO`, `WARNING`, `CRITICAL` |
| **Payload** | JSON with level, title, message, timestamp, hostname |

### Configuration (`AlertConfig`)

| Parameter | Default | Description |
|-----------|---------|-------------|
| `webhook_url` | None | Slack/Discord/PagerDuty URL |
| `alert_cooldown_seconds` | 300 | Per-title cooldown |
| `enabled` | True | Master enable switch |

## Calibration Auditor

Unified calibration diagnostics for all domains. Powers the `sibyl calibrate` CLI.

### Brier Decomposition (Murphy 1973)

```
Brier Score = Reliability - Resolution + Uncertainty
```

| Component | Meaning |
|-----------|---------|
| **Reliability** | How close predicted probs are to observed frequencies (lower = better) |
| **Resolution** | How much predictions deviate from base rate (higher = better) |
| **Uncertainty** | Inherent uncertainty of the problem (base_rate * (1 - base_rate)) |

### Regime Classification

Each probability bucket is classified:

| Regime | Condition |
|--------|-----------|
| `well_calibrated` | `|predicted - observed| / predicted <= tolerance` |
| `overconfident` | `predicted > observed` beyond tolerance |
| `underconfident` | `predicted < observed` beyond tolerance |

### CLI

```bash
sibyl calibrate --domain crypto --bins 10 --output calibration_report.json
```

## LogQueryEngine

DuckDB-based querying of JSONL trade logs. Uses `read_json_auto()` with predicate pushdown for efficient filtering. No ETL needed -- reads JSONL directly.

### API

```python
engine = LogQueryEngine(log_dir="logs/trading")
df = engine.signals(last_n=20)                    # Recent signals
df = engine.fills(contract_id="KXBTC-*")          # Fills for contract
df = engine.trace("abc123def456")                  # Full trace by ID
df = engine.query("SELECT * FROM logs WHERE ...")  # Raw SQL
```

### CLI

```bash
sibyl logs signals --last 20
sibyl logs fills --contract "KXBTC*"
sibyl logs trace abc123def456
sibyl logs query "SELECT event, count(*) FROM logs GROUP BY event"
```

## SHAP Drift Monitor

Tracks SHAP value distributions over time and detects when a feature's contribution to predictions has shifted. Unlike raw feature monitoring (PCA/AE), SHAP drift detects changes in how the MODEL USES features.

### Method

Per-feature KS test comparing reference SHAP distribution (from training) against current SHAP values:

```python
monitor = SHAPMonitor.from_model(model, X_reference, feature_names)
result = monitor.check_drift(current_shap, alpha=0.01)
# result.drifted_features, result.n_drifted, result.has_drift
```

### Persistence

```python
monitor.save_reference("models/crypto_v6/shap_reference.npz")
monitor = SHAPMonitor.load_reference("models/crypto_v6/shap_reference.npz")
```

Uses XGBoost native `pred_contribs` API when available (fast, no shap version issues), falls back to `shap.TreeExplainer`.

## Paper Monitor Engine

Autonomous paper trading monitor that runs on a 30-minute timer cycle: **collect** trade metrics via DuckDB → **evaluate** against thresholds → **execute** parameter adjustments.

### Cycle

```
  collect()                    evaluate()                execute()
  ─────────                    ──────────                ─────────
  DuckDB JSONL query     →    Check win rate,     →    Adjust min_edge,
  (signals, fills,             edge, drawdown,          kelly_cap via
   settlements)                consecutive losses       ConfigAdjuster
```

### Thresholds

| Check | Threshold | Action |
|-------|-----------|--------|
| Low win rate | < 40% (50+ trades) | Raise min_edge by 1¢ |
| Negative edge | mean edge < 0 | Raise min_edge by 2¢ |
| Excessive drawdown | > 8% of bankroll | Lower kelly_cap by 0.02 |
| Consecutive losses | > 5 | Lower kelly_cap by 0.01 |

### CLI

```bash
sibyl monitor check --config configs/paper_crypto.toml           # Run one cycle
sibyl monitor check --dry-run --config configs/paper_crypto.toml # Preview only
sibyl monitor status --config configs/paper_crypto.toml          # Show current overrides
sibyl monitor reset --config configs/paper_crypto.toml           # Reset to defaults
sibyl monitor history --config configs/paper_crypto.toml         # Show adjustment log
```

## Config Adjuster

JSON sidecar (`config_overrides.json`) for autonomous parameter tuning with bounded ranges:

| Parameter | Floor | Ceiling | Default |
|-----------|-------|---------|---------|
| `min_edge` | 3¢ | 15¢ | 8¢ |
| `kelly_cap` | 0.02 | 0.25 | 0.15 |

Each adjustment is logged with timestamp, direction, old/new value, and reason. The `reset()` method restores defaults.

## Performance Report

Reads PnL checkpoint (JSON) and trade logs (JSONL) to produce session summaries:

```python
cp = load_checkpoint("data/paper_state.json")
events = load_trade_log("logs/trades.jsonl")
summary = summarize(cp, events)
```

Output includes: equity, return %, win rate, number of trades, per-contract breakdown.

### CLI

```bash
sibyl report --checkpoint data/paper_state.json
```

## Component Table

| File | Purpose |
|------|---------|
| `pnl_tracker.py` | `PnLTracker`: FIFO P&L, cash tracking, checkpoint save/load, equity history (Sharpe/Sortino/Calmar dashboard) |
| `trade_logger.py` | `TradeLogger`: JSONL structured logging, rotation, trace ID, health monitoring |
| `alert_manager.py` | `AlertManager`: webhook dispatch with per-title cooldown and retry |
| `calibration_audit.py` | `CalibrationAuditor`: Brier decomposition, regime classification, ECE, `sibyl calibrate` CLI |
| `calibration_tracker.py` | `CalibrationTracker`: historical calibration data collection (feeds auditor) |
| `log_query.py` | `LogQueryEngine`: DuckDB JSONL querying, `sibyl logs` CLI |
| `shap_monitor.py` | `SHAPMonitor`: per-feature KS test on SHAP distributions, save/load .npz |
| `report.py` | `load_checkpoint()`, `load_trade_log()`, `summarize()`: session performance report |
| `performance_dashboard.py` | Rich console dashboard for live monitoring |
| `paper_monitor.py` | `PaperMonitorEngine`: autonomous collect→evaluate→execute cycle over JSONL trade logs |
| `config_adjuster.py` | `ConfigAdjuster`: JSON sidecar for bounded parameter tuning (min_edge, kelly_cap) |
| `psi_monitor.py` | `FeaturePSIMonitor`: per-feature Population Stability Index drift, percentile binning, informational |
| `adverse_selection.py` | `AdverseSelectionAnalyzer`: post-fill mid-price movement analysis, DuckDB-backed |
| `alpha_decay.py` | `AlphaDecayAnalyzer`: signal edge half-life tracking + exponential fit (linearized OLS), DuckDB-backed |
| `cusum_detector.py` | `CUSUMDetector`: Page's two-sided CUSUM with Welford online mean for structural break detection |
| `implementation_shortfall.py` | `ImplementationShortfallTracker`: Perold/Bacidore execution cost decomposition (delay + impact), benchmark matching, JSON persistence |
| `data_quality.py` | `DataQualityMonitor`: parquet staleness/completeness/anomaly/NaN checks, config validation |
| `pnl_attribution.py` | `PnLAttributor`: strategy-level P&L decomposition (gross_edge/timing/execution/net_edge) |
| `transaction_cost.py` | `TransactionCostAnalyzer`: 3-way Perold/Bacidore slippage (spread+timing+impact BPS) |
| `flash_crash.py` | `FlashCrashDetector`: composite CUSUM+VPIN+spread 3-signal detector, OK/WARNING/CRITICAL levels, KillSwitch trigger |
| `signal_correlation.py` | `SignalCorrelationMonitor`: rolling Pearson/rank correlation between predictions and outcomes, AlertManager degradation alerting |
| `execution_quality_trigger.py` | `ExecutionQualityTrigger`: rolling edge capture ratio (sum(captured)/sum(predicted)), retrain signal when ratio < threshold |
| `twitter_kol_monitor.py` | `TwitterKOLMonitor`: TwStalker scrape → JaccardDedup → keyword/LLM sentiment → regime shift detection → IPC signals (6 features: consensus_sentiment/confidence, bullish_ratio, regime_shift, shift_direction_enc, n_kols) |
| `decision_support.py` | `HaltContext` dataclass + `list_active_halts(*, paper_states=None)`: dual-source halt enumeration from `data/kill_switches/*.halted` files (preferred — carry reason) + `paper_*_state.json kill_switch.triggered` (fallback — synthesizes `auto_halt`). Reason→layer classification + `_RECOVERY_HINTS` action checklists. Pure functions, no I/O coupling. Powers `/api/portal/halts/active` + Live page Active-halts widget. |
| `cache_helpers.py` | `SingleFlightTTL` (#1294): TTL cache + single-flight request-coalescing for READ-ONLY dashboard composites — a hit returns the memoised payload; concurrent misses share ONE `loader()` run instead of dogpiling the 5-conn PG pool. Fixed the `/api/portal/live` 7s TTFB (12 sub-reads run sequentially, uncached, per load + 30s poll). Cancellation-safe, None-cacheable, errors-never-cached; opt-in per GET handler, constant key safe only for single-role-floor + param-free + role-invariant payloads. Wraps `_LIVE_COMPOSITE` (5s, + `Semaphore(4)` sub-read parallelism) + `_MEASUREMENT_HEALTH_CACHE` (30s) + `_CRYPTO_FLYWHEEL_CACHE` (300s, #1303 — also runs `compute_flywheel_status` OFF the loop via `asyncio.to_thread` since the scorer is ~30s of blocking CPU that was freezing the whole pulse page) in `portal_routes.py`. |
| `alpha_funnel.py` | `AlphaFunnel` / `FunnelReport` / `FunnelStage`: candidate-to-production pipeline rollup (scout_findings → hypothesis_tickets → tournament_runs → auto_promotions → auto_deprecations) with stage-to-stage drop-off ratios. D6 adds a per-domain breakdown (`{stage: {domain: count}}`) for queue/lessons-backed stages, bucketing untagged items under "". Companion to `stagnation_scorecard.py`. |
| `risk_lens_panel.py` | `RiskLensPanelReader` / `RiskLensPayload`: surfaces three previously-invisible risk substrates for the dashboard — D4 Greeks-decomposed P&L attribution (theta/delta-gamma/vega via OCaml IPC), B2 drift de-lever armed-status per production model (`psi_reference.npz` presence + envelope), and Student-t-vs-Gaussian copula tail stress (worst-case + 5% CVaR, TTL-cached). Each section soft-fails independently. Powers `/api/portal/risk-lens`. |
| `feature_starvation.py` | `classify_prediction` / `FeatureStarvationCounter` / `StarvationVerdict` (#1061): observe-only tripwire for the starved 0.5/conf-0 stub by output shape (`|prob−0.5|<0.02 ∧ conf≤0`), NaN-aware critical-group naming, rate-limited dedup WARNING. Wired reads-never-mutates at the directional/hybrid score chokepoint, fail-soft, NOT on the risk path. Powers `/api/portal/feature-starvation`. |
| `scoreboard.py` | `ScoreboardSubscriber` / `compute_scoreboard` / `compute_scalar_bracket_scoreboard` + `ScoreboardConfig`/`ScoreboardResult`/`CohortMetrics`/`ScalarBracketResult` (ADR-021 Phase-1, #1115/#1118/#1122): the first per-`(model, version)` longitudinal quality series. Settlement-bus subscriber reads `alpha_event_ledger` rows, computes SEPARATE signal (Brier/log-loss/ECE/rank-IC/hit, NFL) vs executed (realized gross/net) cohorts + crypto event-level RPS, with bootstrap CIs; persists to `model_performance_series` (PG SoT) + mirrors the headline to `data/<domain>/rolling_ic.jsonl` (the `/api/portal/rolling-ic` reader). Fail-soft off the settle path. |
| `scoreboard_metrics.py` | RPS/calibration primitives for the scoreboard: `ranked_probability_score` (ordered-partition RPS, lower=better), `top1_hit` (vs `1/M` floor), `bootstrap_mean_ci` (resamples over EVENTS), plus `log_loss`/`rank_ic`/`bootstrap_brier_ci`/`bootstrap_rank_ic_ci`/`reliability_diagram_data`. |
| `scoreboard_pairs.py` | `PairedComparison` / `paired_comparison()` (ADR-021 Phase-2; crypto #1178): the reader `live_confirmation` uses. Pairs challenger vs incumbent on IDENTICAL units — equities: `model_performance_series` rows matched on `(window_anchor, horizon_bucket, window_days)` with `universe_hash` equality enforced; crypto: per settled `contract_id` over `validator_outcomes.jsonl`, per-contract Brier. Sign-normalized delta (positive = challenger better) + bootstrap CI over matched units. Binary sports/weather deferred. |
| `measurement_health.py` | `measurement_health` / `evaluate_series_invariants` + `MeasurementHealthReport`/`SeriesHealth`/`InvariantCheck`/`UnscoredDomain`/`DomainCoverage` (ADR-021 #7 observe-only, #1134/#1138/#1151): DB-derived invariants over `model_performance_series` + `alpha_event_ledger` counters. The keystone `stale_open` invariant (`WHERE settled_at IS NULL`, per-domain `STALE_OPEN_THRESHOLD_HOURS`, FAIL when open-past-expiry rows exceed `STALE_OPEN_FAIL_COUNT=10` AND `STALE_OPEN_FAIL_FRACTION=0.05`) makes the SIGNAL-vs-EXECUTED settlement gap loudly observable; `DomainCoverage` adds the recorded→settled→scored funnel. Pure core is DB-free/unit-testable; fail-soft, off the settle path. Powers `/api/portal/measurement-health`. |
| `incident_digest.py` | `DigestSnapshot` / `load_snapshot` / `build_digest` (P1c.1): daily 9am-ET Slack rollup (open-by-severity, top-N by occurrence, 24h opened/escalated counts, expiring mutes). Exists because `incident_ingress.py`'s recurrence branch is now transition-gated (migration 058's `pending_escalation` marker) — a recurrence projects to Slack/GitHub ONLY on a severity escalation, a plain recurrence just bumps `occurrence_count` silently — so this digest is the compensating once-a-day surface that keeps a chronic low-severity incident visible between its opening ping and its eventual resolution. Pure read-only PG snapshot (single transaction, always rolled back) + pure builder; driven by `scripts/incident_digest.py` + `sibyl-incident-digest.timer` (`deploy/systemd-user/`, `Persistent=true`). |
