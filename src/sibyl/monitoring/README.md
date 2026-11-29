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

## Ops dashboard (`ops_dashboard.py`)

`create_app` / `DashboardDataReader` / `SettlementToLiveBridge` + `STALE_GRACE_FACTOR`/`CSP_NONCE`/`_PAPER_STATE_REGISTRY`/`_DATA_SOURCES`: the ops-portal FastAPI app factory (default port 8271) and its file-backed reader. File-FIRST by design — JSON/JSONL checkpoints, trade logs, IPC files, research categories, no build toolchain and no npm — with a handful of genuinely PG-backed reads (`read_festina` over `festina_runs` + its `override_rate_30d` query, `read_model_registry` when `SIBYL_REGISTRY_BACKEND=pg`, `/api/db-health`) that all degrade fail-soft to a `message` or the JSON file, so a PG outage never takes the panel surface down. `DashboardDataReader._cached_read` is mtime+TTL (`cache_ttl_s=2.0`) and returns a **deepcopy**: downstream callers (`read_paper_states`, `_inject_state_extras`, and the module-level `_read_trading_with_status`) write back into the returned dict, so without the copy an injected `model_status` field leaks into the next request inside the TTL window. The books come from `books.py` (B1): `read_paper_states` iterates `enumerate_books()` and never globs a filename, so a sidecar (`*.signal_registry.json`, `*_settled_contracts.json`, a backup, an equities residual stub) is never a book and a running book is never missing; `_PAPER_STATE_REGISTRY` (filename → `(domain, label)`) is now a derived view of that table, and `_KNOWN_DOMAINS` is a pinned literal of the model-registry domains (the autopilot endpoint's set), no longer derived from the book files. Freshness: `_DATA_SOURCES` declares `(display_name, rel_path, stale_threshold_s, responsible_unit)` per file (the unit name so a red row leads straight to `journalctl -u <unit>`); `_freshness_state` classifies `fresh`/`warn`/`stale`/`writer-empty` — stale is `age_s > threshold_s * STALE_GRACE_FACTOR` (**1.5×**, so a daily source that ran on cadence isn't red at the next midnight UTC) and is tested first, warn is 75% of threshold, and `writer-empty` fires only inside the stale boundary and only when BOTH `.last_check` sidecar counters (`tickers_with_signals`, `global_records_seen`) are explicitly 0 (absent → fall through, so older sidecars can't false-positive); the fifth operator-facing state, `missing`, is emitted by `read_data_freshness` itself for an absent file. That reader takes `max(canary mtime, .last_check mtime)`, and for the per-ticker `AAPL.parquet` canaries also the newest sibling `*.parquet` — the panel answers "did the ingest run at all", not "is AAPL specifically fresh". **Two independent auth layers, both fail-closed, production must opt out of NEITHER**: `_BearerAuthMiddleware` (`SIBYL_DASHBOARD_TOKEN`, whitespace-stripped at config load, `hmac.compare_digest`; 503 on every non-exempt path when neither the token nor `SIBYL_DASHBOARD_AUTH=off` is set) and the route-level `require_role` from `auth.py` (X-API-Key / `?api_key=`, disabled by `SIBYL_AUTH_DISABLED=1`); `_AUTH_EXEMPT_PATHS`/`_AUTH_EXEMPT_PREFIXES` carve out `/health`, `/metrics`, `/api/status`, the shell (`/`, `/index.html`), `/static/`, `/grafana/`, `/ws/` and `/health/*`. Also `_SecurityHeadersMiddleware` (per-process `CSP_NONCE` in `script-src` so `'unsafe-inline'` could be dropped while portal.js's fragment script-recreate flow still runs; content-fingerprinted immutable `/static/` caching vs `no-cache, must-revalidate` on `/` and `/pages/`; `_SWR_API_PATHS` stale-while-revalidate as an exact-path ALLOWLIST — `/api/portal/portfolio/nav`, `/api/portal/measurement-health`, `/api/trades` — that deliberately excludes the live composite, halts, risk and gate endpoints so safety state is never stale) and `_CsrfMiddleware` double-submit (`sibyl-csrf` cookie vs `X-CSRF-Token`, token minted per `create_app`, i.e. per process). The lifespan owns the cross-process plumbing: ChatActionsListener + DispatchTasksListener (PG LISTEN fan-out), a `PgEventBus` carrying `AnomalyToTicketSubscriber` **and** `SettlementToLiveBridge` (the adapter that actually makes the documented settlement → `/ws/live` pipeline exist), `_run_opportunities_refresh_loop` (Sports snapshot cache, was warmed once at boot and then aged forever) and `_run_topbar_push_loop` (~7s timer, `asyncio.to_thread` so the blocking NAV query doesn't stall `/ws/live`, publishes only when the snapshot CHANGES so idle tabs generate zero WS traffic) — every one best-effort, never blocking startup, each cancelled and awaited after the `yield`. **Relation to `portal_routes.py`**: this module is the app + middleware + legacy `/api/*` half (including the dead `/api/architect/*` routes); it mounts `/static`, serves the shell at `/` (auth-exempt — Cloudflare Access gates at the edge), then `include_router(build_router(project_root=...))` + `register_ws_routes(app)` from `portal_routes`, where the whole `/api/portal/*` surface and the `/pages/{name}` fragments live, plus a `/grafana` proxy router. `_bg_app_factory` is the `uvicorn --factory` entrypoint (avoids calling `create_app()` at import time, which breaks test collection).

### Gotchas

Middleware registration order is load-bearing and is the REVERSE of request order: Starlette applies `add_middleware()` in reverse, so GZip is registered LAST precisely to be outermost and wrap everything else on the response path, and the inbound chain is GZip → Csrf → SecurityHeaders → HandlerErrorCount → BearerAuth → handler. `HandlerErrorCountMiddleware` therefore wraps the route handlers so uncaught exceptions reach the per-section counter; the swallowed-exception half is instrumented inside `portal_routes._safe_error()`. Both AUTH layers are fail-closed and independent — tests set `SIBYL_DASHBOARD_AUTH=off` + `SIBYL_AUTH_DISABLED=1`; production must set neither, and an unset `SIBYL_DASHBOARD_TOKEN` makes the dashboard 503 rather than serve the trading/allocation/festina API world-readable. CSRF is NOT independent of that: `_CsrfMiddleware` skips its check entirely when `SIBYL_DASHBOARD_AUTH=off`, so the dev opt-out drops CSRF enforcement too. `read_data_freshness` must keep `entry["stale"]` on the same `threshold_s * STALE_GRACE_FACTOR` boundary as `_freshness_state`, or `stale_count`, the `_severity` sort and the per-cell `state` field disagree. `CSP_NONCE` is per-PROCESS, not per-response, on purpose: page-fragment scripts are re-created into the already-loaded shell document, and a nonce is only honoured when it matches the host document's — per-response nonces would race the shell. Adding a paper book is one row in `books.BOOKS` (its unit, config and state file, measured), and never a second filename list elsewhere: every dashboard reader, `/metrics` and `llm_tools` take the set from `enumerate_books()`. A new portal route belongs in `portal_routes.py` and must be registered in `docs/api/portal_openapi.yaml` or the OpenAPI-drift gate goes red. Cross-process: the dashboard imports `sibyl` once at startup — a bare `git pull` leaves it on stale code, restart `sibyl-dashboard`.

## Portal routes (`portal_routes.py`)

`build_router(project_root=…)` / `register_ws_routes(app)` / `LiveEventBus` / `PAGES` — the portal's entire HTTP surface (9,386 lines, 90 route decorators hung off ONE `build_router` closure), deliberately import-light: every FastAPI/Starlette symbol is imported *inside* `build_router` (and `register_ws_routes`) so importing the module never forces the optional `dashboard` extra. Four route families: server-rendered page fragments `GET /pages/{name}` off the `PAGES` registry (ETag = per-process `CSP_NONCE` + fragment mtime, so repeat navigations 304); the bulk — read-only `/api/portal/*` readers at an `ANALYST` role floor (portfolio NAV, positions ledger, paper_trading, risk series/gates/lens, measurement-health, rolling-ic, alpha-funnel, dx-live, festina/*, chatops/*, dispatch, cicd/prs, units/failed…); 11 `require_role(Role.ADMIN)` mutators (halt-strategy, clear-killswitch, approve-rec, promote, deprecate, PR merge, CI rerun-failed, workspace PUT/DELETE, chatops resolve, scraper run) hardened with `_STRATEGY_NAME_RE` (`^[A-Za-z0-9_.-]{1,64}$` — the un-validated strategy field was a stored-XSS chain), `_HALT_COOLDOWN_SEC=30` per `(strategy, action)` and `_SCRAPER_COOLDOWN_SEC=300` per source; and the **boot composites** that fold a page's cold boot XHRs into one response — `/api/portal/live` (13 sections), `/api/portal/tomorrow` (7), `/api/portal/chatops/overview` (7) and `/api/portal/festina` (2: `details` + `shadow_pnl`, worklist deliberately excluded because it does broker I/O the page never asks for). Each section keeps its own `try/except` → `{error: …}` so the route never 500s and the client falls back to the individual `loadXxx()` loaders per-section. Not every non-ADMIN route is a reader: four POSTs sit at the ANALYST floor (`/api/llm/ask`, `/api/portal/latency-stats`, `/api/portal/devices`, `/api/portal/opportunities/refresh`) and `/health/freshness` is deliberately ungated for external watchers. `_build_live_payload` runs the Live page's 13 sub-reads concurrently under `asyncio.Semaphore(4)` (≤ the 5-connection PG pool, one left free) via `asyncio.to_thread`, memoised by `_LIVE_COMPOSITE` (`cache_helpers.SingleFlightTTL`, 5s) — `generated_at` is stamped INSIDE the loader because the cached payload is shared and must stay immutable, and every loader re-resolves its target per call (per-call imports, bare-name lambdas) so monkeypatched producers still take effect. Two further `SingleFlightTTL`s guard *standalone* endpoints, not the composite: `_MEASUREMENT_HEALTH_CACHE` (30s, `/api/portal/measurement-health`, which deliberately never memoises a degraded report) and `_CRYPTO_FLYWHEEL_CACHE` (300s, `/api/portal/crypto-flywheel`). The `_read_*` family (`_read_portfolio_nav`, `_read_risk_gates`, `_read_recommendations`, `_read_promotion_candidates`/`_gates`, `_read_training_status`, `_read_dx_live`, `_collect_active_halts`, `_read_cicd_payload`, `_read_prs_payload`, `_read_festina_details`) is the enabling refactor: bodies hoisted to module level so the standalone route AND the composite call the SAME helper (the route becomes a one-line caller) and the reader is unit-testable without FastAPI; `_safe_error` never returns a traceback — logs it with full `exc_info` at WARNING and returns `internal error (id=<8 hex>)` while bumping the per-section counter from `monitoring/handler_error_counter.py`, so a caught-and-converted-to-200-empty panel still surfaces on `/api/portal/handler-errors`. `register_ws_routes` attaches `/ws/live` to the **app, not the router** (a router-level WebSocket alongside body-bearing HTTP routes trips a FastAPI param-inference quirk) and hand-checks auth because HTTP middleware does not run on WS upgrades — when `auth_enabled()`, `X-API-Key` header then `sibyl-api-key` cookie (the `?api_key=` query fallback was removed: it leaked into tunnel logs), close 4401 *before* `accept()`; then an Origin allowlist → 4403 (applied regardless of `auth_enabled()`), a 10s per-`send_json` timeout, `LiveEventBus.QUEUE_MAX = 64` per subscriber with drop-on-full for slow consumers, and `?since=<id>` reconnect replay of `sibyl_events` bounded by `_WS_BACKFILL_LIMIT = 200`. **HARD RULE: a new portal route MUST be declared in `docs/api/portal_openapi.yaml`** — `scripts/check_portal_api_drift.py --from-import sibyl.monitoring.ops_dashboard --strict-added` runs in both `just pre-push` and CI (`.github/workflows/test.yml`), so an in-app-but-undeclared endpoint (ADDED) is a red gate; likewise a new page needs a `PAGES` entry *and* a matching `data-page` nav link plus fragment file (`check_portal_pages_drift.py`, `check_panes_against_routes.py`). Six further routes live on the same router via `portal_routes_memory.register_memory_routes` (the sub-router extraction pattern for shrinking this closure), and `/api/portal/incidents/open` via `portal_routes_incidents.register_incident_routes`.

### Gotchas

(1) A new portal route MUST be added to `docs/api/portal_openapi.yaml` — `check_portal_api_drift.py … --strict-added` fails on any endpoint present in the app but absent from the declared spec (a spec-present/app-absent REMOVED endpoint fails unconditionally), in `just pre-push` AND CI; a new page additionally needs a `PAGES` entry + `data-page` nav link in `static/portal/index.html` + the fragment file, or `check_portal_pages_drift.py`/`check_panes_against_routes.py` go red. (2) The `SingleFlightTTL`-cached payload is SHARED — never mutate it after `get_or_load` returns; per-request fields (e.g. `generated_at`) must be computed inside the loader. (3) `Semaphore(4)` on the live fan-out is sized against the 5-connection PG pool (one left free) — raising it can starve the pool. Note only `/api/portal/live` fans out concurrently; `tomorrow`/`festina`/`chatops/overview` assemble their sections sequentially. (4) All FastAPI/Starlette imports must stay inside `build_router`/`register_ws_routes`; a module-level import would make `sibyl.monitoring.portal_routes` require the optional `dashboard` extra. (5) `/ws/live` must be registered on the app, not the `APIRouter`, and must keep hand-rolled auth — HTTP middleware never runs on a WebSocket upgrade, so moving/removing that check silently opens the kill-switch/fill/operator-action stream (and remember the key check is inside the `auth_enabled()` branch; the Origin allowlist is the only unconditional gate). (6) Never return a raw exception from a handler — go through `_safe_error(exc, path=…)` so the traceback stays server-side and the handler-error counter is bumped. (7) Composite sub-loaders must re-resolve their targets per call (per-call import or bare-name lambda), otherwise tests that monkeypatch a producer silently exercise the old one.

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
| `cache_helpers.py` | `SingleFlightTTL` (#1294): TTL cache + single-flight request-coalescing for READ-ONLY dashboard composites — a hit returns the memoised payload; concurrent misses share ONE `loader()` run instead of dogpiling the 5-conn PG pool. Fixed the `/api/portal/live` 7s TTFB (12 sub-reads run sequentially, uncached, per load + 30s poll). Cancellation-safe, None-cacheable, errors-never-cached; opt-in per GET handler, constant key safe only for single-role-floor + param-free + role-invariant payloads. Wraps `_LIVE_COMPOSITE` (5s, + `Semaphore(4)` sub-read parallelism) + `_MEASUREMENT_HEALTH_CACHE` (30s) + `_CRYPTO_FLYWHEEL_CACHE` (300s, #1303 — also runs `compute_flywheel_status` OFF the loop via `asyncio.to_thread` since the scorer is ~30s of blocking CPU that was freezing the whole pulse page) in `portal_routes.py` (that file's own row plus the "Portal routes" section above cover its full route surface — this row is only about the cache primitive). |
| `alpha_funnel.py` | `AlphaFunnel` / `FunnelReport` / `FunnelStage`: candidate-to-production pipeline rollup (scout_findings → hypothesis_tickets → tournament_runs → auto_promotions → auto_deprecations) with stage-to-stage drop-off ratios. D6 adds a per-domain breakdown (`{stage: {domain: count}}`) for queue/lessons-backed stages, bucketing untagged items under "". Companion to `stagnation_scorecard.py`. |
| `risk_lens_panel.py` | `RiskLensPanelReader` / `RiskLensPayload`: surfaces three previously-invisible risk substrates for the dashboard — D4 Greeks-decomposed P&L attribution (theta/delta-gamma/vega via OCaml IPC), B2 drift de-lever armed-status per production model (`psi_reference.npz` presence + envelope), and Student-t-vs-Gaussian copula tail stress (worst-case + 5% CVaR, TTL-cached). Each section soft-fails independently. Powers `/api/portal/risk-lens`. |
| `feature_starvation.py` | `classify_prediction` / `FeatureStarvationCounter` / `StarvationVerdict` (#1061): observe-only tripwire for the starved 0.5/conf-0 stub by output shape (`|prob−0.5|<0.02 ∧ conf≤0`), NaN-aware critical-group naming, rate-limited dedup WARNING. Wired reads-never-mutates at the directional/hybrid score chokepoint, fail-soft, NOT on the risk path. Powers `/api/portal/feature-starvation`. |
| `scoreboard.py` | `ScoreboardSubscriber` / `compute_scoreboard` / `compute_scalar_bracket_scoreboard` + `ScoreboardConfig`/`ScoreboardResult`/`CohortMetrics`/`ScalarBracketResult` (ADR-021 Phase-1, #1115/#1118/#1122): the first per-`(model, version)` longitudinal quality series. Settlement-bus subscriber reads `alpha_event_ledger` rows, computes SEPARATE signal (Brier/log-loss/ECE/rank-IC/hit, NFL) vs executed (realized gross/net) cohorts + crypto event-level RPS, with bootstrap CIs; persists to `model_performance_series` (PG SoT) + mirrors the headline to `data/<domain>/rolling_ic.jsonl` (the `/api/portal/rolling-ic` reader). Fail-soft off the settle path. |
| `scoreboard_metrics.py` | RPS/calibration primitives for the scoreboard: `ranked_probability_score` (ordered-partition RPS, lower=better), `top1_hit` (vs `1/M` floor), `bootstrap_mean_ci` (resamples over EVENTS), plus `log_loss`/`rank_ic`/`bootstrap_brier_ci`/`bootstrap_rank_ic_ci`/`reliability_diagram_data`. |
| `scoreboard_pairs.py` | `PairedComparison` / `paired_comparison()` (ADR-021 Phase-2; crypto #1178): the reader `live_confirmation` uses. Pairs challenger vs incumbent on IDENTICAL units — equities: `model_performance_series` rows matched on `(window_anchor, horizon_bucket, window_days)` with `universe_hash` equality enforced; crypto: per settled `contract_id` over `validator_outcomes.jsonl`, per-contract Brier. Sign-normalized delta (positive = challenger better) + bootstrap CI over matched units. Binary sports/weather deferred. |
| `scoreboard_market.py` | #26 model-vs-MARKET comparator (ADR-027 lane): `edge_vs_market` decomposed into coverage + shape deltas, raw-cumulative RPS computed on the QUOTED bracket grid only (never renormalized — the ladder is a partial subset, #55); pre-registered first read 2026-08-19 via `scripts/report_market_edge.py`. |
| `window_pairs.py` | Wave-3b window-paired verdict path (#1896): `pair_windows` builds expiry-to-expiry windows from the benchmark's realization edges (orphan dates excluded, prehistory rule, fail-closed parsing — NaN/≤-1/duplicate dates refuse), `signflip_pvalue` = exact one-sided sign-flip randomization over member-minus-benchmark compounded window returns (fsum, identity permutation included so p is never 0, K≤20 exact enumeration), `evaluate_window_gate` enforces the pre-registered K floor (`k_floor>=1` required; below floor = NON-BINDING). Daily pairs are demoted to descriptive; the amendment-#2 gate reads ONLY this path via `scripts/wave3b_window_look.py` (<2 edges = REFUSAL, exit 2). |
| `jsonl_rotation.py` | `RotationPolicy`/`POLICIES` + `rotate_file`/`rotate_all` + `iter_history_lines`/`iter_archive_lines`: size/age rotation for the append-only JSONL ledgers (`validator_decisions.jsonl` 14d/96MiB tail, `validator_outcomes.jsonl` 45d/160MiB, `crypto_rv_soak_events.jsonl` traded-rows-pinned + skip rows archived) — the fix for the 2.34 GB decisions file behind the 2026-07-31 13 GB incident. Fail-closed ordering (gzip segment fsynced + line-count-verified BEFORE the live file is replaced), drain loop for concurrent appends (residual race: at most the rows appended between the final read and `os.replace`, documented + pinned by test), archives under `<live_dir>/archive/<stem>/<stem>.<ts>.jsonl.gz`. Archive-aware consumers: `load_outcomes` (trading/validator_outcome_ledger) and the `ValidatorOutcomeRecorder` join fallback span segments + tail, so no gate/window shrank. Driven by `scripts/rotate_jsonl.py` + `sibyl-jsonl-rotate.{service,timer}` (04:20 UTC daily); doctor's `capacity` probe budgets now encode "over budget = rotation is dead". |
| `measurement_health.py` | `measurement_health` / `evaluate_series_invariants` + `MeasurementHealthReport`/`SeriesHealth`/`InvariantCheck`/`UnscoredDomain`/`DomainCoverage` (ADR-021 #7 observe-only, #1134/#1138/#1151): DB-derived invariants over `model_performance_series` + `alpha_event_ledger` counters. The keystone `stale_open` invariant (`WHERE settled_at IS NULL`, per-domain `STALE_OPEN_THRESHOLD_HOURS`, FAIL when open-past-expiry rows exceed `STALE_OPEN_FAIL_COUNT=10` AND `STALE_OPEN_FAIL_FRACTION=0.05`) makes the SIGNAL-vs-EXECUTED settlement gap loudly observable; `DomainCoverage` adds the recorded→settled→scored funnel. Pure core is DB-free/unit-testable; fail-soft, off the settle path. Powers `/api/portal/measurement-health`. Since #1858/#1861/#1865 it also carries **producer liveness** — `ProducerLiveness`/`evaluate_producer_liveness`/`collect_producer_liveness`, the answer to "is the thing that WRITES this series still alive?". Every other invariant here reads rows that arrived, but a frozen NAV still yields a `0.0` return every business day, so `n` climbs and `computed_at` stays current while the producer is dead. Condemnation needs BOTH signals measured and both zero (flat mark AND zero orders); a mark that moved is proof of life on its own; an unreadable trade log, an unparseable history, or a NAV point dated in the future is `info` (unmeasurable), never a verdict. Status is **never `fail`** — a reboot mimics producer death, so a `warn` is a flag a human reads, never a verdict that acts (the module's docstrings additionally cite "§8 termination", which the 2026-08-17 retraction established does not exist; the reboot-ambiguity argument is the load-bearing one). Filesystem-derived, so it runs BEFORE the DB gate and a Postgres outage cannot blind it; it ALWAYS emits at least one row, because "no producers found" is an un-run check rather than a pass. Order counts are per-STRATEGY (a fleet-wide signal would let one still-trading arm make every other arm unflaggable) and window-bounded at both ends. `DEAD_PRODUCER_WINDOW_BDAYS = 5` must equal `incident_digest._DEAD_PRODUCER_BDAYS` — same producers, same signal — pinned by test rather than by import (that module pulls `sibyl.db` at module scope). |
| `dx_paper_health.py` | `DxPaperSnapshot`/`DxPaperHealth`/`snapshot_from_checkpoint`/`assess_dx_paper` (#1016, CLI `sibyl monitor dx-paper-health`, hourly): the degenerate-output detector for the OCaml dx-paper CSP wheel. dx-paper writes a fresh heartbeat every cycle, so the 60s heartbeat check reads healthy while the engine runs cycle after cycle placing ZERO orders; the checkpoint's `cycle_count`/`total_orders` are the pair that tells them apart, and `degenerate` needs `window` consecutive idle checks (one quiet interval is legitimate for a CSP seller). Three states, not two: `killed`/`kill_reason` (#1802) mark the administrative kill-latch, under which cycles-without-orders is the operator's chosen posture rather than a fault; `restarted` (#1864) marks **UNMEASURABLE** — both counters are monotone within one engine lifetime, so a backwards step proves a restart and the deltas span two lifetimes (gmk 2026-08-16 rendered "ok: +-213 cycles, +0 orders" on cycles 242→29). Across a restart the idle streak is HELD — zeroing it let every deploy erase progress toward the alarm, incrementing it would manufacture a fault from an interval just declared unmeasurable — and the CLI refuses to read a restart as a recovery. `latched` (#1848) is the fourth state, and unlike the rest it is read as a STATE off the checkpoint rather than inferred from a delta, so it stays knowable on a bootstrap check and across a restart: a latched book cannot place an order at all, so `reason` LEADS with `LATCHED (<cause>)` and the CLI's `unhealthy` takes it as a disjunct of its own (without that, naming the latch could only ever make a latched book quieter). Before this, 587 consecutive hourly checks printed "DEGENERATE … dx-paper is selling nothing" about a book latched since 2026-08-01 on an account that had held 0 positions since 2026-08-03 — the correct diagnosis reached the webhook, never the console/journal line. |
| `account_binding.py` | `audit` / `effective_env_file` + `UnitBinding`/`Finding` (#44, the external oracle): verifies which broker account each engine is ACTUALLY authenticated to, by asking the broker rather than reading our own config. Every other check here reads the system's own state, which is why 2026-07-29 went unnoticed — a shutdown flatten placed real sell orders against another strategy's book and nothing objected, because every component agreed with every other and they were wrong together. `effective_env_file` encodes the load-bearing systemd rule: `EnvironmentFile=` directives are applied IN ORDER and a later assignment overwrites, so the account is decided by the LAST file declaring `ALPACA_API_KEY` — exactly why an isolation drop-in works on the live unit and is a silent no-op on a dormant twin (the 2026-07-30 covered-call finding, where config inspection said the drop-in existed and only the broker disagreed). Encoding that rule is also what lets the audit run off `systemctl show` instead of needing root to read `/proc/<pid>/environ`. `UNRESOLVED_ACCOUNT` is a FAILURE, not a pass: a binding the broker was never asked about must never render as verified. Pure logic only — credential values never enter this module; it deals in env-file paths and broker-assigned account ids. Driven by `scripts/audit_account_bindings.py` + `sibyl-account-binding-audit.timer` (08:30 ET, `Persistent=true` — a reboot is precisely what creates a wrong binding, so the catch-up run is the one that matters most). |
| `flywheel_velocity.py` | `compute_flywheel_velocity(db, now)` + `RING_KEYS` (RSI item 2): the meter that measures the research loop ITSELF — six funnel rings read read-only from PG so the loop's bottleneck ring is measurable instead of guessed. `generation` = `research_queue` created/completed by kind (7d+30d) + open-backlog median/oldest age; `evaluation` = `strategy_trials` (the PG tournament heartbeat) accrual + last-trial recency, quarantined rows excluded per `current_n_trials` semantics; `promotion` = `model_registry` prod/shadow rows updated in 30d — an explicit `updated_at` PROXY (no transition log) and an explicit `{"error": ...}` UNKNOWN on the JSON registry backend, never a misleading zero; `measurement` = `model_performance_series` per-domain newest-`computed_at` + 7d point count (the one large table, aggregated in SQL never pulled raw); `meta_loop` = `playbooks` active/deprecated + resolved application succeeded/failed (30d); `dispatch` = `dispatch_tasks` completed/failed/cancelled (7d) + median completion time. Every metric carries its raw numerator+denominator (the `doctor.probe.Finding.measured` rule encoded as data), each ring is independently fail-soft (an unreadable source is an explicit error, never a fabricated zero), and the whole function never raises, never writes, and is NEVER on a trading path. Rendered as the "Flywheel velocity" section of the 9am digest by `incident_digest.py` (`_flywheel_velocity_lines` + fail-soft loader `load_flywheel_velocity`, after the release clocks). |
| `incident_digest.py` | `DigestSnapshot` / `load_snapshot` / `build_digest` (P1c.1): daily 9am-ET Slack rollup (open-by-severity, top-N by occurrence, 24h opened/escalated counts, expiring mutes). Exists because `incident_ingress.py`'s recurrence branch is now transition-gated (migration 058's `pending_escalation` marker) — a recurrence projects to Slack/GitHub ONLY on a severity escalation, a plain recurrence just bumps `occurrence_count` silently — so this digest is the compensating once-a-day surface that keeps a chronic low-severity incident visible between its opening ping and its eventual resolution. Pure read-only PG snapshot (single transaction, always rolled back) + pure builder; driven by `scripts/incident_digest.py` + `sibyl-incident-digest.timer` (`deploy/systemd-user/`, `Persistent=true`). Since #1620 it also carries the **ADR-026 release-clock watchdog** — `load_release_clocks`/`release_clocks` populate six v1.1-exit accrual clocks (Kalshi settle stream FIRST as the real-money leg, M2 `control_1n`, M4 MLB live-secondary, look-defect PRs, dead producers, arms-down) from ROW COUNTS / unit `ActiveState` / file mtimes, never journal text; every loader is fail-soft so an unreadable source renders an explicit `UNKNOWN (why)` — never a silent omission, never a fabricated healthy line. Load-bearing consequence: when `release_clocks` is populated the digest **always posts** (empty-day suppression covers only the incident half) — a stalled clock nobody sees is the exact failure this closes. |
| `incident_ingress.py` | `IncidentIngress` + its two adapters (`webhook_hook`, `alert_hook`) and core `handle`: the SINGLE consumption point for BOTH alert stacks — `webhooks.WebhookNotifier.from_env` takes `webhook_hook`, `cli/factory` takes `alert_hook`, both off the one process-singleton from `incident_hook.get_ingress()`, so a fault reported through either path collapses onto the same incident. `handle`'s step order is load-bearing: fold AlertManager's `error` into `critical` → recovery events schedule a close on their paired fault's active incident (projecting a `schedule_close` action) and return early, ahead of the severity gate → severity gate (`policy.is_actionable`: critical/warning only) → event-type allowlist (`policy.is_incident_event_type`, fail-OPEN; the drop is logged at INFO, and a passing-but-unrecognized type gets a WARNING via `policy.is_known_incident_type` so the gap is triageable) → inhibition (a consequence event with an active inhibitor is recorded NOWHERE, not even as an occurrence bump) → `compute_signature` → `store.record` upsert-or-bump. Projection is transition-gated: a NEW incident always projects `open`; a recurrence projects ONLY when it carries `pending_escalation` AND wins the durable flap-guard slot (`store.claim_projection_slot(res.id, window_seconds)`, the window being the constructor's `rate_limit_seconds`, default 3600.0) — a plain recurrence bumps `occurrence_count` silently (hence `incident_digest.py`). `clear_pending_escalation` is CAS'd on `res.last_escalated_at` and fires only when `_project` reports full success (a projector's `None` maps to True), so a partial fan-out failure leaves the escalation pending for the next recurrence. Both adapters — the entry points production actually uses — swallow every exception: the alert path must never break. |
| `incident_policy.py` | Pure (dependency-free) policy tables + predicates that decide what becomes an incident. `INCIDENT_SEVERITIES = {critical, warning}` — info never opens one (`is_actionable`). Deliberately TWO lists: `INCIDENT_EVENT_TYPES` is the positive *declared* allowlist of 16 genuine fault types (exactly `webhooks.ALL_EVENT_TYPES`'s 22 minus `risk_breach`, the recovery events `paper_daemon_recovered`/`flip_write_recovered`/`single_look_unstuck`, and the two Festina notice types `festina_dormant`/`festina_execution_gap`), but enforcement in `is_incident_event_type` runs off the denylist `NON_INCIDENT_EVENT_TYPES = {risk_breach}` and fails OPEN — an unknown/free-text type (e.g. an AlertManager alert whose event_type defaults to its title) still opens an incident so a genuinely-new source is never silently dropped; `is_known_incident_type` exists purely so the ingress can WARN on that gap. `risk_breach` is excluded because it's a routine risk-manager gate outcome fired on every blocked signal (~1,250 events / 3 days per the source note) — it still reaches its normal alert/webhook channel, just not the incident system-of-record or GitHub projection (the 48-issue tracker flood). `RECOVERY_PAIRS` maps fault→recovery event and holds ONLY pairings whose recovery event is a registered webhook event and means FULL CLEAR in the domain (today `paper_daemon_down` → `paper_daemon_recovered`, `flip_write_failed` → `flip_write_recovered` and `single_look_stuck` → `single_look_unstuck`); `broker_connectivity` and `memory_pressure` have no recovery producer and fall back to TTL/manual close. `INHIBITS` maps a fault to the consequences it suppresses (`kill_switch` → `risk_breach`, `drawdown`), with `_INHIBITED_BY`/`inhibited_by` as the precomputed reverse index (and `_RECOVERY_TO_FAULT` behind `is_recovery_event`/`fault_for_recovery`). `recovery_for` is the forward lookup. |
| `incident_signature.py` | `compute_signature` / `template_reason` / `canonical_scope`: the signature IS the definition of "the same incident" — two alerts collapse iff they share `sha1("{event_type}\|{canonical_scope(domain)}\|{canonical_scope(entity)}\|{template_reason(reason)}")`, returned as `(hash, debug)` so the human-readable pre-image is persisted next to the digest (the store upserts `ON CONFLICT (signature_hash)`). Severity is deliberately NOT part of the signature (it's an escalatable label on the existing incident); `canonical_scope` lowercases/trims so `IBKR` vs `ibkr` can't fork one. `template_reason`'s rule ORDER is load-bearing: (1) `canonical_membership_free` runs first over the `_MEMBERSHIP_FREE_FAMILIES` dispatch table and its result is returned as-is — it must run before the volatile-token rules, which would rewrite digit-bearing member names (`redis-6379.service` → `redis-<n>.service`, `equities_252d` → `equities_<n>d`) and merge genuinely distinct members. Every entry is anchored on a leading prefix because each rewrite discards all non-member text, so firing one on a message merely *mentioning* a member collapsed unrelated faults naming the same one; the table is first-match-wins, so the narrower liveness-WARNING prefix is listed before the liveness-CRITICAL prefix it sits inside, and a handler returning `None` means "prefix matched but this is not actually an alert of this family" and falls through to the generic path. Four families are in it: liveness WARNING → `unit liveness warnings=*`, liveness CRITICAL → `unit liveness failed_units=*`, paper-ledger fold mismatch → `paper-ledger {shadow\|canonical} fold mismatch books=*` (the MODE stays in the key — a canonical mismatch is a books-disagree fault, not the same incident as a shadow one), and paper-book dormancy → `paper books frozen=*`. The key is a FIXED wildcard per family and the member set moves to `detail`, so membership churn cannot fork the signature; (1b) the paper-daemon watchdog keeps its own sorted-unit set key; (2) per-instance identifier collapses run next, while the raw slug is still intact — `_CONTRACT_CLAUSE_RE` rewrites a whole `(contract: …)` clause to `(contract: <contract>)` (any clause contents, no `kx` requirement) and `_KALSHI_TICKER_RE` rewrites an inline ticker to `<contract>`, the latter `kx`-anchored so broker names like `kraken`/`alpaca` are untouched; (3) then UUID → time → generic-hex → number, in that order, ending with whitespace squash + lowercase. `_HEX_RE` requires at least one hex LETTER so pure-digit magnitudes (≥8-digit cents values) fall through to `_NUM_RE` and template identically to shorter ones. The instance collapses exist because per-contract and per-unit identifiers survived the volatile-token rules and minted one incident per instance (the 48-issue flood; the liveness enumeration's changing order/length was the growing-tail variant). |
| `incident_delivery.py` | `deliver` / `Delivery` / `latest_incident` (RSI S3a-2a, carrying #2427's lessons): deliver a paging event to Slack AND the incident system, and read the incident store as the truth. `deliver` sends to Slack through `WebhookNotifier.from_env` with the stack's own incident hook DISABLED, and drives `IncidentIngress.handle` directly, because `notify_sync` returns True WITHOUT calling its hook when no Slack channel applies and swallows the hook's errors; it returns a `Delivery(slack, incident)` (an ingress error is logged and reported as `incident=False`). `latest_incident(fault, domain)` is the domain's latest incident of the fault in any state (`IncidentStore.latest_incidents`: active, closing, `close_reason`, payload), or None; it RAISES `IncidentTruthUnavailable` when incidents are disabled or unreachable, and on a failed read, so an unreadable truth is never "none". First user: `autopilot/single_look_canary.py`'s stuck page. |
| `flip_write_watch.py` | #2427: a repeated INFRASTRUCTURE failure at a flip into shadow must page, not hide as INSUFFICIENT. `flip_streaks(rows)` counts, per domain, the failed flip ROUNDS (`auto_promote` verdicts whose `reason_detail.write_failure.kind` is `registry_write_failed`/`preregistration_failed`, never `reason_code`, which holds the reason's TEXT; grouped by the key's `|run:` marker, so both kinds in one run are one round) since the last successful flip (`outcome='PASS'`), ordered by `(decided_at, verdict_id)`; `TRANSITION_REFUSED` and quiet rounds neither count nor reset. `PAGE_AT = 2`. `read_malformed` counts `auto_promote` rows whose `write_failure` it cannot read (not an object, or no known kind). READ-ONLY on the verdict archive (outside `research/**`, it feeds no gate). The runner `scripts/flip_write_watch.py` (`sibyl-flip-write-watch.timer`, daily 05:00 ET) pages `flip_write_failed` (critical: the Slack pages channel plus an incident) on ENTRY and on each NEW failure only (never re-sent on a quiet day); THE INCIDENT STORE IS THE TRUTH (round 3): each run reads, per domain, the latest `flip_write_failed` incident in any state (`IncidentStore.latest_incidents`), and nothing local is a decision input (the artifact is a write-only cache). It pages when the streak is ≥ 2 and the newest failure's `verdict_id` exceeds the one the latest incident was paged for (`payload.details.failure_verdict_id`), so an operator's close with no new failure is not re-opened; `flip_write_recovered` fires when that incident is ACTIVE, its close not yet scheduled, its watermark readable (else refused, with a WARNING), and a FULL clear holds now (streak 0 and a PASS whose `verdict_id` exceeds the paged failure's), and is retried until the store shows the close scheduled; each ACTIVE incident's paged failure bounds ITS domain's archive scan from below (an unreadable watermark: the domain's whole history), so a window expiry never closes anything and one domain's aged incident never pulls another's aged rows in; a scheduled close proceeds unless a page-worthy streak returns. A run is serialised (`pg_try_advisory_xact_lock`) and two-phase (every domain decided before anything is sent). A store read error (or incidents disabled) sends nothing and exits 1, which `OnFailure=sibyl-alert@%N.service` alerts on. Exit 0/42/1 per `exit_contract`. |
| `incident_store.py` | `IncidentStore` / `IncidentUpsert` (+ the `EventHook` alias and `_ACTIVE_STATES`, a SQL-fragment string `"('open', 'investigating', 'draft_pending_review')"` interpolated into every state predicate): PG source-of-truth CRUD for the `incidents` table (migration 056 creates the table + indexes, 057 adds `last_projected_at`, 058 adds `pending_escalation`/`last_escalated_at`), following the ChatActions idiom — module-level `get_db()`, `%s` params, fail-soft `event_hook` fired only AFTER the SQL transition commits. `record()` is ONE atomic statement: `ON CONFLICT (signature_hash) WHERE state IN <active>` rides migration 056's partial unique index `ux_incidents_open_sig` so a concurrent second fire becomes an occurrence bump instead of a duplicate row (`(xmax = 0) AS inserted` distinguishes them), severity ratchets monotonically upward, `recovery_pending_since` is NULLed (any later fault cancels a scheduled close), and the sticky `pending_escalation` marker + `last_escalated_at` are stamped inline from a rank CASE (info=0/warning=1/critical=2) that MUST stay in sync with `scripts/incident_replay_harness.py::_SEVERITY_RANK`. `claim_projection_slot(incident_id, window_seconds)` is the durable cross-process coalesce — a single `UPDATE … RETURNING` on `last_projected_at` where two concurrent claims can never both win — and `clear_pending_escalation(incident_id, as_of)` CAS-clears the marker on `pending_escalation AND last_escalated_at IS NOT DISTINCT FROM as_of`, so an escalation landing between the projector's success and the clear survives and drains on the next recurrence that also wins the coalesce slot (a crash/Slack outage becomes a DELAY, not a lost escalation). Two close paths: `schedule_close`/`due_closes` = recovery hysteresis via `recovery_pending_since`, while `ttl_due_closes` is the spec §7.6 fallback for one-shot types that never get a recovery event and deliberately EXCLUDES every fault `event_type` that is a KEY of `policy.RECOVERY_PAIRS` (currently `paper_daemon_down` and `flip_write_failed`) — quiet != recovered, so TTL must not mark a still-down daemon "resolved" the moment its alert stops re-firing; `set_muted_until` writes the notification-suppression column, read by `incident_slack.py` (notice suppression) and `incident_digest.py` (muted mark + expiring-mutes list) — PG recording and the GitHub projection are unaffected. |
| `incident_github.py` | `GitHubClient` / `GitHubError` (+ the injectable `GhRunner` runner seam): thin, testable wrapper over the `gh issue …` CLI — the sole seam between the incident subsystem and GitHub; `from_env()` reads `SIBYL_INCIDENTS_GH_TOKEN`/`SIBYL_INCIDENTS_GH_REPO` (default `sibyl-o/sibyl`) and returns `None` on an unset/empty token so callers fail-soft to dry-run instead of shelling out unauthenticated. The retry asymmetry IS the design: `comment`/`add_label`/`close`/`reopen` retry with jittered backoff (`min(30, 2**attempt) + uniform(0, 0.5)`, `max_retries=2`) only when the stderr matches `rate limit\|secondary\|abuse\|429\|502\|503`, and `close`/`reopen` short-circuit an `already`-in-stderr to success BEFORE retry classification and re-check it on EVERY re-run (a 502-on-actual-success followed by an "already closed" retry must not raise, or `run_close_sweep`/`run_reconcile` would mislabel the incident) — whereas `create_issue` is deliberately SINGLE-ATTEMPT and never retried, because create is non-idempotent and a retried transient failure whose create succeeded server-side would mint a second, duplicate issue; crash-idempotency for create is restored by the projector's adopt-by-marker on the next reconcile pass instead. Reads (`list_open_incident_issues`, `issue_state`) never retry and never raise — they log and return `[]`/`None` — and the list call pins `--limit 200` because `gh issue list`'s default of 30 would silently truncate the adopt-scan and cause duplicate creates. Every method builds `--repo` into its own argv (not the default runner) so injected fake runners in tests see the exact argv the real one would. |
| `incident_projector_github.py` | `ensure_issue` / `GitHubProjector`: `ensure_issue` is the single chokepoint the whole system routes through to create a GitHub issue — no other code calls `GitHubClient.create_issue`. Its branch order is load-bearing: return-existing `gh_issue_number` → **adopt-by-marker** (an `<!-- sig:{signature_hash} -->` HTML comment appended to the issue body lets a later pass re-adopt an issue whose create succeeded but whose store write crashed, which is what makes the unretried `create_issue` crash-idempotent) → **D4 recurrence routing** (when `most_recent_closed(signature_hash)` returns a row WITH a non-NULL `gh_issue_number`, the `close_reason` is looked up in `_REOPEN_COMMENTS`: `auto_resolved`, `operator_resolved` and `ttl_expired` all reopen that same issue with a per-reason comment carrying the CURRENT observed values, and `increment_reopen_count` the new incident; `superseded` and any unrecognised reason do not reopen — the supersede sweep's successor incident is live, so reopening the subset would duplicate it. Only when the reopen itself raises does `relates` get recorded, so the create branch prefixes the BODY with `Relates to #N`. Reopening on `operator_resolved`/`ttl_expired` reverses the original locked D4 as of 2026-09-16: measured on the live PG, 11 of 248 closed-with-issue incidents were `auto_resolved` vs 116 `operator_resolved` + 59 `ttl_expired`, and a recurrence minted a DUPLICATE issue 72 times (28 after an operator close, 18 after a TTL close) — the old policy did not honour the operator's close either, it just made the recurrence arrive as a new number with none of the history) → create. `allow_create` defaults to `False` (fail-closed) and only `incident_reconcile.run_reconcile` passes `True` — that sweep is flock-single-flighted by `scripts/incident_sweep.py` and capped (`max_creates=5` plus a consecutive-failure circuit breaker), making it the sole place in the system that can mint an issue, so every branch above create must stay pure or idempotent-only. Everything is best-effort: a create failure is caught and returns `None`, leaving `gh_issue_number` NULL so the next pass retries (dedup-safe via adopt), and a reopen `GitHubError` falls through to the create branch; titles/bodies go through `incident_redact.redact` and the title is capped at 200 chars, labels are `incident` + `sev/<severity>` + optional `domain/<domain>`. `GitHubProjector` is the live drop-in behind `DryRunProjector`'s `.project()` interface, handling only `open` and `recurrence` (comment wording differs when `transition == "severity_escalated"`) and unknown kinds as a debug no-op. It calls `ensure_issue` at the default `allow_create=False`, so the projector itself can never create an issue — first-time creation is left to the reconcile sweep. It adds exactly ONE try/except of its own (#1727), around the recurrence-path `store.get()` that fetches `payload` for the `### Observed values (current)` block — that read feeds an OPTIONAL section and the projection slot is already claimed, so a transient DB error would lose the hour's one recurrence notice rather than defer it; it logs and posts the comment without observed values. Delivery itself stays fail-loud: a `GitHubError` from `client.comment` propagates so `CompositeProjector` records the child failure and `incident_ingress` keeps the durable `pending_escalation` marker (a failed create/reopen inside `ensure_issue`, by contrast, is swallowed to `None`). Closes are deliberately NOT routed through it — the close sweeps call `client.close` directly, AFTER the PG row is closed, so a GitHub failure can never hold the system of record open; the issue it leaves open is re-closed by `run_reconcile` phase (c). |
| `incident_slack.py` | `SlackClient` / `SlackProjector` + `SlackError` / `_escape_mrkdwn` / `_is_muted` / `_incident_buttons` (P1c): the live Slack fan-out, wired alongside `GitHubProjector` by `incident_hook._select_projector` behind the same `.project(action: dict)` interface — as a `CompositeProjector` only when BOTH `SIBYL_INCIDENTS_GITHUB` and `SIBYL_INCIDENTS_SLACK` are on (GitHub first, spec §5.0); either flag alone wires that projector UNWRAPPED, deliberately, so the live GitHub-only config keeps its exact behavior. Posts a Block Kit notice with Acknowledge / Snooze 4h / Snooze 24h / Snooze until 9am ET / Resolved / Pin-for-follow-up buttons on `open` and on unmuted `recurrence` (any other action is a debug-logged no-op). Mind the upstream gate: post-P1c.1 `IncidentIngress` emits a `recurrence` action ONLY for a bump carrying a pending severity escalation that also wins `claim_projection_slot`, so plain recurrences never reach this projector — and `open` notices are never mute-suppressed. Deliberately SYNCHRONOUS, unlike `webhooks.py`'s async `chat.postMessage` poster, because every projector is called synchronously from `IncidentIngress`; `project()` RAISES on delivery failure BY DESIGN so the composite/ingress layer catches, logs, and keeps the `pending_escalation` marker (ingress clears it only when projection returned OK) — an internal catch would silently report success. It READS `muted_until` and never writes it: the button handler in `incident_slack_actions.py` owns that column from a different process. Three traps are encoded rather than commented away: `_TITLE_CAP = 200` (the same cap `ensure_issue` applies in `incident_projector_github.py`) rendered in a Block Kit **`section`** block (3000-char text limit), never `header` — `header` caps at 150 chars, so a long-titled incident would fail `invalid_blocks` and, once fail-soft swallowed it, permanently stop posting; `_escape_mrkdwn` escapes `&` FIRST (or the `<`/`>` entities double-escape) so an `<!channel>`/`<!here>` substring in externally-sourced `signature_debug` can't fire a live broadcast mention — the title pipeline is `redact()` → `[:_TITLE_CAP]` → `_escape_mrkdwn`, and every interpolated field (title, domain, escalated severity) goes through the escaper; and `_is_muted` normalizes a naive `muted_until` to UTC before comparing — defensive only (psycopg2 returns aware datetimes for the `TIMESTAMPTZ` column and the sole writer always writes aware), but cheap insurance because an aware-vs-naive `TypeError` would now propagate and read as a delivery failure. `from_env()` requires `SLACK_BOT_TOKEN` + `SLACK_CHANNEL_INCIDENTS` with no fallback to `PAGES`/`OPS`/`DIGEST` and returns `None` (fail-soft no-op, GitHub/PG unaffected). `_REPO = "sibyl-o/sibyl"` hardcodes the repo in the issue link. Keeps no durable channel+ts ref — every notice is a NEW message, never an edit of a prior one. |
| `incident_slack_actions.py` | `handle_incident_action` + `_next_9am` / `_handle_resolve` / `_handle_pin` (P1c): the button-press mutation half of the Slack layer, deliberately split into its own Bolt-free module because it runs inside the `slack_app.py` process — a DIFFERENT process from the alert-emitting daemons that import `incident_slack.py`'s `SlackProjector` (`slack_app.py`'s `@bolt.action(INCIDENT_ACTION_RE)` handler → `resolve_incident_action`, a thin wrapper that builds `IncidentStore` + `GitHubClient` per call and writes the audit trail, mirroring how `resolve_recommendation` is separate from its own Bolt wiring). Never raises: every path returns a `{"ok", "text"\|"error"}` dict for the wrapper to render. Acknowledge = `set_muted_until(now + 1h)`; snooze = +4h / +24h / `_next_9am` — wall-clock date arithmetic in a HARDCODED `_LOCAL_TZ = America/New_York` (not read from the OS, so the result is deterministic in tests) using `local_now >= target` so exactly 09:00:00 ET rolls to tomorrow; per its docstring it replaced a literal-tomorrow version under which a 4:39am snooze muted for 28h. `_handle_resolve` respects `mark_operator_resolved`'s rowcount CAS: on a lost CAS it reports the row's TRUE current `state`/`close_reason` instead of a false "resolved by you", and attempts the GitHub close only when the CAS won OR the recorded `close_reason` is already `operator_resolved` (a legitimate retry of the same operator action after e.g. a transient rate limit) — never on `auto_resolved`, where the sweep did the closing and a "Resolved via Slack by <@actor>" comment would be a misattributed audit entry. That close sits under a broad `except Exception` (not just `GitHubError`) precisely because `mark_operator_resolved` has ALREADY committed by then, so no guard downstream of it may convert a real PG success into a reported failure. `_handle_pin` adds the `follow-up` label via `gh_client.add_label` and returns an actionable error (never an exception) when there is no `gh_issue_number` yet, no GitHub client configured in this process, or the label call raises `GitHubError`. |
| `incident_reconcile.py` | `run_close_sweep` / `run_ttl_close_sweep` / `run_reconcile`: the runtime executor the incident system was missing — P0/P1a built the schema and the `due_closes`/`incidents_needing_issue`/`active_with_issue`/`closed_with_issue` store queries, but nothing ever walked them. The CLOSE sweeps (and the supersede sweep) close the PG row FIRST and the GitHub issue after it, so a GitHub outage (2026-11: a rejected `SIBYL_INCIDENTS_GH_TOKEN`) cannot hold an incident open; the failed projection close is logged and counted, and phase (c) below re-closes the issue; `run_ttl_close_sweep` is the flood backstop for actionable types with NO registered recovery event (`broker_connectivity`, `memory_pressure`, audit findings) — they never call `schedule_close`, so `recovery_pending_since` stays NULL, the recovery-driven `run_close_sweep` would never retire them, and the tracker grew unbounded. Faults that DO have a recovery pairing (`paper_daemon_down`) are deliberately EXCLUDED from the TTL path — quiet is not recovered. `run_reconcile` heals drift in BOTH directions because gmk has no inbound webhook — this periodic sweep is the only mechanism that ever sees an operator's manual GitHub close, or a create that succeeded on GitHub but crashed before the PG stamp. It is phase-ordered and per-incident isolated: (a) create/adopt via the `ensure_issue` chokepoint, capped at `max_creates=5` with a `_MAX_CONSECUTIVE_CREATE_FAILURES = 3` circuit breaker so a GitHub outage/rate-limit backs off instead of being re-hit once per needing-issue row (the open-issue list is fetched ONCE and threaded through); (b) operator-close, which marks the PG row only and requires `client.issue_state(n) == "CLOSED"` confirmation because missing-from-the-open-list alone is not sufficient (the list lags, labels get stripped); (c) re-close of closed-in-PG/open-in-GH orphans, SKIPPING any issue number a live incident currently owns. Driven by `scripts/incident_sweep.py` (flock single-flight, the only caller passing `allow_create=True`) on the user-scope `sibyl-incident-sweep.timer` (boot + every 10 min). The sweep passes one `ProjectionTally` through every closer and the re-close; any failed GitHub close records a WARNING `incident_projection_failed` incident, recovered by a later sweep that attempted closes and saw none fail. `SIBYL_INCIDENTS_GITHUB` and the token gate the WHOLE sweep: with either off it exits 3 and nothing closes in PG either. |
| `incident_redact.py` | `redact`: the pure, dependency-free regex scrubber applied to the free-text strings the incident system sends off-box — GitHub issue titles, body context and comment bodies (`incident_projector_github.py`, injectable as its `redactor` arg), the `signature_debug` line in Slack incident notices (`incident_slack.py`), and the same signature line in the daily digest (`incident_digest.py`). Under-redaction is the graver risk, so the patterns lean broad on token/key SHAPES (`ghp_`/`github_pat_`/`xox[baprs]-`/`sk-`/`AKIA…`/JWT `eyJ…`, plus a prefix-tolerant keyword-assignment rule — `api[_-]?key`/`access[_-]?key`/`secret`/`token`/`password`/`passwd`/`passphrase`/`credential`/`bearer` surrounded by `[A-Za-z0-9_]*` so a plain `\b` can't miss `AWS_SECRET_ACCESS_KEY=…` — a separate `Bearer <tok>` rule because the space defeats the `[:=]` form, emails, `/Users\|/home` paths, 32+-char hex, and a 40+-char base64 catch-all for prefix-less secrets) — but prices, percentages, tickers and P&L must survive because triage needs them, which holds because financial figures never form 40-char contiguous alnum runs. Each pattern is applied over the whole text in list order (a sequential `sub` per pattern, not one pass); everything matched becomes the literal `[redacted]`; empty input is returned unchanged. |
| `incident_hook.py` | `get_ingress` / `build_ingress` / `reset_ingress` + `_select_projector`: the env-gated wiring seam between the alert stacks and the incident tracker. Returns `None` (→ no-op wiring, incidents simply absent) unless `SIBYL_INCIDENTS_ENABLED` is truthy AND `_pg_reachable()` succeeds — a real connect-and-close with `connect_timeout=3` so an unreachable PG degrades to silence instead of adding latency to the alert-dispatch path the first time an incident-severity alert fires. `get_ingress()` is the production entrypoint: a double-checked-lock process singleton (`_INGRESS`/`_BUILT`/`_INGRESS_LOCK`) so `webhooks.WebhookNotifier.from_env` (which auto-attaches `ingress.webhook_hook`) and `cli.factory` share exactly ONE `IncidentIngress`/`IncidentStore`; `build_ingress()` stays the un-cached builder and `reset_ingress()` is test-only. `_select_projector` gates the two off-box surfaces INDEPENDENTLY — `SIBYL_INCIDENTS_GITHUB` and `SIBYL_INCIDENTS_SLACK`: both configured → `CompositeProjector([GitHubProjector, SlackProjector])` with GitHub always first (spec §5.0); either alone → that projector UNWRAPPED (a single-element composite would be a behavior change for the live GitHub-only prod config); neither → `DryRunProjector`. Every stage is fail-soft and logs: a missing `SIBYL_INCIDENTS_GH_TOKEN` or `SLACK_BOT_TOKEN`/`SLACK_CHANNEL_INCIDENTS` makes that client's `from_env()` return `None` and degrades ONLY that projector, never the other, and never breaks process startup. |
| `incident_projector_composite.py` | `CompositeProjector`: fan-out projector that routes one incident action to every child in list order, so `GitHubProjector` and `SlackProjector` BOTH see every action with neither able to break the other. Each child's `.project()` is wrapped in its OWN try/except INSIDE the loop — a single try/except around the whole loop would still run every projector up to the one that raises and then silently skip every projector after it, and because GitHub is always listed first a one-directional test would pass against that broken version (`test_incident_projector_composite.py` regression-tests both directions). Returns `True` iff EVERY child succeeded (children's own return values are ignored), which is load-bearing for P1c.1: `IncidentIngress._project` returns that bool and the ingress CAS-clears the durable `pending_escalation` marker only when it is `True`, so a partial failure (GitHub ok, Slack down) keeps the escalation pending for the next recurrence to retry rather than dropping it. Its children RAISE on delivery failure by design — this is the layer meant to catch, log, and preserve the marker. |
| `incident_projector_dryrun.py` | `DryRunProjector`: the default projector `incident_hook._select_projector` falls back to when neither `SIBYL_INCIDENTS_GITHUB` nor `SIBYL_INCIDENTS_SLACK` is configured — it logs the action it WOULD take and appends it as a JSON line to `data/incidents/dryrun_projection.jsonl` (override via `sink_path`) for offline inspection, writing NOTHING off-box. Built for the P0 shadow soak so the whole ingress→signature→projection path could be exercised against real alert traffic before any GitHub write was armed; the live projectors are drop-in replacements behind the same `.project(action)` interface. Sink writes are best-effort (parent dirs created on demand, write failures logged and swallowed) and `.project()` returns `None`, which `IncidentIngress._project` normalizes to success. |
| `ops_dashboard.py` | `create_app()` (default port 8271): the ops-portal FastAPI app factory — `DashboardDataReader` (file-first, fail-soft-PG reads, mtime+TTL cache) + `SettlementToLiveBridge` (settlement → `/ws/live` adapter), two independent fail-closed auth layers, CSP/CSRF middleware, and the lifespan's PG listeners + background push loops. Full breakdown in "Ops dashboard (`ops_dashboard.py`)" below. |
| `portal_routes.py` | `build_router()` / `register_ws_routes()`: the portal's entire HTTP surface (9,386 lines, 90 routes) — page fragments, the `/api/portal/*` reader fleet, `Role.ADMIN` mutators, the boot-composite endpoints (`/live`, `/tomorrow`, `/chatops/overview`, `/festina`), and `/ws/live`. Full breakdown in "Portal routes (`portal_routes.py`)" below. |
| `portal_routes_incidents.py` | `register_incident_routes()` / `read_open_incidents()`: `GET /api/portal/incidents/open` (INC), the open incidents from the incidents table, the system of record, for Live (§3 system health, and the hero: never TRADING CLEAN while a critical incident is open or the table is unreadable) and Tomorrow (never "unblocked" on the same terms). Reads with `incident_store._ACTIVE_STATES` in ONE READ ONLY transaction (`portal_routes_rsi._read_only`) and serves each row through the RSI page's `_incident_view` allowlist and `_redact`; the counts are the table's, not the page's; an unreadable table is `{error}`, never zero; a muted incident is counted and labelled `muted`; a handled failure counts against Live's handler-error bucket. Also the `/api/portal/live` composite's `incidents_open` section (the same read). 15 s single-flight. |
| `portal_routes_rsi.py` | `register_rsi_routes()` / `build_rsi_weather()` / `compute_gate()` / `earliest_flip()`: `GET /api/portal/rsi/weather`, the RSI page's composite (`pages/rsi.html`, nav `g n`). Shows the weather v3 G2 rounds, every family θ's streak, G4 floor and earliest flip (a projection), and the round clock. Every gate number is the gate's OWN judgement: `weather_paired_gate.paired_streak`'s `judged` per θ per round (built as `WeatherTournament._paired_verdict` builds it), beside the persisted PG `family_run` `judged.*` read READ ONLY through `scripts/check_v111_weather.py`'s reader; a Bonferroni fallback shows `method: bonferroni` and no crit, and non-finite values are `null` plus a reason. Read-only: never saves the state (a test pins its sha256). The clock, state bytes, registry rows and a cheap newest-verdict probe are acquired once per 15 s for every caller (single-flight); the gate is computed in a worker thread with a timeout, keyed by (state sha, every weather registry row's id/version/status/digest, newest verdict id), over exactly the acquired bytes and rows. The freeze fails CLOSED: while the round service runs or its clock is unreadable, nothing is computed and the last stable snapshot is served with its own provenance. Public errors are logical ids and bounded codes (archive free text is logged, never served). Operational sections, each read once per 15 s behind its own single-flight: §3 re-score status (the runbook's own `_rule_problem` on the persisted matrix, "inferred from the matrix", a pre-rule crit marked pending), §7 books (`check_r3.BOOKS`; each kill switch via `KillSwitch.restore_state`, keyed on `triggered`; trips from PG `sibyl_events`), §7b incidents touching weather (the straddle tripwire found by its probe tag), §8 the v4 recorders (each unit's own exit legend; files by pid; never the journal), §9 post-flip (collapsed until a θ is shadow_production or paper_active; Layer 0 and the look-1 store). No halt or clear control on the page. |

## The detector exit contract (`exit_contract.py`)

Detectors answer two questions with one integer: `0` ran clean, `1` the detector
broke, `DETECTED_EXIT_CODE` found something. systemd calls any non-zero exit
`failed` unless the unit sets `SuccessExitStatus`, and **transient** units
(`systemd-run`) inherit nothing — a gap that rendered three real RSI verdicts as
crashes.

`build_launch_argv` / `render_launch_block` generate a launch command instead of
requiring one to be remembered; `lint_launch_text` flags launch sites that omit
the contract, and is registered as CI check
`repo/launch-sites::exit_contract_launch_sites`.

**Detection is exit 42, not 2.** Exit 2 is the getopt *usage-error* convention —
argparse, click, CPython on a bad script path, bash parse errors (raised before
any ERR trap can exist), grep/diff/sed/tar/make, and `gzip` on a mere warning all
emit it. Blessing 2 launders every one of those into "a scientific detection".

**Measured, gmk systemd 257.13:** `SuccessExitStatus` flips `Result` to `success`
and *preserves* `ExecMainStatus`, so `(Result, ExecMainStatus)` does encode three
states — `success|0` clean, `success|42` detected, and any non-`success` `Result`
(`exit-code` with an unblessed status, plus `signal`, `timeout`, `core-dump`)
broken. (An
earlier note here claimed the status collapsed to 0. That was a measurement
artifact of the transient launch path: a `Type=simple` unit is `active` at fork,
and an unloaded unit answers `systemctl show` with defaults — both read `0/0`.
See `scripts/systemd_exit_contract_null_battery.sh`.)

The verdict is nonetheless **unconsumed** (this deployment's exit-status
consumers are all failure-triggered; `OnSuccess=` exists on 257.13 — verified by
probe — but nothing is wired to it, and it would not separate clean from blessed
anyway, both being successful exits), **unpersisted** on the *transient*
production launch path (the unit is unloaded after it exits, and `systemctl show`
then answers with defaults), and **unelaborated** (one code per detection is a
bit, never the evidence). That is why the verdict collector below exists.

Three declaration markers, each meaning something different: `sibyl:
no-exit-contract` (not a detector), `sibyl: exit-contract-legacy` (a lineage that
cannot be remapped yet), `sibyl: exit-contract-superseded` (a signed historical
record).

## RSI verdict collector (B-7)

Because a blessed exit status is never surfaced and does not persist, the
artifact is the durable channel — and a canary `HALT`, a `TERMINAL` derivation
and an `INSTRUMENT_REFUSAL` each sat unread for days while their artifacts were
on disk. Run via
`sibyl monitor verdict-collect [--dry-run]`.

| File | Purpose |
|------|---------|
| `verdict_ledger.py` | Per-artifact adapters for the five verdict shapes, which genuinely disagree. Malformed or unrecognised is an actionable row, never silence. `reconcile_run` makes **absence a row** (`NO_ARTIFACT`); `ingest` separates `duplicate` from `conflict`. |
| `verdict_scan.py` | Row serialization, `ack_key`, the `unacked` fold, a `(size, mtime)` scan cursor, and `classify_parse_failure` — mid-write is a retry, byte-stable is an alarm. |
| `verdict_store.py` | Append-only `verdicts.log` + `acks.log`. Un-acked is a fold, never an UPDATE. One record = one `os.write` on `O_APPEND` + fsync, with a leading newline so a torn write can only corrupt itself. A torn **tail** is tolerated; a corrupt line with a complete record after it raises `LedgerCorruption`, because that was a committed verdict. |
| `verdict_collector.py` | The tick: scan → ingest → persist → deliver → ack, under an `flock` single-writer lock. Ordering is the correctness argument — the verdict is durable before any send, so an outage costs a retry, not a verdict. |
| `verdict_expectations.py` | Launch-time registration (D3) — the only absence oracle that survives, because a transient unit goes active → *gone* and polling loses that race. Two deadlines, because a7's envelope is 11–22h while a canary is minutes: **soft** is "mention it", **hard** is "this verdict is not coming". Attempt supersession is load-bearing — without it a 3–6 round runner pages on every retry. |
| `auditing/checks/verdict_collector.py` | The independent liveness checker — heartbeat freshness plus oldest-undelivered. Registered as `monitoring/verdict-collector::verdict_collector_liveness`. A missing heartbeat is not-ok, never "fresh": never-started is the failure mode. |
| `verdict_transport.py` | Telegram delivery. `parse_mode` is disabled because verdict headlines are statistics full of `_` and `*`, and Telegram rejects unparseable entities — Markdown would fail permanently on exactly the verdicts that matter most. |

## Verdict Shepherd — the agent layer's first loop (design doc `2026-08-31-verdict-shepherd-design.md`, M1)

The collector above turns a rotting artifact into a durable, delivered row — but
delivery is a headline, not a decision surface. Three real verdicts (`rsi-canary`
HALT, `a6-collect` TERMINAL, A7's `terminal_non_powerable` TERMINAL) each sat
unread 2-3 days after being paged because the decision work — read the artifact,
re-derive the criterion, weigh amendments — still landed entirely on the operator.
The shepherd closes that joint: for each eligible verdict it drafts a deterministic
context pack, runs one bare-mode Claude turn to produce an adjudication memo, opens
a DRAFT-ONLY PR touching only `docs/adjudications/<campaign>/<id>.md`, pages the
operator, and polls merged PRs back into its own ledger. Authority is unchanged and
testable: draft, stage, page, refresh are the agent's; marking a PR ready, filling
the decision block, and merging are the OPERATOR's, always — nothing in this
package may call `gh pr merge`, pass `--ready`, create a research ticket, launch an
experiment, or edit a pre-registration. Run via `sibyl monitor verdict-shepherd
[--allowlist a7,a8 | --general] [--pending]` (0 clean / **42** detected — a PR
staged, a confirmed page, or a parse-error row / 1 broken).

**M1's live scope is effectively RSI-A7 only.** `PILOT_IDENTITIES` was read-then-
pinned from gmk's real 162-row verdict ledger (2026-08-31), not the design's
assumed layout: A7 sealed under `run="rsi_run4_a7"`; **A8 has zero rows** — its
VOID determination lives only in `docs/preregistration/2026-08-30-a8-path-
forward.md`, a document no collector adapter watches — so `PILOT_IDENTITIES["a8"]`
is a four-`"UNVERIFIED"` placeholder, structurally unmatchable by
`eligible()`/`ack_key` rather than a guessed tuple. A real A8 identity gets pinned
only when an A8 verdict artifact actually exists for the collector to ingest; never
seed a synthetic row into gmk's production ledger to make it shepherdable.

| File | Purpose |
|------|---------|
| `shepherd_store.py` | `ShepherdStore` / `ShepherdJob` / `Adjudication` / `eligible()` / `campaign_of()` / `PILOT_IDENTITIES`. Two append-only ledgers (`shepherd_jobs.log`/`adjudications.log`) the shepherd owns; NEVER opens `verdicts.log`/`acks.log` — the collector's own outbox. Reads `strict=True` (the opposite of the collector's ack-log tolerance): a silently-dropped `"open"` row would re-open a duplicate PR, so a torn committed row raises rather than vanishing. Page cap (≤2/identity) and the one-terminal-decision-per-identity guard both live IN THE STORE, not only in the caller. |
| `shepherd_pack.py` | `assemble()` → `Pack`. Deterministic, byte-budgeted (256 KiB, checked against raw file bytes only, never truncated — `PackTooLarge` on overflow), bare-mode context pack: a hardcoded per-campaign document allowlist (`CAMPAIGN_DOCS`) is Python-as-allowlist, never agent search. Every source is scanned for `TRADING_MARKERS` before assembly completes — a hit is `PackContaminated`, never a silent drop. |
| `shepherd_memo.py` | `build_prompt()` / `lint_memo()` / `parse_decision_block()`. One decision-block schema, two moments: linted EMPTY at draft time (only the four identity fields pre-filled, stamped by Python from the verdict — never the LLM, so identity survives a transcription risk) and parsed FILLED at merge time (the four operator fields, filled via the GitHub UI before merging). The fence must occur exactly once — enforced at both the lint and the parse end, never anchor-to-last. |
| `verdict_shepherd.py` | `draft_memo()` (the ONLY sanctioned bare-mode caller — `ClaudeCliClient(bare=True, cwd=<fresh tmpdir>)`, never `claude_print_invoker.call_llm`) → `open_adjudication_pr()` (throwaway git worktree, draft-only PR, empty body) → `page()`/`maybe_repage()` (Telegram, `parse_mode=None`) → `poll_merged_adjudications()` (`PollOutcome(rows, conflict_pages)`, one-terminal-decision-per-identity) composed by `tick()` (`flock`-exclusive `.shepherd.lock`, at most one draft per tick, per-phase containment) → `TickStats`. `pending_summary()` backs `scripts/rsi_launch_preflight.py` (read-only launch-time annotation, fail-open, always exits 0). |
