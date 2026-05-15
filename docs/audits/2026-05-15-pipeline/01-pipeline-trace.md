# 01 — Pipeline trace

A single signal walks through 9 stages. Each arrow is marked **W**ired · **S**tub · **B**roken · **M**issing. Cites the file:line where the wire is closed (or where it should be).

## End-to-end shape

```mermaid
flowchart LR
  classDef wired fill:#1b5e20,stroke:#fff,color:#fff
  classDef stub  fill:#e65100,stroke:#fff,color:#fff
  classDef miss  fill:#b71c1c,stroke:#fff,color:#fff

  F[1. Fetchers<br/>domains/*/data/*_fetcher.py]:::wired -->|W| S[2. Stores<br/>EquityDataStore<br/>CryptoDataStore<br/>+ .last_check sidecar]:::wired
  S -->|W| E[3. Extractors<br/>EquitiesFeatureExtractor<br/>CryptoFeatureExtractor<br/>...]:::wired
  E -->|W| T[4. Trainers<br/>EquitiesModelTrainer<br/>CryptoModelTrainer<br/>...]:::wired
  T -->|W| R[5. Registry<br/>models/registry.json<br/>or PG model_registry]:::wired
  R -->|W| M[6. PredictionModel.predict<br/>domain/model.py]:::wired

  M -->|W eq only| FG[7a. Festina<br/>ConvictionComposite<br/>ConvictionAllocator<br/>plan_orders]:::wired
  M -->|W| PT[7b. Paper traders<br/>LiveTrader]:::wired
  M -->|W eq only| TQ[7c. EquityTournament<br/>research/tournament.py]:::wired

  FG -->|W| TE[8. TradeExecutor<br/>+ 7 MarketClients]:::wired
  PT -->|W| TE
  TE -->|W| SB[9. SettlementBus<br/>+ PgEventBus]:::wired
  SB -->|W since #71| AT[10. AuditTrail<br/>9 event types]:::wired

  SB -->|W eq settlements| AR[11. AnomalyToTicketSubscriber<br/>→ ResearchQueue]:::wired
  AR -->|W eq only| TQ
  TQ -->|W gate| AP[12. AutoPromoteDecision<br/>DSR≥0.6 streak≥4 IC+0.02]:::wired

  AT -->|W| DB[13. Dashboard<br/>sibyl.oldham.io:8271]:::wired
  SB -->|S non-chat fills| DB
  AR -->|W| OC[14. OpenClaw<br/>ChatActions PG queue<br/>+ Telegram]:::wired

  AT -->|W routines| CR[15. Claude routines<br/>23 cron jobs]:::wired
  CR -->|W| TQ
```

Legend:
- **Green (W)** = code path read; tests cover; no doc drift.
- **Orange (S)** = wired in one direction but not the other (read or write path missing).
- **Red (M/B)** = missing or broken; needs Phase B.

## Per-arrow detail

### Stage 1 → 2: fetchers → stores

| Domain | Fetcher entry | Store sink | `.last_check` sidecar | Status |
|---|---|---|---|---|
| equities | `domains/equities/ingestion.py:EquityIngestion.ingest` (45+ sources) | `domains/equities/data/store.py:EquityDataStore` | Yes — PR #82 + #84 extended to 11 sparse sources | **W** |
| crypto | `domains/crypto/data/fetcher.py:CryptoDataFetcher.fetch_klines` + 11 sibling fetchers | `domains/crypto/data/store.py:CryptoDataStore` | Yes via PR #84 | **W** |
| weather | `domains/weather/data/{openmeteo,nws,gem,ecmwf,hrrr,metar}_fetcher.py` | filesystem cache per-city-date | partial (PR #84 covers system canary) | **W** |
| economics | `domains/economics/data/{consensus,fed_statement,fedwatch,nowcast}_fetcher.py` | parquet via store helpers | Yes | **W** |
| nfl | `domains/nfl/ingestion/ingest_*.R` (7 R scripts) + `scores_ingest.py` + `odds_ingest.py` | PostgreSQL via R-DBI (idempotent delete-season-then-insert) | n/a (PG-native) | **W** |
| mlb | `domains/mlb/data/{fetcher,statcast,ingestion}.py` | PG `mlb_games` + Statcast parquet | n/a | **W** |
| nhl | `domains/nhl/data/*.py` | PG `nhl_games` + `nhl_standings` | n/a | **W** |

### Stage 3: extractors (per-domain)

| Domain | Class | LOC | `feature_names()` line | Heuristic feature count* |
|---|---|---|---|---|
| equities | `EquitiesFeatureExtractor` | 3,873 | 791 | ~123 unique feature-like keys (subextractors push the total to 479 per CLAUDE.md) |
| crypto | `CryptoFeatureExtractor` | 2,889 | 484 | ~112 (53 in production v16b after PR #72 NaN sweep) |
| weather | `WeatherFeatureExtractor` | 517 | n/a — feature dict built inline in `extract()` | per CLAUDE.md "42 features, 31 ensemble members" |
| economics | `EconomicsFeatureExtractor` | 1,097 | 142 | ~75 |
| mlb | `MLBFeatureExtractor` | 300 | 219 | "~151 via 12 sub-extractors" per CLAUDE.md |
| nhl | `NHLFeatureExtractor` | 265 | 190 | "~80+ via 7 sub-extractors" per CLAUDE.md |
| nfl | `NFLFeatureExtractor` | 218 | n/a — orchestrator delegates to 7 sub-extractor modules in `features/` | "418 features" per `models/registry.json` (v3) |

*Heuristic count from `snapshots/feature_counts_actual.txt` is a regex match on `'name'` literals in the same file. True counts require importing the class and calling `feature_names()`, which needs the domain's deps (xgboost, pandas, sklearn) installed in the audit container.

### Stage 4: trainer → registry

| Domain | Trainer | Output dir convention | Retrain trigger | Status |
|---|---|---|---|---|
| equities | `domains/equities/trainer.py:EquitiesModelTrainer` | `models/equities_v{N}` | `deploy/systemd/sibyl-autopilot-retrain.timer` (Sun 02:00 UTC) + `deploy/systemd-user/sibyl-retrain-dl-experts-equities.timer` | **W** |
| crypto | `domains/crypto/trainer.py:CryptoModelTrainer` | `models/crypto_v{N}` | autopilot retrain + `feature_autopilot.timer` (NaN sweeps) | **W** |
| weather | `domains/weather/trainer.py` + `bias_trainer.py` | `models/weather_v{N}` | autopilot retrain | **W** |
| economics | `domains/economics/bayesian/` (Stan) | `models/economics_bayesian_v{N}` | autopilot retrain | **W** |
| nfl | `domains/nfl/trainer.py` | `models/nfl_v{N}` | autopilot retrain | **W** |
| mlb | `domains/mlb/trainer.py:MLBModelTrainer` | `models/mlb_v{N}` | autopilot retrain | **W** |
| nhl | `domains/nhl/trainer.py:NHLModelTrainer` | `models/nhl_v{N}` | autopilot retrain | **W** |

Registry source: `SIBYL_REGISTRY_BACKEND=pg` → PG `model_registry` (default `json` → `models/registry.json`). `04-model-training.md` carries the per-model current state.

### Stage 5: model.predict → strategy

`PredictionModel.predict(contract_id, **context) → float` per-domain. Routed by `ContractParser.can_handle()` in `domains/registry.py`. `cli/factory.py:create_domain_plugin()` instantiates `{domain}DomainPlugin` per CLI invocation.

### Stage 6: strategy → executor

| Strategy | Class | Domain | Status |
|---|---|---|---|
| Equities Festina | `trading/festina/runner.py:run_pipeline` → `executor.py:plan_orders` | equities | **W** |
| Paper trader (all domains) | `execution/live_trader.py:LiveTrader.run` cycles signals → `submit_signal` | all | **W** |
| Cross-exchange arb | `trading/cross_exchange_arb.py` + `execution/arb_orchestrator.py` | crypto+kalshi | **W** |
| Copy trader | `crypto/copy_trade_executor.py` + `execution/copy_trade_executor.py` | crypto | **W** |
| Market makers (HMM/Avellaneda-Stoikov) | `execution/hawkes_mm.py`, OCaml `market_maker.ml` | crypto / equities options | **W** |

### Stage 7: settlement → bus → audit_trail → flywheel

```mermaid
flowchart LR
  TE[TradeExecutor.on_fill<br/>execution/trade_executor.py] -->|W| SB[SettlementBus.publish<br/>learning/settlement_bus.py:140]
  SB -->|W| PG[PgEventBus.publish<br/>learning/pg_event_bus.py:143]
  PG -->|W via #71| EV[sibyl_events table<br/>AFTER INSERT trigger]
  EV -->|W LISTEN/NOTIFY| LST[PgEventBus._PgListener]
  LST -->|W| AT[anomaly_to_ticket<br/>learning/anomaly_to_ticket.py]
  AT -->|W| RQ[ResearchQueue.enqueue<br/>research/queue.py:97]
  RQ -->|W eq only| TQ[EquityTournament.record_round<br/>research/tournament.py]
  TQ -->|W gate| AP[AutoPromoteDecision<br/>DSR/streak/IC]
  AP -->|W| RG[Model registry shadow]
  SB -->|W AuditTrail.write_settlement_event| AUD[data/audit/trading_audit.jsonl]
  AUD -->|W rotation| AR[sibyl-audit-rotate.timer]
```

All arrows here are wired. Verified:
- `learning/settlement_bus.py:140` → publishes to local subscribers then `_persist_queue()` writes to JSONL.
- `learning/pg_event_bus.py:143` → local publish first, then PG persist (line-noted as "at-least-once").
- `learning/anomaly_to_ticket.py` → PgEventBus subscriber per `KEY_CLASSES.md`.
- `risk/kill_switch.py:600` → `_persist_trip` writes to `sibyl_events` (PR #71).
- `monitoring/decision_support.py:191-252` → reads `sibyl_events` `kill_switch/trip` rows (PR #89/#92/#93 closed halt-panel split-brain).
- `monitoring/audit_trail.py` → all 9 event types defined: SIGNAL (133) · RISK_CHECK (157, 284) · ORDER_SENT (175) · ORDER_FILL (199) · ORDER_REJECTED (217) · SETTLEMENT (238) · KILL_SWITCH (282) · OPERATOR_OVERRIDE (318) · MARKET_SNAPSHOT (337).
- `risk/risk_manager.py` → `event_bus` + `audit_trail` + `domain` threaded through to `KillSwitch` (PR #73).

**CLAUDE.md doc drift.** "Production hardening" line says "only KILL_SWITCH/RISK_CHECK/OPERATOR_OVERRIDE actively wired as of 2026-05-13; remaining 6 are placeholder writers per audit R-P1-3" — PRs #71/#73/#78 (and #84/#85/#89/#92/#93) have since wired more. Update the doc on next sync.

### Stage 8: flywheel inflow & outflow

```
SettlementEvent.realized_pnl_cents < -1000 cents (loss > $10)
  → AnomalyToTicketSubscriber.on_settlement()
  → route_anomaly("settlement", payload) → AUDIT ticket
  → ResearchQueue.enqueue(kind='AUDIT', priority, payload, dedup_key)
  → 24h dedup × 50/day cap (in-memory)

Settlement-backed read:
  routine 07-research-audit.sh → claude --print drains 1 AUDIT ticket/night
  routine 09-research-tournament.sh → claude --print drains TOURNAMENT_RUN/Sat
  → EquityTournament.record_round → leaderboard.json
  → AutoPromoteDecision.auto_promote_eligible() (DSR ≥ 0.6, streak ≥ 4, IC > base+0.02)
  → Telegram announce + 24h rollback via DEPRECATE chat_action
  → Updates models/registry.json → next LiveTrader cycle reads new shadow
```

**Where the loop is open vs closed:**
- **Closed for equities** end-to-end: paper-soak fills → settlement → audit ticket → tournament round → shadow promotion → next-cycle read.
- **Open for crypto**: `seed_crypto_tournament_baseline.py` registers 1 baseline; the 5 differentiated challengers planned 2026-05-10 require per-challenger inference (open thread).
- **Open for sports/macro/weather**: no `XxxTournament` class. Anomaly tickets land in `ResearchQueue` but are drained by general routines rather than a domain-typed tournament runner. Auto-promotion is therefore a no-op for those domains. **Phase B item.**

### Stage 9: dashboard reads everything

`monitoring/ops_dashboard.py` + `monitoring/portal_routes.py` aggregate:
- Paper-state JSON files (`monitoring/paper_state_db.py` schema)
- PG `sibyl_events` (halts panel + ws/live backfill)
- `models/registry.json` (hover-card + shadow soak)
- `research_queue` (tickets in flight)
- `lessons` table (chatops card)
- `data/audit/trading_audit.jsonl` (Audit page)
- `data/festina_runs/*.json` (Festina page)
- IPC tmpfs files at `/tmp/sibyl-dx/` (heartbeat + Greeks)

See `08-dashboard.md` for the panel-by-panel mapping.

## Cycle time per pipeline pass

| Stage | Latency | Source |
|---|---|---|
| 1·Data ingest (equities, weekly) | ~30 min for full universe | `sibyl-ingest-etfs.timer` + per-source FMP/Polygon rate-limits |
| 2·Feature extraction (per-ticker, on-demand) | <100ms p50 in `EquitiesFeatureExtractor.extract` | benchmark not in snapshots; tests/unit/domains/equities |
| 3·Train (equities weekly retrain) | 45-90 min | `sibyl-autopilot-retrain.timer` budget = 6h |
| 4·Decide (Festina weekly) | 1–2 min for ~50-name universe | `sibyl-festina-run.timer` |
| 5·Execute | <1s per fill | `LiveTrader._on_fill` |
| 6·Settle → ticket | <500ms (in-process publish) | `anomaly_router` is pure-Python dispatch |
| 7·Tournament round | depends on `claude --print` call | routine 09, ~3-5 min per round |
| 8·Auto-promote | <500ms decision; 24h rollback window | `tournament.is_auto_promotable` |

End-to-end paper-cycle from data-fetch → shadow-promotion: **1 week** (gated by the weekly Festina run + the 4-week paper-soak before live-promotion per ADR-004 §7).
