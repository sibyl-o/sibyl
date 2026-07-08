# Session Handoff — 2026-05-10 (crypto trader unblock + tournament substrate)

## Context

Started as a "comprehensive view of crypto trading + creative plan" question. Cascaded through 4 layers of architectural gap discovery; ended with the paper-crypto trader unblocked end-to-end (had been 100%-gated for 18+ hours pre-session, equity bleeding -5.8%) and the per-challenger tournament substrate ready for use.

Three-pillar plan was scoped Pillar 1 (data wiring) → Pillar 2 (tournament substrate) → Pillar 3 (dormant strategies). Pillar 1 closed end-to-end. Pillar 2 substrate ready, blocked on per-challenger inference (next-session work). Pillar 3 not started.

9 commits on `docs/v7-validation-status` from this session. All live on gmk.

## What shipped — by workstream

### The cascade (5 commits, each unmasking the next layer)

- **`ee5187de`** — Pillar 1.2 wiring. `CryptoDomainPlugin.get_prediction_context()` populated `prices`/`funding`/`OI`/`IV`/`macro`/`fear_greed`/`options` but never `coinmetrics_data` / `exchange_flow_data` / `defi_data` / `onchain_data`. Model already passed these from context (model.py:1024-1027) — they were always `None`. Added 4 cache-backed getters (`get_coinmetrics`, `get_exchange_flow`, `get_defi_data`, `get_onchain`) to `CryptoPriceService`; populated 4 new ctx keys in plugin. NaN: 138/214 → 130/214 (+8 features unblocked).
- **`84d8068f`** — `PredictionQualityGate` scope fix. Was scoring `feature_nan_ratio` over the full 214-feature extractor output, but `crypto_v16b` consumes only 53 of them. Untrained DL stacker / sparse KOL/MEV / vol-surface fits / missing LLM keys are designed-NaN for the production config. Added `_features_used` to model result dict (subset XGBoost actually consumed); QG prefers it when present. Mirrors the existing `expert_failures_unexpected` precedent. NaN: 130/214 → **20/53** (correct denominator).
- **`fd20a5f1`** — One-shot diagnostic: when `_predict_ml` encounters NaN in the model's used feature vector, log the offending feature names once per process lifetime. Surfaced the actual 20 missing features for triage.
- **`19fc7cc6`** — **The real bug**. Plugin called `price_service.get_prices(asset)` with default `lookback_bars=100`. At `interval="1h"` that's only ~4 days — insufficient for any feature requiring more than 100 bars (`ret_14d` needs 336, `vol_30d` needs 720, `ret_90d` needs 2160). Pre-2026-05-04 the codebase was 1d-only and 100 days was fine; the 1h migration silently broke it. Fix: pass `lookback_bars=2500`. Other callers (factory, price_feed) explicitly pass `lookback_bars=1` for spot checks; only the plugin used the default. NaN: 20/53 → **1/53**.
- **`cce4442d`** — On-chain features used `self._bars(N)` (interval-scaled) for blockchain.info parquets, but those are daily-frequency regardless of the extractor's interval. At interval=1h, `self._bars(30)` = 720 — larger than the ~438-row daily hash_rate history → permanent NaN. Used literal day counts. NaN: 1/53 → **0/53**.

**Trader resumed** mid-session: cycle 1 post-deploy generated 1 signal, 1 fill, 1 position open. Equity bleed (-5.8% over the prior 18h) stopped.

### Tournament substrate (Pillar 2 prep)

- **`4c1e91b4`** — Per-challenger `model_id` filter for `score_round_for_binary_challenger`. End-to-end chain wired:
  - `crypto/model.py` adds `"model_id": Path(model_dir).name` (e.g. `"crypto_v16b"`) to result dict
  - `directional._build_signal_metadata` copies `out["model_id"]` into the meta dict
  - `Signal.metadata["model_id"]` flows into `_signal_snapshot` → decision row
  - `_build_outcome_row` propagates to outcome row
  - `score_round_for_binary_challenger` gains optional `model_id_filter` param; when set, only rows matching `row["model_id"]` count
  - `_make_binary_scorer` adapter reads `model_id_filter` from TOURNAMENT_RUN payload, defaulting to None
  - Backwards-compat: `model_id_filter=None` reproduces legacy domain-only scoring exactly. All 8 existing scorer tests still pass.
  - 5 new tests cover the chain (recorder + scorer + filter strictness + legacy compat)
- **`5034594a`** — `scripts/seed_crypto_tournament_baseline.py`. Registers ONE canonical baseline (`crypto_v16b_baseline`) instead of 6 differentiated v17 variants. **Honest closure** — registering 6 variants without per-challenger inference would create 6 identical leaderboard entries (theater, not signal). The baseline validates the model_id chain end-to-end against the actual production model once outcomes accumulate. Idempotent: ValueError on duplicate name is caught and logged. Seeded on gmk; tournament state file shows `crypto_v16b_baseline` registered with active=1.

### Other this-session artifacts

- **`2f4480d1`** — Per-domain rollup in `/api/data-freshness`. Originally task #4 was scoped "hard-fail any parquet >24h" — rejected as actively worse than the existing 2-cycle Telegram alert (would cause systemd restart loops). Existing freshness machinery already has 28+ sources tracked, per-source thresholds, cadence labels, 2-cycle gate, 6h alert cooldown. The actual gap was domain-level visibility — added `by_domain: {crypto: {stale, warn, total}, equities: {...}, system: {...}}` so a "4 crypto stale" state isn't buried in a 28-source flat list (the 2026-04 incident pattern). 2 new tests.
- **`03e65baf`** — `EtherscanFetcher` scaffolding. Free-tier alternative to CryptoQuant (paywall-locked at free tier). Snapshots ETH balances of known-exchange hot wallets (Binance/Coinbase/Kraken) via Etherscan's free REST API (5 req/s, 100K req/day with key). Each `fetch_all` returns one `ExchangeFlowPoint` per wallet; downstream rolling-window code derives netflow signals from diffs. **Not yet wired to ingest schedule** per evidence-first policy — stand up CryptoTournament IC evidence that on-chain flow features add edge before paying ingest cost. 10 tests.
- **`research/categories/crypto.json`** — 10 proposed-status HYPOTHESIS entries: Brier decomposition by confidence bucket, validator-outcome SLA audit, regime-conditional Brier, feature drift PSI, Venn-Abers shadow recalibration, funding-rate momentum overlay, IV-RV skew as standalone signal, Etherscan whale flow as feature, microstructure imbalance as exit signal, FOMC regime gating.

## Verification end-to-end

| Check | Result |
|---|---|
| Plugin context wires 4 new keys | ✅ `test_passes_supplementary_data_to_context` regression-guards |
| QG scores `_features_used` when present | ✅ 3 new tests; backwards-compat preserved |
| NaN dropped 138 → 0 on gmk | ✅ trader resumed, signals=1 fills=1 cycle 1 post-deploy |
| Lookback covers ret_90d at 1h | ✅ `lookback_bars=2500` covers 104+ days at 1h |
| Tournament model_id chain end-to-end | ✅ 5 new tests; seed script registers baseline successfully on gmk |
| Per-domain freshness rollup | ✅ 2 new tests; backwards-compat preserved |
| Etherscan fetcher | ✅ 10 tests; substrate ready, not wired to ingest |

## Operational gotchas surfaced

1. **Trust-but-verify**: the original Explore-agent audit reported "47-day stale parquets frozen at 2026-03-22" based on inspecting **local Mac `data/`** — production gmk was healthy the whole time. Always SSH to gmk for production state checks. *Lesson: Explore-agents that don't ssh report what they can see locally; for production-state questions, prompt them to SSH or do it yourself.*
2. **The real bug was a stale default, not a data wiring or gate threshold issue**. The QG fix (`_features_used`) and Pillar 1.2 wiring were both correct architectural improvements — but neither was the load-bearing piece. The single-line `lookback_bars=2500` bump was. Cascade-fix discipline: when each fix unmasks the next layer, name what's NaN before assuming data sources are missing.
3. **`get_prices()` default `lookback_bars=100`** is interval-blind. Should probably be interval-aware, but the safer immediate fix was an explicit override at the plugin call site.
4. **Tournament substrate has 3 layers**: per-challenger inference (training v17_macro that produces predictions different from v17_full) + scorer name filter + paper trader tagging predictions with model_id. This session shipped layers 2+3; layer 1 (inference) is the remaining work for Pillar 2.2.
5. **gmk's `models/registry.json` is auto-modified** by the auto-promotion routine — git operations (especially pulls) need to stash + checkout-theirs to avoid conflicts. Hook blocks `git add models/registry.json` on shared infra; that's correct behavior.
6. **Branch state can shift mid-session** when the user is doing parallel git work. End-of-session: my work landed on `docs/v7-validation-status` (origin), but the local Mac checkout migrated to `docs/adr-005-autonomous-learning` between operations. Verify branch with `git branch --show-current` before any commit.

## Open issues for next session

1. **Per-challenger inference** — train v17 variants (v17_macro / v17_onchain / v17_micro / v17_full / v17_full_vennabers) that produce distinct prediction streams. Required to register the remaining 5 differentiated challengers from the original plan; substrate is fully ready (model_id flows end-to-end, scorer filters by name, baseline challenger validates the chain). This is THE keystone for Pillar 2.
2. **EtherscanFetcher integration** — wire into ingest schedule when CryptoTournament IC evidence shows on-chain flow features add edge. Class + tests are ready; just needs store hooks + systemd timer.
3. **Hash-rate / mempool features** — only `hash_rate_change_30d` was previously in v16b. The on-chain bar-vs-day fix (cce4442d) unblocked it; future v17+ models could include `mempool_size_zscore_7d` and `tx_count_change_7d` which the extractor now produces correctly.
4. **Pillar 3 (dormant strategies)** — MarketMaker, MeanReversion, CrossExchangeArb all have implementation in `src/sibyl/trading/` but are disabled in `configs/paper_crypto.toml`. Activation tier-by-tier per the original plan once directional baseline shows P&L > microstructure cost.
5. **Stale catalogue tests** — `tests/unit/domains/crypto/test_phase1_data_foundation.py::test_metrics_catalogue` asserts `NVTAdj in COINMETRICS_METRICS` but the metric was removed in the 2026-05-09 free-tier audit. Two other macro-series tests have similar drift. None block CI; cosmetic to fix.

## Stats (post-session)

- 914 src files (+1: etherscan_fetcher.py)
- 9 commits shipped to gmk
- 0 NaN features in v16b's used set (down from 130/214 = 64%)
- 1 challenger registered in CryptoTournament (`crypto_v16b_baseline`)
- 10 new HYPOTHESIS entries in `research/categories/crypto.json`
- NaN trajectory: 138 → 130 → 20 → 1 → 0 across 5 commits

## Key files changed this session

| File | Change |
|---|---|
| `src/sibyl/domains/crypto/plugin.py` | get_prediction_context populates 4 new ctx keys; lookback_bars=2500 |
| `src/sibyl/domains/crypto/data/price_service.py` | 4 new cache-backed getters + preload warming |
| `src/sibyl/domains/crypto/model.py` | adds `model_id` + `_features_used` to predict_full result; one-shot NaN diagnostic |
| `src/sibyl/domains/crypto/features/extractor.py` | _onchain_features uses literal day counts (not interval-scaled bars) |
| `src/sibyl/domains/crypto/data/etherscan_fetcher.py` | NEW — free-tier ETH exchange-wallet fetcher |
| `src/sibyl/risk/prediction_quality_gate.py` | prefers `_features_used` over `_features` for nan-ratio scoring |
| `src/sibyl/trading/directional.py` | `_build_signal_metadata` copies `model_id` from prediction |
| `src/sibyl/trading/validator_outcome_ledger.py` | `_signal_snapshot` captures `model_id`; `_build_outcome_row` propagates it |
| `src/sibyl/research/tournament.py` | `score_round_for_binary_challenger` gains `model_id_filter` param |
| `src/sibyl/research/tournament_registry.py` | `_make_binary_scorer` adapter wires payload → filter |
| `src/sibyl/monitoring/ops_dashboard.py` | per-domain rollup in `/api/data-freshness` |
| `scripts/seed_crypto_tournament_baseline.py` | NEW — registers `crypto_v16b_baseline` |
| `research/categories/crypto.json` | NEW — 10 proposed-status HYPOTHESIS entries |
| `tests/unit/domains/crypto/test_plugin.py` | +1 test for new ctx keys |
| `tests/unit/risk/test_prediction_quality_gate.py` | +3 tests for `_features_used` preference |
| `tests/unit/trading/test_validator_outcome_ledger.py` | +2 tests for `model_id` capture |
| `tests/unit/research/test_tournament_crypto_scorer.py` | +3 tests for `model_id_filter` |
| `tests/unit/monitoring/test_ops_dashboard.py` | +2 tests for per-domain rollup |
| `tests/unit/domains/crypto/data/test_etherscan_fetcher.py` | NEW — 10 tests |

## Plan file

`~/.claude/plans/to-what-extent-have-atomic-donut.md` — 3-pillar plan with mid-execution status updates. Pillar 1 fully closed; Pillar 2 substrate-ready but blocked on per-challenger inference; Pillar 3 (activate dormant strategies) not started. Approved via Ultraplan handoff workflow.
