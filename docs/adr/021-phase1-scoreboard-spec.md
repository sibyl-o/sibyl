# ADR-021 Phase-1 Measurement Scoreboard — Implementation Spec

High-conviction, buildable design. Verified against source: `SettlementEvent` (settlement_bus.py:60-75), the publish/settle choke point (live_trader.py:3154-3236), the rich `record` dict that already carries `model_id` (live_trader.py:3170), `Signal.metadata` (signal.py:59), and the wiring hub `create_settlement_subscribers` (cli/factory.py:50, `bus.subscribe` at :97).

---

## 0. The root problem this spec fixes

A settlement is never tied to the model+version that produced the prediction. `SettlementEvent` carries no `model_id`/`model_version`/`opened_at`/`entry_price`/`regime`. `PerModelTracker` is misnamed — it buckets by `event.domain`, not model. So per-(model,version) rolling IC is *structurally impossible today*. The keystone is **stamping model identity onto the prediction and carrying it to settlement**, then persisting a longitudinal, cost/regime/time-to-resolution-aware series with CIs. Everything below serves that spine.

**Storage decision: PostgreSQL via alembic, not JSONL.** Prod runs `SIBYL_REGISTRY_BACKEND=pg` (ADR-011, gmk is PG-SoT). The ledger must survive daemon restarts, be queryable by `(model_id, model_version, horizon_bucket, regime_id, settled_at)`, and be the FK-validated join target for `model_registry`. JSONL can't do indexed range queries or referential integrity, and the crypto zero-fee / 11× economics double-count incidents prove append-only files drift. **Exception:** we *also* mirror the P1-2 series to `data/<domain>/rolling_ic.jsonl` in the exact shape the portal already parses (portal_routes.py:5733-5750) so `not_tracked` flips to live with **zero portal change** — PG is SoT, JSONL is a read-cache sidecar.

---

## 1. ALPHA EVENT LEDGER (P1-1)

### 1a. Storage — new alembic migration `039_alpha_event_ledger.py`

Two-phase write: one immutable row per **prediction** (at decision time, *including gate-rejected/unfilled WATCH/HOLD names* — we measure the **model**, not the executor, and 99% of names never fill), settlement back-filled on resolve.

```sql
CREATE TABLE alpha_event_ledger (
  -- IDENTITY / PROVENANCE SPINE
  prediction_id        UUID PRIMARY KEY,                 -- MINT (uuid4) at decision time
  trace_id             TEXT,                              -- existing 12-hex correlation (live_trader.py:1380); nullable
  model_id             TEXT NOT NULL REFERENCES model_registry(model_id),
  model_version        INTEGER NOT NULL,                  -- registry.version
  model_dir            TEXT,                              -- the config-pin live identity (factory @production)
  challenger_name      TEXT,                              -- tournament_registry.py:102; NULL for production
  feature_set_id       TEXT,                              -- MINT = sha256(ordered feature_schema.json names)
  domain               TEXT NOT NULL,
  strategy             TEXT,
  regime_id            TEXT,                              -- MINT (see §5)
  -- PREDICTION
  contract_id          TEXT NOT NULL,
  event_ticker         TEXT,                              -- dedup spine (strip -TEAM / bracket family)
  predicted_prob       DOUBLE PRECISION NOT NULL,         -- model P(YES)
  predicted_rank       INTEGER,                           -- cross-sectional ranker position (equities)
  market_price_cents   INTEGER,                           -- YES ask at entry (edge-vs-market basis)
  edge_cents           INTEGER,
  side                 TEXT,
  side_known           BOOLEAN NOT NULL DEFAULT TRUE,
  predicted_at         TIMESTAMPTZ NOT NULL,
  horizon_bucket       TEXT,                              -- P1-4 ttr key: 'intraday'|'1d'|'1w'|'1m'|'1q'|'futures'
  -- SCALAR-BRACKET GEOMETRY (carried from SettlementEvent)
  strike_type          TEXT,                              -- 'greater'|'less'|'between'|'custom'
  floor_strike         DOUBLE PRECISION,
  cap_strike           DOUBLE PRECISION,
  feature_snapshot     JSONB,                             -- optional, for forensics
  -- SETTLEMENT (NULL = open)
  outcome              BOOLEAN,
  settled_price_cents  INTEGER,
  gross_pnl_cents      BIGINT,
  cost_cents           BIGINT,                            -- venue CostModel/TCA, NOT trusted from gross
  realized_pnl_cents   BIGINT,                            -- net-of-cost (= gross - cost)
  settled_at           TIMESTAMPTZ,
  settle_reason        TEXT,
  time_to_resolution_hours DOUBLE PRECISION,              -- settled_at - predicted_at
  is_backtest          BOOLEAN NOT NULL DEFAULT FALSE,    -- gate synthetic settlements out of the scoreboard
  created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),

  UNIQUE (model_id, model_version, contract_id, predicted_at)   -- natural idempotency on the prediction
);
CREATE INDEX ix_ael_model_settled  ON alpha_event_ledger (model_id, model_version, settled_at);
CREATE INDEX ix_ael_domain_pred    ON alpha_event_ledger (domain, predicted_at);
CREATE INDEX ix_ael_horizon_settled ON alpha_event_ledger (horizon_bucket, settled_at);
CREATE INDEX ix_ael_open           ON alpha_event_ledger (contract_id) WHERE settled_at IS NULL;
```

Note: `trades` (migration 015) already has `model_version_id`/`feature_snapshot`/`regime_tag`/`pnl_cents` but it is **dark (zero writers)** and **fills-only** — it structurally cannot be the ledger because gate-rejected/paper predictions never fill. Do not repurpose it.

### 1b. The WRITE hook (prediction time) — mint provenance

**Step 1 — stamp identity onto the Signal.** At predict time, every domain's signal-emit path writes into `Signal.metadata` (signal.py:59, already the JSONL-context dict):
```python
signal.metadata["prediction_id"]   = uuid4().hex          # durable PK (trace_id is ephemeral/48-bit)
signal.metadata["model_id"]        = <registry model_id>
signal.metadata["model_version"]   = <registry version>
signal.metadata["model_dir"]       = <pinned dir>
signal.metadata["feature_set_id"]  = feature_set_id(model_dir)   # sha256 of feature_schema.json names
signal.metadata["regime_id"]       = regime_id(...)       # §5
signal.metadata["challenger_name"] = <name or None>
```
`feature_set_id` minted from `models/feature_schema.py` (sha256 of ordered feature names — deterministic, stable per model_dir).

**Step 2 — write the ledger row.** A new `AlphaEventLedger.record_prediction(signal, market_price_cents)` (mirroring the two-phase shape of `positions/trade_recorder.py:68/148`) inserts the open row at the point where signals are finalized (post-risk-gate, pre/at order intent), for **all scored names** — filled or not. This is the single place that captures the model→prediction edge.

### 1c. The JOIN hook (settlement time)

Settlement enrichment must flow through the bus so it is **cross-process + replay-safe** for all 7 domains. That requires enriching `SettlementEvent` (the lossy-event problem):

**Enrich `SettlementEvent`** (settlement_bus.py:60-75) following the `trace_id`/`side_known` optional-default precedent — add `prediction_id`, `model_id`, `model_version`, `opened_at`, `entry_price_cents`, `edge_cents`, `regime_id`, `cost_cents` (all `| None = None`). The rich `record` dict at live_trader.py:3154-3173 already has `model_id`, `entry_price_cents`, `edge_cents` in scope at the publish site (:3224) — pass them through. `opened_at` comes from `Signal.created_at` (signal.py:60) threaded via `sig_data`. **Must mirror in BOTH `_serialize_settlement` (pg_event_bus.py:592) AND `_deserialize_settlement` (:630)** or the new fields silently strip cross-process (the documented strike_type round-trip trap at :617-626).

**`AlphaEventLedger.mark_settled(event)`** — wired as a `SettlementSubscriber` at the factory hub (cli/factory.py:97, next to `PerModelTracker`). On `on_settlement`:
1. Dedup on `(contract_id, settled_at)` — **copy `PerModelTracker._settlement_key` verbatim** (model_tracker.py:84-105); PgEventBus replays last 24h (cap 200) on every restart (pg_event_bus.py:399-418) + NOTIFY-fans cross-process, so a naive UPDATE double-fires.
2. Drop if `is_backtest` (filter on producer_id / a `backtest` flag — walk_forward_live.py:1114 publishes through the same bus).
3. UPDATE the open row matched by `prediction_id` (preferred) else `(model_id, model_version, contract_id, predicted_at)`; if no open row (legacy/missing provenance), INSERT a settlement-only row with `model_id` from the enriched event or domain default.
4. Compute `cost_cents` from the venue CostModel/TCA (festina `fill_costs.py`; **never** trust `realized_pnl_cents` as net — the crypto +78% zero-fee incident); set `realized_pnl_cents = gross - cost`, `time_to_resolution_hours = settled_at - opened_at`.

### 1d. Provenance IDs — exist vs mint

| ID | Status | Source |
|---|---|---|
| `model_id`, `model_version`, `model_dir` | **exists** | model_registry / registry.py:28-31 |
| `challenger_name` | **exists** | tournament_registry.py:102 |
| `trace_id` | **exists** (ephemeral, lossy) | live_trader.py:1380 |
| `contract_id`/`event_ticker`/`domain`/`predicted_prob`/`edge_cents` | **exists** | Signal (signal.py) |
| `prediction_id` | **MINT** uuid4 at decision time | new |
| `feature_set_id` | **MINT** sha256(feature_schema names) | new |
| `regime_id` | **MINT** (today only calendar-coarse, positions/regime.py:81; LiveTrader._get_regime_state() :3353) | new |
| **the join itself** (model_id→settlement) | **MINT/stamp** onto Signal.metadata → SettlementEvent | new |

---

## 2. THE PRODUCTION-QUALITY SERIES (P1-2)

**Do NOT wire `monitoring/model_performance.py` verbatim.** Its header says "EXPERIMENTAL — NOT WIRED"; thresholds (`min_accuracy 0.53`/`max_brier 0.22`, model_performance.py:48-49) are directional-accuracy, wrong for the IC-scored equities ranker; it is a strict subset of the already-wired `PerModelTracker` and overlaps the live ADWIN/PSI/conformal/DriftGate stack. Wiring it regresses.

**Build a new `ScoreboardSubscriber`** (src/sibyl/monitoring/scoreboard.py), attached at the single wiring hub `create_settlement_subscribers` (cli/factory.py:97) → live for all 7 domains at once.

- **Subscribes to:** `on_settlement(event)` (the enriched event from §1c). Same dedup key `(contract_id, settled_at)`.
- **Reads from:** the `alpha_event_ledger` (the join row is the unit of computation), not just the event — so it sees `predicted_prob`, `outcome`, `predicted_rank`, `market_price_cents`, `cost_cents`, `regime_id`, `horizon_bucket`.
- **Computes per `(model_id, model_version, domain, horizon_bucket, window_days, regime_id)`**, on a rolling window:
  - **Binary domains** (NFL/MLB/NHL/weather/economics/crypto): Brier, log-loss, ECE/calibration-MAE, hit-rate, edge-vs-market, realized-return-after-costs.
  - **Cross-sectional equities:** Spearman Rank IC (composite vs forward excess return) + IR.
  - Bootstrap 95% CIs on the headline metric (Rank IC for equities, Brier for binary).
- **Persists to** a second new PG table `model_performance_series` (same migration 039):
```sql
CREATE TABLE model_performance_series (
  series_id BIGSERIAL PRIMARY KEY,
  computed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  model_id TEXT NOT NULL, model_version INTEGER NOT NULL, domain TEXT NOT NULL,
  horizon_bucket TEXT NOT NULL, window_days INTEGER NOT NULL, regime_id TEXT,
  n_observations INTEGER NOT NULL,
  rank_ic DOUBLE PRECISION, rank_ic_ci_low DOUBLE PRECISION, rank_ic_ci_high DOUBLE PRECISION,
  brier DOUBLE PRECISION, brier_ci_low DOUBLE PRECISION, brier_ci_high DOUBLE PRECISION,
  log_loss DOUBLE PRECISION, calibration_mae DOUBLE PRECISION, hit_rate DOUBLE PRECISION,
  edge_vs_market DOUBLE PRECISION, realized_return_after_costs DOUBLE PRECISION,
  metric_kind TEXT NOT NULL,   -- 'rank_ic' | 'brier' — label which is authoritative for this domain
  UNIQUE (model_id, model_version, domain, horizon_bucket, window_days, regime_id, computed_at)
);
```
- **AND mirrors** the latest per-domain headline to `data/<domain>/rolling_ic.jsonl` in the **exact** shape the portal parses: `{computed_at, rank_ic, n_observations, brier, ece, ci_low, ci_high}` (portal_routes.py:5733-5750). For binary domains where Rank IC isn't the native metric, `rank_ic` carries a domain-appropriate skill proxy and `metric_kind` labels it — but the field name stays `rank_ic` so the reader needs no change.

**Reuse the metric primitives — do not re-implement:** `brier_score` / `expected_calibration_error` (learning/calibration_metrics.py:15,23); `bootstrap_brier` + `reliability_diagram_data` (domains/nfl/calibration_benchmark.py:152,123 — promote to shared `monitoring/metrics.py`, make `bootstrap_n`/seed configurable, currently fixed `RandomState(42)`); `rank_correlation` (trading/festina/_stats.py); `composite_rank_ic`/`aggregate` (backtesting/festina_ic_backtest.py). Add a `log_loss` helper (none exists).

### Portal read path (replaces `not_tracked`)

`GET /api/portal/rolling-ic` (portal_routes.py:5592) already: equities branch reads PG `festina_composite_stats` (:5626-5685); the other 6 read `data/<domain>/rolling_ic.jsonl` (:5702) → `not_tracked` (:5704) because no writer exists. The `ScoreboardSubscriber` JSONL mirror **creates those sidecars**, flipping all 6 to live with zero portal code change. **Do not double-write equities** — it stays served by `festina_composite_stats`. (Phase-1b optional: add a PG branch that reads `model_performance_series` directly so the portal no longer depends on the JSONL sidecar at all.)

---

## 3. METRICS — concrete set per domain-type + CI method

| Domain class | Domains | Native metric | Secondary | Notes |
|---|---|---|---|---|
| **Cross-sectional ranker** | equities | **Spearman Rank IC** (composite vs forward excess return vs SPY), **IR** = mean_ic/ic_stdev | hit-rate | `metric_kind='rank_ic'`. Forward-return horizon = operative `horizon_bucket` (90d), NOT the 252d that matures ~2027 (portal_routes.py:5659-5675). |
| **Binary contract** | NFL, MLB, NHL, economics | **Brier**, **log-loss**, **ECE/calibration-MAE**, hit-rate | reliability diagram | `metric_kind='brier'`. Dedup both sides of a binary event by `event_ticker` (correlated-bet trap) before scoring. |
| **Scalar-bracket binary** | crypto, weather | Brier + log-loss + ECE | edge-vs-market | Treat a bracket family as **one exposure unit**; adjacent brackets are negatively correlated — don't score each as i.i.d. |
| **All** (P1-4 overlay) | every domain | **edge-vs-market-price-at-entry** (`100·predicted_prob − market_price_cents`), **realized-return-after-costs** (`realized_pnl_cents/entry`), bucketed by **`horizon_bucket`** | — | edge concept reused from monitoring/opportunities/base.py but joined to outcome (net-new join). After-costs subtracts venue CostModel — never trust gross. |

**CI method:** non-parametric bootstrap (resample settled predictions within the window, `np.percentile` at 2.5/97.5). Reuse `bootstrap_brier` (nfl/calibration_benchmark.py:152) for binary; resample-tickers-per-run bootstrap of `composite_rank_ic` for equities. Make `bootstrap_n` and seed config-driven (document the seed; default n=1000). Report CI alongside every headline metric so "got smarter" is falsifiable (a new model's IC CI must clear the incumbent's).

`side_known=False` settlements: count toward Brier/calibration/return (they carry valid `predicted_prob`+`outcome`+`pnl`) but **exclude from directional-skill** attribution.

---

## 4. BUILD ORDER

### First shippable slice → **NFL, end-to-end, one real number**

Why NFL: (1) binary domain → Brier/calibration are immediately meaningful (no 90d forward-return maturation lag that delays equities to ~2027); (2) the bootstrap-CI + reliability machinery **already exists NFL-namespaced** (`domains/nfl/calibration_benchmark.py:152`), so the first PR mostly *promotes and wires* proven code; (3) NFL has real settlement volume through the bus; (4) it exercises the full spine — mint `prediction_id`, stamp `model_id`, enrich event, ledger write+join, series compute, JSONL sidecar, portal flips `not_tracked`→live. Equities is the *worst* first slice (offline forward-return, matures 2027, already served).

### PR sequence (3–5 PRs)

1. **PR-1 — Ledger substrate + provenance mint.** Migration 039 (both tables); `AlphaEventLedger` class (`record_prediction`/`mark_settled`, two-phase, dedup-keyed); mint `prediction_id`+`feature_set_id`; stamp `model_id`/`model_version`/`feature_set_id`/`regime_id` onto `Signal.metadata`. Enrich `SettlementEvent` + mirror both serialize/deserialize in PgEventBus. **NFL-only** wiring of `record_prediction` in the signal path. No scoreboard yet. *Ships: ledger rows accruing for NFL.*

2. **PR-2 — ScoreboardSubscriber + portal flip for NFL.** Promote `calibration_benchmark` helpers to shared `monitoring/metrics.py` (add `log_loss`, configurable bootstrap); `ScoreboardSubscriber` wired at factory:97; compute Brier/log-loss/ECE/edge/after-costs + bootstrap CI; persist `model_performance_series` + `data/nfl/rolling_ic.jsonl`. *Ships: portal NFL panel goes from `not_tracked` to a live number with CI — the first REAL scoreboard datapoint.*

3. **PR-3 — Fan out to the other 5 binary domains** (MLB, NHL, economics, crypto, weather): per-domain `record_prediction` stamping + `horizon_bucket` + scalar-bracket dedup (crypto/weather one-exposure-unit). All 6 JSONL sidecars written; 6/7 portal domains live. Equities left as-is (festina_composite_stats).

4. **PR-4 — Equities into the unified series + P0.5 challenger-registration.** Resolve the per-challenger gap (§5): register challengers in `model_registry` so `model_id`/`version` exist as FK targets; key equities IC by `model_id` instead of `config_hash`. Optionally add the PG read branch to the portal (`model_performance_series`).

5. **PR-5 — P1-5 decay gate consumer.** New gate in `trading/festina/` (next to dormancy-check) that reads `model_performance_series.rank_ic` (or domain headline) and trips/HOLDs on the ADR-002 rule (rolling Rank IC < 0.08 for 2 quarters). Replaces today's display-only `ADR_002_TRIGGER=0.08` (portal_routes.py:5620). Plus author `docs/adr/021-measurement-first-flywheel.md` (currently uncommitted/absent).

---

## 5. RISKS / OPEN DECISIONS

- **Is 99%-paper outcome enough to start? YES.** Paper settlements carry valid `predicted_prob`+`outcome`+`realized_pnl` and flow through the same bus. Start the series on paper now; P1-3 (execution-faithful, fills/slippage-aware) is a later increment. Decision: tag `is_backtest`/paper-vs-live on the ledger row so we can *partition* later without rebuilding; the production scoreboard counts paper as the baseline series, and live (when ADR-020 routes) becomes a labeled overlay. **Decisive: do not block the keystone on live capital.**

- **Equities challenger-registration gap (P0.5) blocks per-challenger tracking.** Today equities predictions persist by `config_hash` (festina_runs, migration 004:32), not `model_id`; challengers (tournament_registry.py:102) aren't in `model_registry`, so per-(model,version) IC has no FK target. **Decision:** sequence this as PR-4, *after* the binary-domain slice proves the spine — binary domains already have real `model_id`s and don't need P0.5, so the scoreboard ships a real number (NFL, PR-2) long before the equities challenger work lands. Interim: equities rows carry `model_dir` + `challenger_name` even before formal registry registration, so no data is lost.

- **Where regime labels come from.** Three tiers, decided: (1) **now** — `LiveTrader._get_regime_state()` (live_trader.py:3353, 0=bear/1=neutral/2=bull) stamped onto `Signal.metadata` at predict time and carried to the ledger; (2) the calendar-coarse `positions/regime.py:81` (`session:dayclass`) is insufficient alone ("regime-aware" needs vol/macro state); (3) **mint a richer `regime_id`** (vol-bucket × macro-state) in PR-3+ as a deterministic function — keep it a *stamped string* on the ledger so regime-conditioned slices are a plain `GROUP BY regime_id`, never a retro-join.

- **Replay double-count (highest-severity gotcha).** PgEventBus replays 24h on every restart + NOTIFY-fans cross-process. Every accumulating consumer (ledger `mark_settled`, `ScoreboardSubscriber`) **must** dedup on `(contract_id, settled_at)` via the `PerModelTracker._settlement_key` pattern (model_tracker.py:84-105) — this is the exact bug behind the prior 11× economics duplication. UNIQUE constraints on both tables are the DB-level backstop.

- **Gross vs net P&L.** `realized_pnl_cents` on the event is GROSS; the crypto +78% incident was zero-fee accounting. `cost_cents` must come from the venue CostModel/TCA at join time; `realized_return_after_costs` uses net.

- **IC-scope non-comparability.** Equities Rank IC (cross-sectional, cohort) and binary Brier (per-contract) are not the same number — the `metric_kind` column labels which is authoritative per domain; never average them into one "score."

- **Backtest pollution.** walk_forward_live.py:1114 publishes through the same bus — gate the ledger writer on `is_backtest`/producer_id so synthetic settlements never enter the production scoreboard.

- **ADR doc missing.** `docs/adr/021-measurement-first-flywheel.md` is not on disk — author it in PR-5 alongside the decay gate.