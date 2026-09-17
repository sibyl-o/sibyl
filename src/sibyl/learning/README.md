# Online Learning

Settlement-driven online learning system: calibration tracking, drift detection, ensemble combination, refit triggers, conformal prediction, and feature selection. All online components subscribe to the `SettlementBus` for real-time model updates.

Settlement retries invoke subscriber callbacks outside the bus state lock. One
drainer owns a retry batch; concurrent publishers can proceed, and persistence
retains claimed deliveries until their callbacks finish. A local bus can opt into
targeted startup recovery with `subscribe(consumer, subscriber_id="stable:key")`
and `replay_pending()` after registration. IDs must identify the same logical
consumer across restarts; duplicate IDs are rejected. Registration never invokes
a callback, and replay never broadcasts a failed delivery to siblings.
Version-1 automatic recovery validates scalar types, finite probabilities in
`[0, 1]`, integer money, and timezone-aware timestamps before any callback.
Optional absent/null fields remain compatible; quantity keeps its existing
invalid-to-null sanitizer. Legacy inspection keeps the prior decoding behavior,
including naive timestamps, but never delivers or acknowledges those rows.
An exact empty side is valid only with explicit `side_known=False`, matching
LiveTrader's unclassified-side settlements: counting consumers still receive
them, while probability consumers use the unknown-side marker to skip updates.

Every snapshot retains unclaimed rows, including anonymous legacy, malformed,
unknown-version, and missing-subscriber records. `replay_events()` is
nondestructive inspection only; it does not acknowledge delivery. Legacy rows
require manual recovery because a class name cannot prove subscriber identity.
An unreadable startup file disables replacement; inspect `stats()` fields
`unclaimed_pending`, `persistence_failures`, and `persistence_read_failed`.

This legacy SettlementBus retry API is separate from the durable factory path
described below. One legacy bus owns each persistence file. Writes are best-effort
without fsync; active queue overflow and retry exhaustion still discard deliveries with logs. A crash after
a callback side effect can repeat delivery, so consumers need idempotency. This
does not provide exactly-once or crash-durable delivery.

## Architecture

```
                          SettlementBus
                         (pub/sub hub)
                              │
          ┌──────────┬────────┼────────┬──────────┬──────────┐
          ▼          ▼        ▼        ▼          ▼          ▼
  ┌──────────┐ ┌──────────┐ ┌────┐ ┌──────┐ ┌─────────┐ ┌────────┐
  │Bayesian  │ │Calibration│ │Per │ │Refit │ │Thompson │ │Adaptive│
  │Calib.    │ │Drift     │ │Model│ │Trig. │ │Strategy │ │Conformal│
  │Tracker   │ │Detector  │ │Track│ │(3x)  │ │Selector │ │Predictor│
  └────┬─────┘ └────┬─────┘ └──┬─┘ └──┬───┘ └────┬────┘ └────┬───┘
       │             │          │      │          │           │
       ▼             ▼          ▼      ▼          ▼           ▼
  adjusted_prob  DriftGate  per-domain  RefitRec  strategy    online
  (posterior     (Layer 6   Brier/acc   ommendation selection  alpha
   mean)         scaling)   P&L stats              per arm   adjustment
```

```
                    OFFLINE / TRAINING PIPELINE
  ┌───────────────────────────────────────────────────────┐
  │                                                       │
  │  Training Data ──▶ BorutaSHAPSelector ──▶ pruned features
  │       │                                               │
  │       ▼                                               │
  │  XGBoost/LGB/CB ──▶ BaseLearner (unified wrapper)    │
  │       │                                               │
  │       ▼                                               │
  │  Val predictions ──▶ BetaCalibrator (3-param fit)     │
  │       │            ──▶ VennAbersCalibrator (PAVA)     │
  │       │            ──▶ SplitConformalPredictor         │
  │       │            ──▶ PCADriftDetector.fit()          │
  │       │            ──▶ AutoencoderDriftDetector.fit()  │
  │       │            ──▶ HMMRegimeDetector.fit()         │
  │       ▼                                               │
  │  Expert probs ──▶ DirichletStacker.fit() / CatBoostMetaStacker.fit()
  │       │                                               │
  │       ▼                                               │
  │  Meta-features ──▶ MetaLabeler.fit()                  │
  │                                                       │
  └───────────────────────────────────────────────────────┘
```

## Settlement Bus

Lightweight pub/sub for settlement outcomes. Subscribers implement the `SettlementSubscriber` protocol (`on_settlement(event)` method). The bus isolates exceptions so one subscriber crashing does not block others.

| Field | Type | Description |
|-------|------|-------------|
| `contract_id` | str | Settled contract |
| `predicted_prob` | float | Model's probability |
| `outcome` | bool | True/False result |
| `realized_pnl_cents` | int | P&L from this contract |
| `domain` | str | Domain (nfl, crypto, ...) |

## Calibration Pipeline

| Component | Method | Description |
|-----------|--------|-------------|
| `BayesianCalibrationTracker` | Beta posteriors per decile bucket | Online probability adjustment after settlements |
| `BetaCalibrator` | 3-param beta calibration (Kull 2017) | `cal(p) = 1/(1 + 1/(exp(c)*p^a*(1-p)^b))`, Nelder-Mead fit |
| `VennAbersCalibrator` | Isotonic regression (PAVA) | `[p_lower, p_upper]` intervals with coverage guarantees |
| `CalibrationDriftDetector` | ADWIN (River) on `|pred - outcome|` | Latches `is_drifting` when error distribution shifts |

## Drift Detection

| Detector | Method | Integration |
|----------|--------|-------------|
| `PCADriftDetector` | SVD reconstruction error, Z-score threshold | FeatureHealthChecker (Layer 4) |
| `AutoencoderDriftDetector` | d->d/2->d/4->d/2->d autoencoder, MSE Z-score | FeatureHealthChecker (Layer 4) |
| `CalibrationDriftDetector` | ADWIN on prediction errors | DriftGate (Layer 6) |

Both PCA and autoencoder detectors share the same interface: `fit(X_train)`, `check(X_test) -> DriftResult`.

## Ensemble Methods

| Component | Description |
|-----------|-------------|
| `DirichletStacker` | Responsibility-weighted expert combination (ML + BS + Options). Online weight updates via settlements. |
| `CatBoostMetaStacker` | Non-linear meta-stacker with configurable feature_names (default 8). Learns context-dependent expert weighting. Periodic retrain from settlement cache. |
| `RegimeMOEStacker` | Regime-routed CatBoost ensemble: 3 per-regime specialists (7 features, no hmm_regime) + global fallback (8 features). Routes by HMM regime; NaN/unknown→global. |
| `RegimeConformalPredictor` | Regime-routed conformal prediction: per-regime AdaptiveConformalPredictors (bear=0.15, neutral=0.10, bull=0.05 alpha) + global SplitConformalPredictor fallback. |
| `BaseLearner` | Unified wrapper for XGBoost/LightGBM/CatBoost with consistent `predict_proba`/`save`/`load` + `.meta.json` sidecar. |
| `MetaLabeler` | 2nd-level XGBoost: predicts P(trade profitable) from 12 domain-agnostic meta-features (De Prado AFML Ch.3). |

### CatBoostMetaStacker Features

```
ml_prob, bs_prob, options_prob, ensemble_std,
interval_width, time_to_expiry, vol, hmm_regime
```

### MetaLabeler Features

```
model_confidence, edge_magnitude, prob_lower, prob_upper,
interval_width, ensemble_std, vol, hmm_regime,
funding_rate, tte_days, market_price_cents, spot_strike_ratio
```

## Refit Triggers

| Trigger | Domain | Threshold | Description |
|---------|--------|-----------|-------------|
| `BayesianRefitTrigger` | Any | 0.52 accuracy | Beta posterior on model accuracy, recommends refit when degraded |
| `EloRefitTrigger` | NFL/NHL/MLB | NFL 0.55, NHL 0.53, MLB 0.52 | Sport-specific accuracy bars (subclass of Bayesian) |
| `EconomicsRefitTrigger` | Economics | 0.48 per indicator | Per-indicator (CPI/GDP/PAYROLLS/RATE_CUTS) Beta posteriors |
| `ExecutionQualityRefitTrigger` | Any | 0.30 edge capture | Edge capture ratio monitoring, wraps ExecutionQualityTrigger |

All triggers implement the `RefitTrigger` protocol: `on_settlement()`, `should_refit()`, `get_recommendation()`, `reset()`.

## Conformal Prediction

| Predictor | Coverage | Alpha Adjustment |
|-----------|----------|-----------------|
| `SplitConformalPredictor` | Fixed alpha (default 0.1) | Static: `quantile = ceil((n+1)(1-alpha))/n` |
| `AdaptiveConformalPredictor` | Online ACI (Gibbs & Candes 2021) | `alpha_{t+1} = alpha_t + gamma * (err_t - alpha_target)` |

Both produce `ConformalInterval(lower, upper, alpha, quantile)` from nonconformity scores `|p - y|`.

## Feature Selection

| Component | Method | Description |
|-----------|--------|-------------|
| `BorutaSHAPSelector` | Shadow features + SHAP importance | Trains on [real|shadow], counts hits, binomial classification |
| `run()` | SHAP TreeExplainer | Confirmed/rejected/tentative at confirmation_threshold=0.6 |
| `run_without_shap()` | XGBoost gain fallback | No shap dependency needed |

## Regime Detection

`HMMRegimeDetector` -- 3-state Gaussian HMM on log returns + rolling volatility:

| State | Meaning | Characteristics |
|-------|---------|----------------|
| 0 | Bull | Positive mean return, low vol |
| 1 | Neutral | Near-zero return, moderate vol |
| 2 | Bear | Negative mean return, high vol |

States sorted by mean return for consistency across refits. Requires `hmmlearn` (optional dep).

## Per-Model Tracker

`PerModelTracker` tracks per-domain accuracy, Brier score, realized P&L, and Beta
posteriors. `BlackLittermanAllocator` uses these for equilibrium weights; alerts
flag poor accuracy. Legacy mode remains at-least-once. Explicit managed mode
(`SIBYL_MODEL_TRACKER_MODE=managed`) claims the shared domain-set owner and holds
until an offline baseline is imported. Later default-mode factories join an
existing claim. Managed state and canonical operation receipts commit in one
SQLite transaction; readers use committed state without a stale JSON fallback.

`SettlementDeliveryContext` identifies the persisted callback obligation by
scope, event key, channel, target and payload digest. Producer identity is
attribution; recipient/model generation remains unknown. `LocalEffectStore`
requires explicit history classifications and keeps unknown operations pending.
Cutover requires a complete, quiescent history inventory and compatible writers;
alerts and other subscriber effects remain separate. See the
[managed tracker audit](../../../docs/audits/2026-09-17-managed-tracker-effects.md)
for activation, import, concurrency guarantees and limits.

## Component Table

| File | Purpose |
|------|---------|
| `settlement_bus.py` | Pub/sub hub: `SettlementEvent`, `SettlementSubscriber` protocol, `SettlementBus` |
| `calibration.py` | `BayesianCalibrationTracker`: per-bucket Beta posteriors, ECE, adjusted_prob |
| `beta_calibration.py` | `BetaCalibrator`: 3-param beta calibration (Kull 2017), Nelder-Mead fit |
| `venn_abers.py` | `VennAbersCalibrator`: PAVA isotonic regression, [p_lower, p_upper] intervals |
| `drift_detector.py` | `CalibrationDriftDetector`: ADWIN on prediction errors, feeds DriftGate |
| `feature_drift.py` | `PCADriftDetector`: SVD reconstruction error, Z-score threshold |
| `autoencoder_drift.py` | `AutoencoderDriftDetector`: pure-numpy d->d/2->d/4->d/2->d autoencoder |
| `dirichlet_stacker.py` | `DirichletStacker`: responsibility-weighted ML+BS+Options combination |
| `catboost_stacker.py` | `CatBoostMetaStacker`: non-linear 8-feature meta-level expert combination |
| `ensemble_base.py` | `BaseLearner`: unified XGBoost/LightGBM/CatBoost wrapper with .meta.json |
| `meta_labeler.py` | `MetaLabeler`: 2nd-level XGBoost on 12 domain-agnostic meta-features |
| `refit_trigger.py` | `BayesianRefitTrigger`: Beta posterior accuracy monitoring + `RefitTrigger` protocol |
| `elo_refit_trigger.py` | `EloRefitTrigger`: per-sport thresholds (NFL 0.55, NHL 0.53, MLB 0.52) |
| `economics_refit_trigger.py` | `EconomicsRefitTrigger`: per-indicator Beta posteriors (CPI/GDP/PAYROLLS/RATE_CUTS) |
| `model_tracker.py` | `PerModelTracker`: per-domain metrics; legacy persistence or explicitly owned transactional effects |
| `local_effect_store.py` | `LocalEffectStore`: SQLite owner state plus canonical operation receipts; explicit baseline classification and held-history errors |
| `settlement_delivery_context.py` | `SettlementDeliveryContext`: immutable journal callback identity and payload digest; recipient generation remains unknown |
| `conformal_prediction.py` | `SplitConformalPredictor` + `AdaptiveConformalPredictor` (ACI) + `RegimeConformalPredictor` (per-regime routing) |
| `boruta_shap.py` | `BorutaSHAPSelector`: shadow feature permutation, confirmed/rejected/tentative |
| `hmm_regime.py` | `HMMRegimeDetector`: 3-state Gaussian HMM for bull/neutral/bear classification |
| `regime_moe_stacker.py` | `RegimeMOEStacker`: per-regime CatBoost meta-stacker ensemble (3 specialists + global fallback) |
| `sample_weights.py` | `compute_uniqueness()`, `sequential_bootstrap()`: De Prado AFML Ch.4 sample uniqueness weights |
| `lascal.py` | `LaSCalRecalibrator`: Bayesian label-shift recalibration (π_t/π_s ratio adjustment), SettlementBus + market price updates |
| `tabpfn_expert.py` | `TabPFNExpert`: in-context learning ensemble member (TabPFN wrapper), .npy save/load, optional dependency |
| `neural_calibration.py` | `TemperatureScaler` + `FocalLoss`: neural calibration (torch-optional) |
| `uncertainty_decomposition.py` | `UncertaintyDecomposer`: law of total variance (epistemic vs aleatoric), kelly_scale |
| `correlation_regime.py` | `CorrelationRegimeDetector`: 3-state HMM on mean \|rho\| of cross-asset correlation |
| `online_feature_selection.py` | `OnlineFeatureSelector`: ADWIN per-feature importance drift, SettlementBus subscriber, informational feature retirement |
| `rfe_stability.py` | `RFEStabilitySelector`: bootstrap-aggregated RFE, keeps features selected in >70% of runs, complements BorutaSHAP |
| `neural_regime.py` | `NeuralRegimeDetector`: LSTM soft regime assignment (~13K params), HMM distillation |
| `bayesian_expert.py` | `BayesianExpert`: ABC for R/Stan posterior → Python prior integration. Domain subclasses in `domains/*/bayesian_expert.py` |
| `consensus_selector.py` | `ConsensusFeatureSelector`: 10-model rank-based voting (threshold=0.7, top-50%), more stable than Boruta |
| `vol_regime.py` | `VolPercentileRegime`: deterministic P33/P67 rolling vol regime classification (HMM fallback) |
| `refit_trigger.py` | Also contains `ExecutionQualityRefitTrigger`: wraps `ExecutionQualityTrigger` for edge capture ratio monitoring |

### Durable factory settlement delivery

`durable_settlement.py` owns the SQLite admission, target-receipt and publication
outbox journal. `durable_pg_relay.py` polls only the configured book/domain scope,
re-scanning retained pages to recover late lower-ID commits. Factory callers use
explicit role IDs; measurements back-fill the ledger through
`ForecastSettlementDelivery` before scoring. `settlement_recovery.py` and
`scripts/import_settlement_deliveries.py` import only operator-mapped legacy rows
and never modify the source. See
`docs/audits/2026-09-16-durable-settlement-delivery.md` for guarantees and limits.
