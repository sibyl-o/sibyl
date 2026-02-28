# Crypto Model Training Pipeline - v12 Retrain Planning Guide

## Executive Summary

Complete end-to-end documentation of the Crypto prediction model training pipeline for planning v12 retrain. This consolidates CLI flags, trainer internals, model persistence, and historical training data.

---

## 1. CLI Entry Point: `sibyl train crypto`

### Command Format
```bash
uv run sibyl train crypto \
  --output-dir models/crypto_v12 \
  --price-interval 1h \
  --val-year 2026 \
  [optional feature/model flags]
```

### Feature Selection & Augmentation Flags
- `--use-boruta`: Enable Boruta-SHAP feature selection (recommended, default=False)
  - Reduces feature count, prevents overfitting
  - v10: 118→32 features, v11: 129→31 features
  - Automatically retrains XGBoost on selected features

- `--use-target-permutation`: Enable target permutation test (default=False)
  - Validates feature significance via null hypothesis testing
  - Complements Boruta selection

- `--sample-uniqueness`: Enable De Prado uniqueness weighting (default=False)
  - Reduces sample correlation, improves generalization
  - Computed from label span via expiry_days

- `--denoise`: Enable Savitzky-Golay denoising (default=False)
  - Smooths feature noise via SavitzkyGolayDenoiser

- `--use-tail-augmentation`: Enable TailGAN augmentation (default=False)
  - WGAN-GP synthetic tail-risk sample generation (~200 epochs)
  - Creates underrepresented tail-risk scenarios
  - Uses 5% tail quantile, median weighting

- `--use-frac-diff`: Enable fractional differencing (default=False)
  - De Prado AFML Ch.5 stationarity transformation
  - Applied to both train and validation sets
  - Improves stationarity without full differencing loss

### Deep Learning Expert Flags
- `--tft`: Train Temporal Fusion Transformer (default=False)
  - lookback=30 timesteps
  - n_epochs=50, early_stopping patience=5
  - Saved to {output_dir}/tft/

- `--chronos`: Train ChronosLite expert (default=False)
  - Requires raw OHLCV: open, high, low, close, volume
  - lookback=64 timesteps
  - Tokenized OHLCV transformer (~67K params)
  - n_epochs=50, patience=5
  - Saved to {output_dir}/chronos_lite/

- `--neural-regime`: Train NeuralRegimeDetector (default=False)
  - LSTM distillation of HMM regime labels
  - Inputs: returns, rolling_vol, log_volume
  - n_epochs=50, patience=5
  - Saved to {output_dir}/neural_regime/

- `--itransformer`: Train iTransformer expert (default=False)
  - Inverted attention over features (not time)
  - lookback=24 timesteps
  - n_epochs=50, patience=5
  - Saved to {output_dir}/itransformer/

### NOT CLI-WIRED (Auto-loaded from model dir if present)
- `--patch-tst`: NO CLI FLAG (exists as expert but not wired to CLI)
  - PatchTST expert auto-loads from {output_dir}/patch_tst/config.json if present
  - May require separate training pipeline or pre-trained checkpoint

- `--mamba`: NO CLI FLAG (exists as expert but not wired to CLI)
  - Mamba expert auto-loads from {output_dir}/mamba/config.json if present
  - May require separate training pipeline or pre-trained checkpoint

### Risk & Calibration Flags
- `--tune`: Enable hyperparameter grid search (default=False)
  - Grid: max_depth=[4,5,6,7], gamma=[0,0.1,0.5], min_child_weight=[1,5,10]
  - Via GridSearchCV with 3-fold CV
  - Computationally expensive

- `--use-regime-moe`: Enable Regime-MOE meta-stacker (default=False)
  - 3 regime specialists (bull/bear/sideways)
  - Requires HMM regime detector training

- `--use-regime-conformal`: Enable Regime conformal predictor (default=False)
  - Per-regime prediction sets (preferred over global conformal)
  - Requires HMM regime detector training

- `--compute-pbo`: Compute probability of backtest overfit (default=False)
  - CPCVSplitter(n_groups=6, n_test_groups=2) diagnostic
  - Deflated Sharpe ratio calculation
  - Slow but valuable validation metric

### Example Command for v12 (Recommended Progression)
```bash
# Conservative: incremental from v11
uv run sibyl train crypto \
  --output-dir models/crypto_v12 \
  --price-interval 1h \
  --val-year 2026 \
  --use-boruta \
  --use-target-permutation \
  --use-tail-augmentation \
  --tft \
  --chronos \
  --neural-regime \
  --itransformer \
  --compute-pbo

# Experimental: maximal feature engineering
uv run sibyl train crypto \
  --output-dir models/crypto_v12_max \
  --price-interval 1h \
  --val-year 2026 \
  --use-boruta \
  --use-target-permutation \
  --sample-uniqueness \
  --denoise \
  --use-tail-augmentation \
  --use-frac-diff \
  --tft \
  --chronos \
  --neural-regime \
  --itransformer \
  --tune \
  --use-regime-moe \
  --use-regime-conformal \
  --compute-pbo
```

---

## 2. CryptoModelTrainer: Internal Training Pipeline

### Location
`/home/dro/rice/sibyl/src/sibyl/domains/crypto/trainer.py`

### Key Class: CryptoModelTrainer
```python
class CryptoModelTrainer:
    def __init__(self, 
                 output_dir: str,
                 price_interval: str = "1h",
                 val_year: int = 2026,
                 assets: list[str] = ["BTC", "ETH"]):
        ...
    
    def train(self,
              use_boruta: bool = False,
              use_target_permutation: bool = False,
              sample_uniqueness: bool = False,
              denoise: bool = False,
              use_tail_augmentation: bool = False,
              use_frac_diff: bool = False,
              tune: bool = False,
              use_regime_moe: bool = False,
              use_regime_conformal: bool = False,
              compute_pbo: bool = False,
              use_tft: bool = False,
              use_chronos: bool = False,
              use_neural_regime: bool = False,
              use_itransformer: bool = False) -> dict:
        """Returns metrics dict with keys: accuracy, auc, brier, log_loss, n_features, ..."""
```

### 2.1 Data Loading & Splitting

**Location**: Lines 150-210

**Train/Val Split** (temporal, no leakage):
```python
# Load samples from crypto data store
train_df, val_df = load_data(assets=["BTC", "ETH"], interval=price_interval)

# Temporal split at val_year boundary
val_start = f"{val_year}-01-01"
train_df = samples[samples["timestamp"] < val_start]  # All prior years
val_df = samples[samples["timestamp"] >= val_start]   # val_year forward

# Nested validation split (80/20 train/val, then val→3-way)
train_df, val_df = train_test_split(...)  # 80/20
val_es_df, val_cal_df = train_test_split(val_df, test_size=0.40)  # 60/40
val_cal_prune, val_cal_calibrate = train_test_split(val_cal_df, test_size=0.30)  # 70/30 of 40% = 28/12%
```

**4-Way Split Result**:
| Set | Purpose | Size | From |
|-----|---------|------|------|
| Train | XGBoost training | 60% | Pre-val_year |
| val_es | Early stopping | 60% of val | val_year onward |
| val_cal_prune | Feature selection | 28% of val | val_year onward |
| val_cal_calibrate | Calibration fitting | 12% of val | val_year onward |

**v11 Example**:
- n_train = 168,160
- n_val = 3,980 (much smaller than v9/v10)
- n_val_es = 2,388 (60%)
- n_val_cal_prune = 1,114 (28%)
- n_val_cal_calibrate = 478 (12%)

### 2.2 Feature Extraction (Lines 215-250)

**Base Features**: 83 core technical/macro features
- Returns: ret_1d, ret_3d, ret_7d, ret_30d, ret_90d
- Volatility: rolling_vol_7d, rolling_vol_30d, rolling_vol_90d, parkinson, garman_klass, rogers_satchell
- Moneyness: moneyness, tte_days, norm_distance
- Trend: trend_strength, drawdown, slope_sma50, slope_ema20
- Momentum: rsi_14, macd, macd_signal, macd_hist, stochastic_k, stochastic_d
- Mean reversion: kama, adx
- Valuation: return_skewness, return_kurtosis
- Macro: vix, dxy, yield_10y, yield_curve, cpi_change, inflation_expectations
- Donchian: donchian_position
- Seasonality: month_sin, month_cos, day_of_week_sin, day_of_week_cos, quarter_sin, quarter_cos

**Supplementary Features** (77 optional, selected via flag):
- Liquidity (4): amihud_illiquidity_20d, amihud_illiquidity_60d, roll_spread_20d, roll_spread_60d
- SVI Vol Surface (5): svi_skew, svi_term, svi_atm_vol, svi_smile, svi_vega
- CUSUM Drift (5): cusum_drift, cusum_volatility, cusum_zscore, cusum_detected, cusum_magnitude
- Network Health (5): active_addresses_ma20, transfer_volume_ma20, tx_count_ma20, whale_transactions, network_value
- Exchange Flow (5): exchange_inflows_ma20, exchange_outflows_ma20, whale_movements, exchange_netflows, flow_direction_ratio
- Realized Measures (5): realized_variance, realized_kernel, bipower_variation, jump_detection, jump_component
- Seasonality (6): hour_sin, hour_cos, day_sin, day_cos, week_sin, week_cos
- FOMC (2): days_until_fomc, post_fomc_hours
- CPI (2): days_until_cpi, post_cpi_hours
- News Sentiment (2): headline_sentiment_ma20, article_volume_ma20
- LLM Signals (7): claude_sentiment, claude_regime, claude_momentum, claude_valuation, claude_growth, claude_volatility, claude_macro

**Total v11**: 83 + 4 + 5 + 5 + 5 + 5 + 5 + 6 + 2 + 2 + 2 + 7 = **129 features**

### 2.3 Sample Weighting (Lines 250-310)

**Exponential Decay Weighting** (default, always applied):
```python
# Backward-looking exponential weights
halflife_days = 60  # Default for crypto (configurable)
weights = 0.5 ^ (age_days / halflife_days)

# Most recent samples: weight ≈ 1.0
# 60 days old: weight ≈ 0.5
# 120 days old: weight ≈ 0.25
```

**Optional: De Prado Uniqueness Weighting**:
- Computes sample uniqueness via label span from expiry_days
- Reduces correlation between similar samples
- `sample_uniqueness=True` enables this

**Applied at Training**: sample_weight parameter passed to XGBoost.fit()

### 2.4 Feature Augmentation (Lines 312-376)

**Optional: Savitzky-Golay Denoising**
```python
# `--denoise` flag
denoiser = SavitzkyGolayDenoiser(window=7, polyorder=2)
train_features = denoiser.fit_transform(train_features)
val_features = denoiser.transform(val_features)
```

**Optional: TailGAN Augmentation**
```python
# `--use-tail-augmentation` flag
# WGAN-GP synthetic tail-risk samples
tail_gan = TailGAN(
    quantile=0.05,  # Bottom 5% as tail
    n_synthetic=len(train_df) // 10,
    n_epochs=200,
    gp_coef=10.0
)
synthetic_X, synthetic_y = tail_gan.fit_generate(train_features, train_labels)
# Median weight for synthetic samples
train_features_aug = np.vstack([train_features, synthetic_X])
train_labels_aug = np.hstack([train_labels, synthetic_y])
sample_weights_aug = np.hstack([sample_weights, np.full(len(synthetic_y), np.median(sample_weights))])
```

**Optional: Fractional Differencing**
```python
# `--use-frac-diff` flag
# De Prado AFML Ch.5
diff_order = 0.4  # Fractional order (0 < d < 1)
frac_diff = FractionalDifferentiator(order=diff_order)
train_features = frac_diff.fit_transform(train_features)
val_features = frac_diff.transform(val_features)
```

### 2.5 Hyperparameter Tuning (Lines 378-410)

**Optional: Grid Search** (`--tune` flag)
```python
param_grid = {
    "max_depth": [4, 5, 6, 7],
    "gamma": [0.0, 0.1, 0.5],
    "min_child_weight": [1, 5, 10],
}

# GridSearchCV with 3-fold CV on training set
best_params = _tune_hyperparams(X_train, y_train, param_grid)
# Default: max_depth=6, gamma=0.1, min_child_weight=10
```

### 2.6 XGBoost Training (Lines 410-460)

**Base XGBoost Model** (seed=42):
```python
xgb_model = xgb.XGBClassifier(
    n_estimators=1000,
    max_depth=best_params.get("max_depth", 6),
    learning_rate=0.01,
    gamma=best_params.get("gamma", 0.1),
    min_child_weight=best_params.get("min_child_weight", 10),
    subsample=0.8,
    colsample_bytree=0.8,
    reg_alpha=0.1,
    reg_lambda=1.0,
    random_state=42,
)

# Early stopping on val_es
xgb_model.fit(
    train_features, train_labels,
    sample_weight=sample_weights,
    eval_set=[(val_es_features, val_es_labels)],
    eval_metric="logloss",
    early_stopping_rounds=15,
    verbose=False,
)
best_iteration = xgb_model.best_iteration  # Store for metrics
```

### 2.7 Feature Selection Pipeline (Lines 462-516)

**Step 1: Boruta-SHAP Selection** (`--use-boruta` flag)
```python
if use_boruta:
    selector = BorutaSHAPSelector(
        min_feature_importance=0,  # CRITICAL: must be 0 to enable retrain!
        n_iterations=100,
        random_state=42,
    )
    selected_features = selector.fit_select(
        train_features, train_labels,
        feature_names=feature_cols
    )
    # v11: 129 → 31 features (76% reduction)
else:
    selected_features = feature_cols
```

**Step 2: Target Permutation Test** (`--use-target-permutation` flag)
```python
if use_target_permutation:
    perm_selector = TargetPermutationTest(n_permutations=20)
    significant_features = perm_selector.fit_select(
        train_features[:, selected_indices],
        train_labels,
        feature_names=selected_features
    )
    selected_features = significant_features
```

**Step 3: Feature Importance Threshold Pruning**
```python
pruned_features = []
for feat, imp in zip(feature_cols, xgb_model.feature_importances_):
    if float(imp) >= min_feature_importance:  # Default: 0
        pruned_features.append(feat)

# CRITICAL FIX: Retrain if feature count reduced and ≥5 features remain
if len(pruned_features) < len(feature_cols) and len(pruned_features) >= 5:
    # Retrain XGBoost on pruned features only
    xgb_model.fit(
        train_features[:, pruned_indices], train_labels,
        sample_weight=sample_weights,
        eval_set=[(val_es_features[:, pruned_indices], val_es_labels)],
        eval_metric="logloss",
        early_stopping_rounds=15,
    )
    feature_cols = pruned_features
```

**Output**: `features.json` contains final pruned_features list

### 2.8 Diverse Ensemble Training (Lines 517-651)

**5 Ensemble Members** (seeds 42-46, different algorithms):

**Seed 42**: Primary XGBoost (already trained above)
- Best iteration: stored in metrics

**Seed 43**: XGBoost (same params as seed 42)
```python
xgb_43 = xgb.XGBClassifier(..., random_state=43)
xgb_43.fit(train_features, train_labels, sample_weight=sample_weights, ...)
```

**Seed 44**: XGBoost Shallow
```python
xgb_44 = xgb.XGBClassifier(
    ...,
    max_depth=3,  # Shallow!
    learning_rate=0.03,
    n_estimators=500,
    random_state=44,
)
xgb_44.fit(train_features, train_labels, sample_weight=sample_weights, ...)
```

**Seed 45**: LightGBM (or fallback to XGBoost)
```python
lgb_45 = lgb.LGBMClassifier(
    num_leaves=31,
    min_child_samples=params["min_child_weight"],
    subsample=0.8,
    colsample_bytree=0.8,
    reg_alpha=0.1,
    reg_lambda=1.0,
    random_state=45,
)
lgb_45.fit(train_features, train_labels, sample_weight=sample_weights, ...)
# Fallback to XGBoost if LightGBM not installed
```

**Seed 46**: CatBoost (or fallback to XGBoost)
```python
cb_46 = CatBoostClassifier(
    iterations=params["n_estimators"],
    depth=params["max_depth"],
    subsample=0.8,
    l2_leaf_reg=params["reg_lambda"],
    random_state=46,
)
cb_46.fit(train_features, train_labels, sample_weight=sample_weights, ...)
# Fallback to XGBoost if CatBoost not installed
```

**All ensemble members**:
- Trained on full training set (not cross-validated)
- Use same sample_weight
- Evaluate on val_es for early stopping
- Saved to `model_seed_42-46.json` + `model_seed_42-46.meta.json`

### 2.9 Calibration on val_cal_calibrate (Lines 653-695)

**Held-out validation set** used for all calibration fitting (no leakage):
- val_cal_calibrate: 12% of val_df (e.g., 478 samples for v11)
- Never used during feature selection or model training

**Platt Scaling**:
```python
# Logistic recalibration: p_cal = sigmoid(coef * p_ml + intercept)
platt = _fit_platt(y_pred_proba_cal, y_val_cal)
# Saved: {coef, intercept}
# v11: coef=2.199, intercept=-1.385
```

**Beta Calibration**:
```python
# Better than Platt for probabilistic calibration
beta_cal = BetaCalibrator()
beta_cal.fit(y_pred_proba_cal, y_val_cal)
# Saved: {a, b, c} parameters
```

**Venn-ABERS Calibrator**:
```python
venn = VennAbersCalibrator()
venn.fit(y_pred_proba_cal, y_val_cal)
# Returns prediction intervals [lower, upper]
# v11: median interval width = 0.0223, q25=0.0185, q75=0.0525
```

**Dirichlet Stacker** (combines ML + BS + DL):
```python
# Black-Scholes BS probabilities for call option settlement
bs_val_probs = _compute_bs_probs(val_cal_calibrate_df)

# Stack ML predictions (ensemble avg) + BS with Dirichlet prior
stacker = DirichletStacker()
stacker.fit(
    y_pred_proba_cal,      # ML probabilities
    bs_val_probs,          # BS probabilities
    y_val_cal,             # True labels
)
# Saved: alpha parameters for Dirichlet mixing
```

**Split Conformal Predictor**:
```python
# Non-parametric prediction sets
conformal = SplitConformalPredictor(alpha=0.1)  # 90% coverage
conformal.fit(y_pred_proba_cal, y_val_cal)
# Saved: quantile thresholds for [pred_lower, pred_upper]
```

**CatBoost Meta-Stacker** (optional, recommended):
```python
# Meta-model: learns optimal combination of calibrators
meta_stacker = CatBoostStacker()
meta_stacker.fit(
    y_pred_proba_cal,
    bs_val_probs,
    venn_abers,
    y_val_cal,
    val_cal_calibrate_df,  # Raw features for context
)
# Saved: catboost_stacker.cbm (binary model)
```

**Regime-based Stackers** (optional):
```python
if use_regime_moe:
    # 3 regime-specific stackers (bull/bear/sideways)
    regime_moe = RegimeMOEStacker()
    regime_moe.fit(...)
    # Saved: regime_moe/config.json + per-regime weights

if use_regime_conformal:
    # Per-regime prediction sets
    regime_conformal = RegimeConformalPredictor()
    regime_conformal.fit(...)
    # Saved: regime_conformal.json
```

### 2.10 HMM Regime Detector Training (Lines 700-730)

**Always trained** (no flag required):
```python
# Load BTC prices from data store
btc_prices = store.load("BTC", interval=price_interval)
btc_train = btc_prices[btc_prices["timestamp"] < val_start]  # Training period only, no leakage

# Requires ≥60 price points
if len(btc_train) < 60:
    raise ValueError(f"Insufficient BTC data: {len(btc_train)} < 60")

# Fit 3-state Hidden Markov Model
hmm = HMMRegimeDetector(n_regimes=3)
hmm.fit(btc_train["close"].values)

# Saved: {transitions, means, covs} to hmm_regime.json
# Inference outputs 3 features:
#   - hmm_regime: [0, 1, 2] hard assignment
#   - hmm_bull_prob: P(regime=1)
#   - hmm_bear_prob: P(regime=0)
```

### 2.11 DL Expert Training (Lines 823-963)

**TFT Expert** (`--tft` flag):
```python
if use_tft:
    from sibyl.domains.crypto.tft_model import TFTTrainer
    tft_trainer = TFTTrainer()
    tft_trainer.train(
        df=train_df,  # Training samples
        feature_cols=pruned_features,
        label_col="label",
        lookback=30,  # 30-timestep lookback
        n_epochs=50,
        patience=5,  # Early stopping
    )
    tft_trainer.save(f"{output_dir}/tft")
```

**ChronosLite Expert** (`--chronos` flag):
```python
if use_chronos:
    from sibyl.domains.crypto.chronos_lite import ChronosLiteTrainer
    
    # Load raw OHLCV from price store
    btc_ohlcv = store.load_ohlcv("BTC", interval=price_interval)
    eth_ohlcv = store.load_ohlcv("ETH", interval=price_interval)
    
    # Combine BTC + ETH OHLCV
    ohlcv_df = pd.concat([btc_ohlcv, eth_ohlcv])
    
    # Synthetic labels from close returns
    returns = (ohlcv_df["close"].pct_change() > 0).astype(int)
    labels_df = pd.DataFrame({
        "timestamp": ohlcv_df["timestamp"],
        "label": returns,
    })
    
    chronos_trainer = ChronosLiteTrainer()
    chronos_trainer.train(
        ohlcv_df=ohlcv_df,
        labels_df=labels_df,
        lookback=64,
        n_epochs=50,
        patience=5,
    )
    chronos_trainer.save(f"{output_dir}/chronos_lite")
```

**NeuralRegimeDetector** (`--neural-regime` flag):
```python
if use_neural_regime:
    from sibyl.learning.neural_regime import NeuralRegimeTrainer
    
    # Requires regime labels (HMM-based)
    regime_labels = _compute_regime_labels(train_df)
    if len(regime_labels) < 60:
        log.warning("Insufficient data for NeuralRegime, skipping")
    else:
        # Extract input features
        returns = train_df["ret_1d"].values
        rolling_vol = train_df["rolling_vol_7d"].values
        log_volume = np.log1p(train_df["volume"].values)
        
        regime_trainer = NeuralRegimeTrainer()
        regime_trainer.train(
            returns=returns,
            rolling_vol=rolling_vol,
            log_volume=log_volume,
            hmm_labels=regime_labels,
            n_epochs=50,
            patience=5,
            output_dir=f"{output_dir}/neural_regime",
        )
```

**iTransformer Expert** (`--itransformer` flag):
```python
if use_itransformer:
    from sibyl.domains.crypto.itransformer_model import ITransformerTrainer
    
    itransformer_trainer = ITransformerTrainer()
    itransformer_trainer.train(
        df=train_df,
        feature_cols=pruned_features,
        label_col="label",
        lookback=24,
        n_epochs=50,
        patience=5,
    )
    itransformer_trainer.save(f"{output_dir}/itransformer")
```

### 2.12 Metrics Dictionary Returned (Lines 735-756)

```python
metrics = {
    # Classification metrics on val_cal_calibrate
    "accuracy": 0.8745,
    "auc": 0.9628,
    "brier": 0.1063,
    "log_loss": 0.3576,
    
    # Data sizes
    "n_train": 168160,
    "n_val": 3980,
    "n_val_es": 2388,
    "n_val_cal_prune": 1114,
    "n_val_cal_calibrate": 478,
    
    # Feature info
    "n_features": 31,  # After pruning
    "n_features_original": 129,  # Before pruning
    "n_pruned": 98,
    
    # Training details
    "best_iteration": 847,
    "val_year": 2026,
    "assets": ["BTC", "ETH"],
    "decay_halflife_days": 60,
    
    # Venn-ABERS calibration widths
    "va_width_median": 0.0223,
    "va_width_q25": 0.0185,
    "va_width_q75": 0.0525,
}
```

### 2.13 Optional: CPCV Post-hoc Diagnostic (Lines 758-790)

```python
if compute_pbo:
    from sibyl.domains.shared.cpcv import CPCVSplitter
    
    # 6 folds, test 2 at a time
    cpcv = CPCVSplitter(n_groups=6, n_test_groups=2)
    
    # Evaluate on full dataset with pruned features
    pbo = cpcv.compute_pbo(
        X=train_val_features[:, pruned_indices],
        y=train_val_labels,
        model_class=xgb.XGBClassifier,
        **hyperparams,
    )
    
    metrics["pbo"] = pbo  # Probability of backtest overfit (0-1)
    metrics["deflated_sharpe"] = cpcv.deflated_sharpe_ratio()
```

---

## 3. Model Persistence: File Structure

### Location
`/home/dro/rice/sibyl/models/crypto_v12/` (after training)

### Saved Artifacts (27 files for full config)

**Core XGBoost Model**:
- `model.json` (428-500KB): XGBoost classifier binary (JSON format)
- `features.json` (400-600B): List of pruned feature names (JSON array)
- `feature_importance.json` (1-2KB): Per-feature importance scores (JSON dict)

**Ensemble Members** (seeds 42-46):
- `model_seed_42.json` (~428KB): Primary XGBoost
- `model_seed_43.json` (~428KB): XGBoost variant
- `model_seed_44.json` (~200KB): XGBoost shallow
- `model_seed_45.json` (~400KB): LightGBM (or XGBoost fallback)
- `model_seed_46.json` (~400KB): CatBoost (or XGBoost fallback)
- `model_seed_42-46.meta.json` (45-46B each): BaseLearner metadata {algorithm, seed}

**Calibrators**:
- `platt.json` (68B): {coef, intercept}
- `beta_cal.json` (85B): {a, b, c}
- `venn_abers.json` (15KB): Venn-ABERS object (pickled)
- `dirichlet_stacker.json` (199B): Metadata {assets, priors}
- `conformal.json` (12KB): Split conformal quantile thresholds
- `catboost_stacker.cbm` (67KB): CatBoost binary model
- `catboost_stacker.meta.json` (319B): Metadata

**Regime Detectors**:
- `hmm_regime.json` (1.2KB): HMM transitions, means, covariances (always present)
- `correlation_regime.json` (2KB, optional): Correlation-based regime detector
- `neural_regime/config.json` (optional): NeuralRegime LSTM checkpoint directory
- `neural_regime/model.pt` (50KB, optional): PyTorch weights

**Deep Learning Experts** (optional, if trained):
- `tft/config.json` (optional): TFT config
- `tft/model.pt` (optional): ~500K params
- `chronos_lite/config.json` (optional): ChronosLite config
- `chronos_lite/model.pt` (optional): ~67K params
- `patch_tst/config.json` (optional, auto-loaded): PatchTST config
- `patch_tst/model.pt` (optional, auto-loaded): PyTorch weights
- `mamba/config.json` (optional, auto-loaded): Mamba config
- `mamba/model.pt` (optional, auto-loaded): PyTorch weights
- `itransformer/config.json` (optional): iTransformer config
- `itransformer/model.pt` (optional): PyTorch weights
- `tabpfn/config.json` (optional): TabPFN metadata

**Metadata**:
- `metrics.json` (612B): Training metrics snapshot (accuracy, auc, etc.)
- `psi_reference.npz` (10KB): Reference distribution for drift monitoring

---

## 4. Paper Validation Configs

### Format: TOML

### Structure (Identical v11 vs v10, only paths differ)

```toml
paper_mode = true

[risk]
bankroll_cents = 1_000_000      # $10,000 paper bankroll
max_daily_loss_pct = 0.10
max_drawdown_pct = 0.10
max_consecutive_errors = 10
max_total_exposure_pct = 0.50
max_position_pct = 0.10
enforce_feature_health = false
enforce_kill_switch = true
enforce_position_limits = true
enforce_vpin_gate = true
vpin_bucket_volume = 50
vpin_n_buckets = 50
vpin_toxicity_threshold = 0.7
vpin_scale_threshold = 0.5
vpin_min_scale = 0.3

[strategy.directional]
enabled = true
min_edge_cents = 8              # 8% minimum edge to trade
max_contracts_per_signal = 100
kelly_fraction_cap = 0.15       # 15% Kelly
use_meta_labeling = true
min_meta_prob = 0.40
prediction_cache_seconds = 60
cooldown_seconds = 30
group_kelly_cap = 0.12
portfolio_kelly_cap = 0.20
cross_group_correlation = 0.70
stop_loss_cents = 8
partial_exit_enabled = true
partial_exit_edge_cents = 5
dynamic_exit_enabled = true
dynamic_exit_ramp_hours = 24.0
use_wasserstein_kelly = true
wasserstein_default_radius = 0.05
wasserstein_min_radius = 0.01

[strategy.mean_reversion]
enabled = true
entry_z_threshold = 2.0
exit_z_threshold = 0.5
lookback_window = 50
velocity_lookback = 5
min_observations = 20
min_days_to_expiry = 1.0
reversion_confidence = 0.6
kelly_fraction_cap = 0.10
max_contracts_per_signal = 50
cooldown_seconds = 120

[monitoring]
log_trades = true
log_dir = "logs/trading_v12"    # CHANGE THIS for v12

[domains.crypto]
enabled = true
model_dir = "models/crypto_v12"  # CHANGE THIS for v12
price_interval = "1h"

[trader]
mode = "paper"
poll_interval_seconds = 30.0
auto_generate_contracts = true
contract_refresh_interval_seconds = 3600.0
checkpoint_path = "data/paper_state_v12.json"  # CHANGE THIS for v12
empty_cycle_warn_threshold = 10

[ppo_tuner]
enabled = true
update_every_n_cycles = 50
model_path = "models/ppo_tuner_v12.zip"  # CHANGE THIS for v12
min_edge_floor = 3
min_edge_ceiling = 15
kelly_cap_floor = 0.05
kelly_cap_ceiling = 0.25
sharpe_window_hours = 24.0

[monitor]
enabled = true
check_interval_seconds = 1800
overrides_path = "data/monitor_overrides_v12.json"  # CHANGE THIS for v12
experiment_log_path = "data/monitor_experiment_v12.jsonl"  # CHANGE THIS for v12
min_edge_floor = 3
min_edge_ceiling = 15
kelly_cap_floor = 0.02
kelly_cap_ceiling = 0.25
cooldown_cycles = 2
```

### v12 Setup
To create `configs/paper_crypto_v12.toml`:
1. Copy from `paper_crypto_v11.toml`
2. Replace 6 version-specific paths:
   - `log_dir = "logs/trading_v12"`
   - `model_dir = "models/crypto_v12"`
   - `checkpoint_path = "data/paper_state_v12.json"`
   - `ppo_tuner.model_path = "models/ppo_tuner_v12.zip"`
   - `monitor.overrides_path = "data/monitor_overrides_v12.json"`
   - `monitor.experiment_log_path = "data/monitor_experiment_v12.jsonl"`

---

## 5. DirichletStacker Wiring: Load() Method

### Location
`/home/dro/rice/sibyl/src/sibyl/domains/crypto/model.py`

### CryptoPredictionModel Class

```python
class CryptoPredictionModel(PredictionModel):
    def __init__(self, model_dir: str):
        self._model_dir = Path(model_dir)
        self.load()
    
    def load(self):
        """Loads all experts and combines via DirichletStacker"""
        
        # 1. Load XGBoost and features
        self._xgb_model = xgb.XGBClassifier()
        self._xgb_model.load_model(str(self._model_dir / "model.json"))
        self._feature_names = json.loads((self._model_dir / "features.json").read_text())
        
        # 2. Load ensemble (seeds 42-46)
        self._ensemble_models = []
        for seed in [42, 43, 44, 45, 46]:
            ens_path = self._model_dir / f"model_seed_{seed}.json"
            if ens_path.exists():
                if (ens_path.with_suffix(".meta.json")).exists():
                    learner = BaseLearner.load(ens_path)
                else:
                    ens = xgb.XGBClassifier()
                    ens.load_model(str(ens_path))
                    learner = ens
                self._ensemble_models.append(learner)
        
        # 3. Load calibrators (Platt → Beta → Venn-ABERS → Dirichlet)
        if (self._model_dir / "platt.json").exists():
            platt_data = json.loads((self._model_dir / "platt.json").read_text())
            self._platt = platt_data
        
        if (self._model_dir / "beta_cal.json").exists():
            self._beta_cal = BetaCalibrator.load(self._model_dir / "beta_cal.json")
        
        if (self._model_dir / "venn_abers.json").exists():
            self._venn_abers = VennAbersCalibrator.load(self._model_dir / "venn_abers.json")
        
        # 4. Load Dirichlet stacker (combines ML + BS + DL)
        if (self._model_dir / "dirichlet_stacker.json").exists():
            self._stacker = DirichletStacker.load(self._model_dir / "dirichlet_stacker.json")
        
        # 5. Load DL experts (auto-discovered if present)
        self._tft_expert = None
        tft_dir = self._model_dir / "tft"
        if (tft_dir / "config.json").exists():
            from sibyl.domains.crypto.tft_model import TFTCryptoModel
            self._tft_expert = TFTCryptoModel.load(str(tft_dir))
        
        self._chronos_expert = None
        chronos_dir = self._model_dir / "chronos_lite"
        if (chronos_dir / "config.json").exists():
            from sibyl.domains.crypto.chronos_lite import ChronosLiteModel
            self._chronos_expert = ChronosLiteModel.load(str(chronos_dir))
        
        self._patchtst_expert = None
        patchtst_dir = self._model_dir / "patch_tst"
        if (patchtst_dir / "config.json").exists():
            from sibyl.domains.crypto.patch_tst_model import PatchTSTModel
            self._patchtst_expert = PatchTSTModel.load(str(patchtst_dir))
        
        self._mamba_expert = None
        mamba_dir = self._model_dir / "mamba"
        if (mamba_dir / "config.json").exists():
            from sibyl.domains.crypto.mamba_model import MambaCryptoModel
            self._mamba_expert = MambaCryptoModel.load(str(mamba_dir))
        
        self._itransformer_expert = None
        itransformer_dir = self._model_dir / "itransformer"
        if (itransformer_dir / "config.json").exists():
            from sibyl.domains.crypto.itransformer_model import ITransformerModel
            self._itransformer_expert = ITransformerModel.load(str(itransformer_dir))
        
        # 6. Load regime detectors
        if (self._model_dir / "hmm_regime.json").exists():
            self._hmm_regime = HMMRegimeDetector.load(self._model_dir / "hmm_regime.json")
        
        if (self._model_dir / "neural_regime" / "config.json").exists():
            from sibyl.learning.neural_regime import NeuralRegimeDetector
            self._neural_regime = NeuralRegimeDetector.load(
                self._model_dir / "neural_regime"
            )
    
    def predict(self, df: pd.DataFrame) -> tuple[np.ndarray, dict]:
        """
        Predict probabilities via ensemble of experts.
        
        Returns:
            (proba, metadata) where:
            - proba: [1-D array of probabilities]
            - metadata: {
                'regime': hmm_regime,
                'ensemble_std': std of seed 42-46 predictions,
                'dl_expert_count': # of DL experts present,
                ...
              }
        """
        
        # Step 1: XGBoost base prediction
        xgb_proba = self._xgb_model.predict_proba(df[self._feature_names])[:, 1]
        
        # Step 2: Ensemble predictions (seeds 42-46)
        ensemble_probas = []
        for learner in self._ensemble_models:
            ensemble_probas.append(learner.predict_proba(df[self._feature_names])[:, 1])
        ensemble_proba = np.mean(ensemble_probas, axis=0)
        ensemble_std = np.std(ensemble_probas, axis=0)
        
        # Step 3: Black-Scholes BS probabilities (from contract features)
        bs_proba = self._compute_bs_proba(df)
        
        # Step 4: DL expert predictions
        dl_experts = []
        if self._tft_expert:
            tft_proba = self._tft_expert.predict(df)
            dl_experts.append(("tft", tft_proba))
        
        if self._chronos_expert:
            chronos_proba = self._chronos_expert.predict(df)
            dl_experts.append(("chronos", chronos_proba))
        
        # ... similar for patchtst, mamba, itransformer
        
        # Step 5: Dirichlet stacker combines all
        final_proba = self._stacker.predict(
            ml_proba=ensemble_proba,
            bs_proba=bs_proba,
            dl_proba={name: proba for name, proba in dl_experts},
        )
        
        # Step 6: Platt/Beta calibration (optional post-processing)
        if self._platt:
            # p_cal = sigmoid(coef * p + intercept)
            final_proba = sigmoid(self._platt["coef"] * final_proba + self._platt["intercept"])
        
        # Step 7: Venn-ABERS prediction intervals (optional)
        if self._venn_abers:
            intervals = self._venn_abers.predict_interval(final_proba)
        
        metadata = {
            "regime": self._hmm_regime.predict(df),
            "ensemble_std": ensemble_std,
            "dl_expert_count": len(dl_experts),
            "calibrator": "platt" if self._platt else "none",
        }
        
        return final_proba, metadata
```

### Inference Call Chain

```
CryptoPredictionModel.predict()
├─ XGBClassifier.predict_proba()           [Base ML]
├─ Ensemble (5 seeds)
│  ├─ XGBClassifier[42].predict_proba()
│  ├─ XGBClassifier[43].predict_proba()
│  ├─ XGBClassifier[44].predict_proba()     [Shallow variant]
│  ├─ LGBMClassifier[45].predict_proba()    [or XGBoost fallback]
│  └─ CatBoostClassifier[46].predict_proba() [or XGBoost fallback]
├─ BlackScholes.predict()                   [BS probabilities]
├─ DL Experts (if present)
│  ├─ TFTModel.predict()
│  ├─ ChronosLiteModel.predict()
│  ├─ PatchTSTModel.predict()               [Auto-discovered]
│  ├─ MambaCryptoModel.predict()            [Auto-discovered]
│  └─ ITransformerModel.predict()
├─ DirichletStacker.predict()               [Combine all via Dirichlet]
├─ BetaCalibrator.transform() (optional)
└─ VennAbersCalibrator.predict_interval()   [Uncertainty bands]
```

---

## 6. Training History: Registry Entries

### Location
`/home/dro/rice/sibyl/models/registry.json`

### v9 (Production) - 2026-02-25

```json
{
  "version": "v9",
  "status": "production",
  "date_trained": "2026-02-25T18:30:00",
  "features": 51,
  "features_original": 93,
  "features_pruned": 42,
  "accuracy": 0.7747,
  "auc": 0.8784,
  "brier": 0.1523,
  "log_loss": 0.4628,
  "pbo": 0.8,
  "assets": ["BTC", "ETH"],
  "n_train": 138960,
  "n_val": 33180,
  "n_val_es": 19908,
  "n_val_cal_prune": 9290,
  "n_val_cal_calibrate": 3982,
  "val_year": 2025,
  "decay_halflife_days": 60,
  "platt": {"coef": 1.1244, "intercept": -0.8569},
  "venn_abers_width": {"median": 0.0070, "q25": 0.0032, "q75": 0.0115},
  "top_features": [
    {"name": "norm_distance", "importance": 0.1578},
    {"name": "moneyness", "importance": 0.1341},
    {"name": "month_sin", "importance": 0.0442}
  ],
  "hyperparams": {
    "max_depth": 6,
    "gamma": 0.1,
    "min_child_weight": 10
  },
  "cli_command": "uv run sibyl train crypto --output-dir models/crypto_v9 --val-year 2025"
}
```

### v10 (Experimental) - 2026-02-26

```json
{
  "version": "v10",
  "status": "experimental",
  "date_trained": "2026-02-26T14:45:00",
  "features": 32,
  "features_original": 118,
  "features_pruned": 86,
  "accuracy": 0.769,
  "auc": 0.883,
  "brier": null,
  "assets": ["BTC", "ETH"],
  "n_train": 138960,
  "n_val": 33180,
  "n_val_es": 19908,
  "n_val_cal_prune": 9290,
  "n_val_cal_calibrate": 3982,
  "val_year": 2025,
  "decay_halflife_days": 60,
  "feature_set_comment": "118 features: 83 base + liquidity + CUSUM + network health + exchange flow + seasonality + realized measures + macro + sentiment + LLM signals; Boruta selected 32",
  "cli_command": "uv run sibyl train crypto --output-dir models/crypto_v10 --val-year 2025 --use-boruta"
}
```

### v11 (Experimental) - 2026-02-27

```json
{
  "version": "v11",
  "status": "experimental",
  "date_trained": "2026-02-27T08:15:00",
  "features": 31,
  "features_original": 129,
  "features_pruned": 98,
  "accuracy": 0.8745,
  "auc": 0.9628,
  "brier": 0.1063,
  "log_loss": 0.3576,
  "pbo": 0.838,
  "assets": ["BTC", "ETH"],
  "n_train": 168160,
  "n_val": 3980,
  "n_val_es": 2388,
  "n_val_cal_prune": 1114,
  "n_val_cal_calibrate": 478,
  "val_year": 2026,
  "decay_halflife_days": 60,
  "platt": {"coef": 2.199, "intercept": -1.385},
  "venn_abers_width": {"median": 0.0223, "q25": 0.0185, "q75": 0.0525},
  "top_features": [
    {"name": "moneyness", "importance": 0.3006},
    {"name": "norm_distance", "importance": 0.1348},
    {"name": "month_cos", "importance": 0.0377}
  ],
  "feature_set_comment": "129 features: 83 base + 4 liquidity + 5 SVI vol surface + 5 CUSUM + 5 network health + 5 exchange flow + 6 seasonality + 5 realized measures + 2 FOMC + 2 news sentiment + 7 LLM signals",
  "dl_experts": ["chronos_lite", "neural_regime", "itransformer"],
  "hyperparams": {
    "max_depth": 6,
    "gamma": 0.1,
    "min_child_weight": 10
  },
  "cli_command": "uv run sibyl train crypto --output-dir models/crypto_v11 --val-year 2026 --use-boruta --use-target-permutation --use-tail-augmentation --chronos --neural-regime --itransformer"
}
```

### Version Progression Table

| Version | Date | Features (Pruned/Original) | Accuracy | AUC | PBO | Status | val_year | Key Changes |
|---------|------|---------------------------|----------|-----|-----|--------|----------|------------|
| v9 | 2026-02-25 | 51/93 | 0.7747 | 0.8784 | 0.8 | production | 2025 | Baseline |
| v10 | 2026-02-26 | 32/118 | 0.769 | 0.883 | — | experimental | 2025 | +Boruta, +liquidity, +CUSUM, +network, +exchange flow |
| v11 | 2026-02-27 | 31/129 | 0.8745 | 0.9628 | 0.838 | experimental | 2026 | +2026 data, +max features (129), +DL (ChronosLite, NeuralRegime, iTransformer), +LLM signals, +SVI vol surface, +realized measures |

---

## 7. v12 Retrain Strategy Options

### Conservative Approach (Recommended for v12)
```bash
uv run sibyl train crypto \
  --output-dir models/crypto_v12 \
  --price-interval 1h \
  --val-year 2026 \
  --use-boruta \
  --use-target-permutation \
  --use-tail-augmentation \
  --tft \
  --chronos \
  --neural-regime \
  --itransformer \
  --compute-pbo
```

**Expected Results**:
- Features: ~30-35 pruned from 129
- Accuracy: 0.85-0.90 (slightly better than v11 with more data)
- AUC: 0.95+ (strong signal)
- PBO: 0.80+ (good backtesting stability)
- Training time: ~30-45 minutes (DL experts add time)

### Experimental Approach (Maximum Feature Engineering)
```bash
uv run sibyl train crypto \
  --output-dir models/crypto_v12_max \
  --price-interval 1h \
  --val-year 2026 \
  --use-boruta \
  --use-target-permutation \
  --sample-uniqueness \
  --denoise \
  --use-tail-augmentation \
  --use-frac-diff \
  --tune \
  --tft \
  --chronos \
  --neural-regime \
  --itransformer \
  --use-regime-moe \
  --use-regime-conformal \
  --compute-pbo
```

**Expected Results**:
- Features: ~25-30 pruned from 129+ (hyperparameter tuning may alter base)
- Accuracy: 0.86-0.91 (marginal gain over conservative)
- AUC: 0.96+ (excellent discrimination)
- PBO: 0.75-0.85 (more complex, potential overfitting risk)
- Training time: ~2-3 hours (hyperparameter grid, regime stackers)

---

## 8. Post-Training Validation Checklist

After training completes:

1. **Inspect metrics.json**:
   - Check accuracy ≥0.75, AUC ≥0.85 (minimum thresholds)
   - Confirm n_features < n_features_original (pruning worked)
   - Verify best_iteration < n_estimators (early stopping fired)

2. **Validate Registry Entry**:
   - Add v12 entry to models/registry.json
   - Compare metrics against v9/v10/v11 baseline
   - Document CLI command used

3. **Create Paper Config**:
   - Copy paper_crypto_v11.toml → paper_crypto_v12.toml
   - Update 6 version-specific paths
   - Validate TOML syntax: `uv run sibyl validate --config configs/paper_crypto_v12.toml`

4. **Run Paper Validation**:
   ```bash
   uv run sibyl run --paper --config configs/paper_crypto_v12.toml --domain crypto --duration 24h
   ```
   - Monitor: 1 day of paper trading signals
   - Check: No errors, reasonable trade count, edge metrics

5. **Backtest (Optional)**:
   ```bash
   uv run sibyl backtest crypto --model models/crypto_v12 --start-date 2026-01-01 --end-date 2026-02-27
   ```
   - Compare v12 returns vs v11 baseline
   - Ensure Sharpe > 0, max drawdown reasonable

---

## 9. Troubleshooting

### DL Experts Fail to Train
- PyTorch dependency missing: `pip install torch`
- CUDA unavailable: Trainer falls back to CPU (slow but works)
- Memory error: Reduce batch size via --batch-size flag (if available)

### Feature Count Mismatch at Load()
- Pre-retrain-fix models: Fall back to feature_importance.json keys
- Rebuild feature_importance.json if missing:
  ```python
  from sibyl.domains.crypto.model import CryptoPredictionModel
  model = CryptoPredictionModel("models/crypto_v11")
  importance = dict(zip(model._feature_names, model._xgb_model.feature_importances_))
  # Save to features_importance.json
  ```

### Paper Config Paths Invalid
- Ensure model_dir points to trained directory: `ls models/crypto_v12/model.json`
- Verify log_dir exists: `mkdir -p logs/trading_v12`
- Create checkpoint dir: `mkdir -p data/`

