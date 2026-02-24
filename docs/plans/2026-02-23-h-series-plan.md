# H-Series Implementation Plan: Alpha, Risk, Ensemble, Execution

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task.

**Goal:** 8 phases: vol surface (H1), dollar bars (H2), drawdown prediction (H3), dynamic EVT (H4), TabPFN ensemble (H5), covariance denoising (H6), implementation shortfall (H7), propagator impact (H8).

**Architecture:** Self-contained modules wired via config schema + factory. Mostly independent (H8 depends on H7).

**Tech Stack:** Python 3.13, XGBoost, scipy, numpy, pandas, pyarrow, structlog, typer

---

## Task 1: H1 — Vol Surface Fitting

**Files:**
- Create: `src/sibyl/domains/crypto/vol_surface.py`
- Modify: `src/sibyl/domains/crypto/features/extractor.py`
- Test: `tests/unit/domains/crypto/test_vol_surface.py`

**Design:**

Three dataclasses/classes:

```python
@dataclass
class VolPoint:
    strike: float
    tte_years: float
    iv: float
    log_moneyness: float  # ln(strike / spot)

@dataclass
class SVIParams:
    a: float      # overall variance level
    b: float      # slope of the wings
    rho: float    # rotation (skew direction), -1 < rho < 1
    m: float      # log-moneyness of minimum variance
    sigma: float  # smile width, sigma > 0

class VolSurfaceFitter:
    MIN_STRIKES = 5  # 5 SVI params need >= 5 data points

    def fit(self, options: list[VolPoint], spot: float) -> SVIParams | None: ...
    def interpolate_vol(self, params: SVIParams, log_moneyness: float, tte: float) -> float: ...
    def extract_features(self, params: SVIParams) -> dict[str, float]: ...
```

SVI total variance formula (Gatheral 2004):

```
w(k) = a + b * (rho * (k - m) + sqrt((k - m)**2 + sigma**2))
```

where `k = ln(strike / spot)` (log-moneyness), `w = iv**2 * tte` (total implied variance).

`fit()` uses `scipy.optimize.minimize` (L-BFGS-B) to minimize sum of squared residuals between observed `w` and SVI `w(k)`. Bounds: `a > 0`, `b > 0`, `-1 < rho < 1`, `sigma > 0`. Returns `None` if <5 strikes or optimizer fails to converge.

`extract_features()` derives 5 features from fitted SVI params:

| Feature | Formula | Meaning |
|---------|---------|---------|
| `vol_surface_atm_level` | `a + b * (-rho*m + sqrt(m**2 + sigma**2))` | ATM total variance (evaluate SVI at k=0) |
| `vol_surface_skew` | `b * rho` | Skew slope (negative = downside fear) |
| `vol_surface_curvature` | `b * sqrt(1 - rho**2)` | Smile curvature (convexity of wings) |
| `vol_surface_min_variance_moneyness` | `m` | Log-moneyness of minimum variance |
| `vol_surface_smile_width` | `sigma` | Controls how wide the smile is |

`interpolate_vol()`: evaluate SVI at arbitrary `(k, tte)` and return `sqrt(w / tte)` as implied vol.

**Extractor integration:**

In `CryptoFeatureExtractor._extract_options_features()` (or a new private method), when options chain data is available from `OptionsFetcher`:

```python
# Build VolPoint list from options chain
vol_points = [VolPoint(strike=o["strike"], tte_years=o["tte"], iv=o["iv"],
              log_moneyness=math.log(o["strike"] / spot)) for o in chain]
fitter = VolSurfaceFitter()
params = fitter.fit(vol_points, spot)
features.update(fitter.extract_features(params))  # 5 features or NaN dict
```

Features are NaN when: no options data, <5 strikes, fit fails to converge.

**Key tests (~25):**

```python
# Core SVI formula
def test_svi_formula_at_atm():
    """k=0 evaluates to a + b*(-rho*m + sqrt(m**2 + sigma**2))."""

def test_svi_formula_symmetry_when_rho_zero():
    """rho=0 -> symmetric smile: w(k) == w(-k) for same |k|."""

# Fitting
def test_fit_synthetic_smile():
    """Generate VolPoints from known SVIParams, fit recovers params within 1e-3."""

def test_fit_real_like_skew():
    """Negatively-skewed smile (crypto put skew), verify rho < 0."""

def test_fit_insufficient_strikes():
    """4 strikes -> returns None."""

def test_fit_empty_list():
    """Empty options list -> returns None."""

def test_fit_convergence_failure():
    """Pathological data (all same strike) -> returns None, no exception."""

# Feature extraction
def test_extract_features_from_params():
    """5 features returned, all float, correct keys."""

def test_extract_features_nan_on_none():
    """None params -> dict with 5 NaN values."""

def test_atm_level_increases_with_a():
    """Higher 'a' -> higher vol_surface_atm_level."""

def test_skew_sign_matches_rho():
    """rho < 0 -> vol_surface_skew < 0."""

def test_curvature_positive():
    """Curvature b*sqrt(1-rho^2) always >= 0."""

# Interpolation
def test_interpolate_vol_at_data_points():
    """Fit -> interpolate at original strikes, error < 0.5% of IV."""

def test_interpolate_vol_extrapolation():
    """Extrapolate beyond data range, returns finite positive value."""

# Edge cases
def test_log_moneyness_calculation():
    """spot=100, strike=110 -> k = ln(1.1) ~ 0.0953."""

def test_nan_iv_in_input():
    """VolPoints with NaN iv are filtered before fit."""

def test_negative_iv_rejected():
    """Negative IV values filtered out."""

def test_zero_tte_handled():
    """tte_years=0 -> point excluded (division by zero in w)."""

def test_extreme_moneyness():
    """Deep OTM/ITM strikes (k > 2) still produce finite SVI values."""

def test_all_same_iv():
    """Flat smile -> b ~ 0, fit succeeds with near-zero curvature."""

# Integration
def test_extractor_includes_vol_surface_features():
    """Full extractor with mock options chain includes 5 vol_surface_* keys."""

def test_extractor_nan_without_options():
    """No options data -> 5 vol_surface_* features are NaN."""

def test_feature_names_stable():
    """Feature names match expected list for downstream column consistency."""
```

**Config:** No config changes needed. SVI fit is automatic when options data is present.

**Registry:** Update `vol-surface-fitting` status: `proposed` -> `implemented`

---

## Task 2: H2 — Volume/Dollar Bars

**Files:**
- Create: `src/sibyl/domains/crypto/data/bar_aggregators.py`
- Modify: `src/sibyl/domains/crypto/data/store.py`, `src/sibyl/domains/crypto/features/extractor.py`, `src/sibyl/domains/crypto/trainer.py`
- Test: `tests/unit/domains/crypto/data/test_bar_aggregators.py`

**Design:**

```python
@dataclass
class Trade:
    timestamp: float   # epoch seconds
    price: float
    amount: float      # base asset quantity
    direction: str     # "buy" or "sell"

@dataclass
class AggregatedBar:
    start_ts: float
    end_ts: float
    open: float
    high: float
    low: float
    close: float
    volume: float
    dollar_volume: float
    n_trades: int
    buy_volume_pct: float  # fraction of volume from buy-side trades

class DollarBarAggregator:
    def __init__(self, threshold_usd: float = 1_000_000):
        self._threshold = threshold_usd
        self._buffer: list[Trade] = []
        self._cumulative_dollar_vol: float = 0.0

    def process_trades(self, trades: list[Trade]) -> list[AggregatedBar]:
        """Accumulate trades, emit a bar each time cumulative dollar volume >= threshold."""
        bars = []
        for trade in trades:
            dollar_val = trade.price * trade.amount
            self._buffer.append(trade)
            self._cumulative_dollar_vol += dollar_val
            if self._cumulative_dollar_vol >= self._threshold:
                bars.append(self._emit_bar())
        return bars

    def _emit_bar(self) -> AggregatedBar:
        """Build OHLCV bar from buffer, reset accumulator."""
        # ... compute open/high/low/close/volume/buy_volume_pct from self._buffer
        # reset self._buffer = [], self._cumulative_dollar_vol = 0.0

class VolumeBarAggregator:
    def __init__(self, threshold_contracts: float = 100.0):
        self._threshold = threshold_contracts
        # Same pattern as DollarBarAggregator but accumulates amount, not dollar_vol
```

Key design decisions:
- Buffer carries over between `process_trades()` calls (streaming-friendly)
- Partial bars at end of input are NOT emitted (remain in buffer)
- `buy_volume_pct = sum(amount for t if t.direction == "buy") / total_volume`

**Feature derivation (4 features, training-time only):**

Computed from a `list[AggregatedBar]` in the trainer/extractor:

```python
def compute_dollar_bar_features(bars: list[AggregatedBar]) -> dict[str, float]:
    durations = [b.end_ts - b.start_ts for b in bars]
    returns = [math.log(bars[i].close / bars[i-1].close) for i in range(1, len(bars))]
    return {
        "dollar_bar_duration_var": np.var(durations) if len(durations) > 1 else float("nan"),
        "dollar_bar_volume_clock": (np.mean([b.n_trades for b in bars]) / np.mean(durations))
                                   if np.mean(durations) > 0 else float("nan"),
        "dollar_bar_return_autocorr": np.corrcoef(returns[:-1], returns[1:])[0, 1]
                                      if len(returns) > 2 else float("nan"),
        "dollar_bar_buy_imbalance": np.mean([b.buy_volume_pct for b in bars]),
    }
```

| Feature | Meaning |
|---------|---------|
| `dollar_bar_duration_var` | Variance of bar durations -- higher = more irregular information arrival |
| `dollar_bar_volume_clock` | Trades per second in volume time -- information processing speed |
| `dollar_bar_return_autocorr` | Lag-1 return autocorrelation in volume time -- mean reversion/momentum |
| `dollar_bar_buy_imbalance` | Mean buy fraction -- sustained directional order flow |

**CryptoDataStore extension:**

```python
# In CryptoDataStore:
def save_trades(self, asset: str, trades: list[Trade]) -> None:
    """Save raw trade ticks to parquet."""
    # Convert to DataFrame, write to {data_dir}/trades/{asset}_trades.parquet

def load_trades(self, asset: str) -> list[Trade] | None:
    """Load raw trade ticks from parquet. Returns None if file missing."""

def save_dollar_bars(self, asset: str, bars: list[AggregatedBar]) -> None:
    """Save aggregated dollar bars to parquet."""

def load_dollar_bars(self, asset: str) -> list[AggregatedBar] | None:
    """Load aggregated dollar bars from parquet."""
```

**Trainer integration:**

In `CryptoTrainer._build_features()`, after loading OHLCV features:

```python
if self.store.load_dollar_bars(asset) is not None:
    bars = self.store.load_dollar_bars(asset)
    bar_features = compute_dollar_bar_features(bars)
    # Merge bar_features into feature DataFrame (training-time only)
```

**Key tests (~30):**

```python
# Dollar bar aggregation
def test_dollar_bar_threshold_basic():
    """3 trades totaling $2M with $1M threshold -> 2 bars."""

def test_dollar_bar_exact_threshold():
    """Cumulative dollar vol exactly equals threshold -> emit bar."""

def test_dollar_bar_single_large_trade():
    """One trade > threshold -> 1 bar."""

def test_dollar_bar_buffer_carries_over():
    """Call process_trades twice: first below threshold (0 bars), second crosses (1 bar with carryover)."""

def test_dollar_bar_empty_trades():
    """Empty list -> empty list, no error."""

def test_dollar_bar_ohlcv_correctness():
    """Verify O=first.price, H=max, L=min, C=last.price, V=sum(amount)."""

def test_dollar_bar_buy_volume_pct():
    """3 buys (1 unit each) + 1 sell (1 unit) -> buy_volume_pct = 0.75."""

def test_dollar_bar_dollar_volume():
    """dollar_volume = sum(price * amount) for trades in bar."""

def test_dollar_bar_n_trades():
    """n_trades counts trades in each bar."""

def test_dollar_bar_timestamps():
    """start_ts = first trade, end_ts = last trade in bar."""

# Volume bar aggregation
def test_volume_bar_threshold():
    """Trades totaling 250 contracts with 100 threshold -> 2 bars."""

def test_volume_bar_buffer_carries_over():
    """Same carry-over semantics as dollar bars."""

# Feature derivation
def test_feature_duration_var():
    """Known bar durations [10, 20, 10] -> var = 22.22..."""

def test_feature_volume_clock():
    """Known n_trades and durations -> correct ratio."""

def test_feature_return_autocorr_positive():
    """Trending prices -> positive autocorrelation."""

def test_feature_return_autocorr_negative():
    """Mean-reverting prices -> negative autocorrelation."""

def test_feature_buy_imbalance():
    """All buys -> 1.0, all sells -> 0.0, mixed -> intermediate."""

def test_feature_insufficient_bars():
    """< 3 bars -> autocorr is NaN (need 2+ returns for lag-1)."""

def test_feature_single_bar():
    """1 bar -> duration_var=NaN, autocorr=NaN, clock/imbalance still valid-ish."""

# Store round-trip
def test_store_save_load_trades(tmp_path):
    """Save trades to parquet, load back, verify equality."""

def test_store_save_load_dollar_bars(tmp_path):
    """Save bars to parquet, load back, verify equality."""

def test_store_load_missing_trades(tmp_path):
    """Load non-existent trades file -> returns None."""

def test_store_load_missing_bars(tmp_path):
    """Load non-existent bars file -> returns None."""

# Edge cases
def test_zero_price_trade():
    """price=0 -> dollar_val=0, doesn't count toward threshold."""

def test_zero_amount_trade():
    """amount=0 -> ignored in volume calculations."""

def test_negative_price_rejected():
    """Negative price raises ValueError or is filtered."""

def test_all_same_timestamp():
    """All trades at t=0 -> bar duration = 0, features handle gracefully."""

def test_very_small_threshold():
    """threshold=1 -> every trade is its own bar."""

def test_mixed_directions():
    """Interleaved buy/sell trades -> correct buy_volume_pct per bar."""
```

**Config:** No config changes needed. Training-time feature, computed when dollar bar data exists.

**Registry:** Update `volume-dollar-bars` status: `proposed` -> `implemented`

---

## Task 3: H3 — Drawdown Predictor

**Files:**
- Create: `src/sibyl/risk/drawdown_predictor.py`
- Modify: `src/sibyl/risk/manager.py`, `src/sibyl/config/schema.py`, `src/sibyl/cli/factory.py`
- Test: `tests/unit/risk/test_drawdown_predictor.py`

**Design:**

```python
@dataclass
class DrawdownPredictorConfig:
    enabled: bool = False
    target_drawdown_pct: float = 0.05       # Predict P(DD > 5%)
    forecast_horizon_days: int = 7
    min_training_days: int = 30             # Don't predict until we have 30 days of data
    retrain_interval_days: int = 7          # Retrain weekly
    threshold: float = 0.5                  # P > 0.5 -> scale Kelly
    max_kelly_scale: float = 1.0            # Scale when P <= threshold
    min_kelly_scale: float = 0.3            # Floor when P is high

@dataclass
class DrawdownMetrics:
    """Feature snapshot for drawdown prediction (one per day)."""
    win_rate_30d: float
    realized_vol_30d: float
    consecutive_losses: int
    vpin_toxicity: float        # 0.0 if VPIN not enabled
    hmm_regime: int             # 0=bull, 1=neutral, 2=bear
    max_dd_7d: float            # Max drawdown over trailing 7 days
    sharpe_7d: float
    sortino_7d: float

class DrawdownPredictor:
    def __init__(self, config: DrawdownPredictorConfig):
        self._config = config
        self._history: list[DrawdownMetrics] = []
        self._model: XGBClassifier | None = None
        self._last_train_day: int = 0

    def update(self, metrics: DrawdownMetrics) -> None:
        """Append daily feature snapshot. Auto-retrains when interval reached."""
        self._history.append(metrics)
        if len(self._history) >= self._config.min_training_days:
            days_since = len(self._history) - self._last_train_day
            if self._model is None or days_since >= self._config.retrain_interval_days:
                self.train()

    def predict(self) -> float:
        """P(drawdown > target in next H days). Returns 0.0 if model not trained."""
        if self._model is None or len(self._history) < self._config.min_training_days:
            return 0.0
        X = self._metrics_to_array(self._history[-1])
        return float(self._model.predict_proba(X)[0, 1])

    def kelly_scale(self) -> float:
        """Scaling factor for Kelly fraction. 1.0 = no adjustment."""
        if not self._config.enabled:
            return 1.0
        p = self.predict()
        if p <= self._config.threshold:
            return self._config.max_kelly_scale
        # Linear interpolation from max_scale to min_scale as p goes threshold -> 1.0
        t = (p - self._config.threshold) / (1.0 - self._config.threshold)
        return self._config.max_kelly_scale - t * (self._config.max_kelly_scale - self._config.min_kelly_scale)

    def train(self) -> None:
        """Fit XGBClassifier on accumulated history with look-ahead labels."""
        H = self._config.forecast_horizon_days
        # Build X, y from history[:-H]
        # Label: for day t, y=1 if max drawdown in [t+1..t+H] > target_drawdown_pct
        # Model: XGBClassifier(n_estimators=50, max_depth=3, scale_pos_weight=auto)
        self._last_train_day = len(self._history)

    def save(self, path: str) -> None: ...
    def load(self, path: str) -> None: ...

    @staticmethod
    def _metrics_to_array(m: DrawdownMetrics) -> np.ndarray:
        """Convert DrawdownMetrics to 2D array for XGBoost."""
        return np.array([[m.win_rate_30d, m.realized_vol_30d, m.consecutive_losses,
                          m.vpin_toxicity, m.hmm_regime, m.max_dd_7d, m.sharpe_7d,
                          m.sortino_7d]])
```

**Label construction** (inside `train()`):

```python
# For each day t in range(len(history) - H):
#   future_returns = [daily_return(history[t+1]), ..., daily_return(history[t+H])]
#   cumulative = np.cumprod(1 + np.array(future_returns)) - 1
#   max_dd = abs(min(cumulative - np.maximum.accumulate(cumulative)))
#   y[t] = 1 if max_dd > target_drawdown_pct else 0
```

Note: daily return is derived from consecutive `max_dd_7d` and `realized_vol_30d` -- or better, the predictor should also store daily PnL in the metrics. Simplest: use `sharpe_7d * realized_vol_30d / sqrt(252)` as a proxy for daily return, or add a `daily_pnl_pct` field to `DrawdownMetrics`.

**Integration (NOT a risk layer):**

The `DrawdownPredictor` is NOT inserted into the 6-layer risk hierarchy. Instead:

```python
# In factory.py:
if risk_cfg.enable_drawdown_predictor:
    dd_predictor = DrawdownPredictor(DrawdownPredictorConfig(
        enabled=True,
        target_drawdown_pct=risk_cfg.drawdown_target_pct,
        forecast_horizon_days=risk_cfg.drawdown_forecast_days,
        min_kelly_scale=risk_cfg.drawdown_kelly_min_scale,
    ))
else:
    dd_predictor = None

# Pass to DirectionalStrategy:
strategy = DirectionalStrategy(config=..., drawdown_predictor=dd_predictor)
```

```python
# In DirectionalStrategy.generate_signal():
kelly = self._compute_kelly(edge, odds)
if self._drawdown_predictor is not None:
    kelly *= self._drawdown_predictor.kelly_scale()
```

**Config additions to `RiskConfig`:**

```python
# Add to RiskConfig dataclass:
enable_drawdown_predictor: bool = False
drawdown_target_pct: float = 0.05
drawdown_forecast_days: int = 7
drawdown_kelly_min_scale: float = 0.3
```

**Key tests (~30):**

```python
# Core prediction
def test_predict_insufficient_data():
    """< min_training_days history -> predict() returns 0.0."""

def test_predict_after_training():
    """Feed 50 days of data, predict() returns float in [0, 1]."""

def test_update_accumulates_metrics():
    """Each update() call grows history by 1."""

def test_auto_retrain_on_interval():
    """After retrain_interval_days updates, model is retrained."""

# Kelly scaling
def test_kelly_scale_disabled():
    """config.enabled=False -> kelly_scale() always 1.0."""

def test_kelly_scale_low_risk():
    """P=0.1 (< threshold=0.5) -> scale = 1.0."""

def test_kelly_scale_high_risk():
    """P=1.0 -> scale = min_kelly_scale = 0.3."""

def test_kelly_scale_at_threshold():
    """P exactly at threshold -> scale = max_kelly_scale."""

def test_kelly_scale_linear_interpolation():
    """P=0.75, threshold=0.5 -> scale = 0.65 (midpoint between 1.0 and 0.3)."""

# Label construction
def test_label_construction_clear_drawdown():
    """Synthetic data with obvious 10% drawdown in window -> label=1."""

def test_label_construction_no_drawdown():
    """Monotonically increasing returns -> all labels=0."""

def test_label_construction_boundary():
    """Drawdown exactly at target_drawdown_pct -> label=1 (>=)."""

# Model
def test_train_with_all_positive_labels():
    """All drawdown periods -> model trains without error (degenerate but valid)."""

def test_train_with_all_negative_labels():
    """No drawdowns -> model trains, predicts ~0 probability."""

def test_train_xgb_params():
    """Verify n_estimators=50, max_depth=3 are used."""

# Persistence
def test_save_load_round_trip(tmp_path):
    """Train, save, load -> predict() returns same value."""

def test_load_missing_file():
    """Load from non-existent path -> raises FileNotFoundError or returns gracefully."""

# Factory wiring
def test_factory_creates_predictor_when_enabled():
    """enable_drawdown_predictor=True in config -> predictor passed to strategy."""

def test_factory_skips_predictor_when_disabled():
    """enable_drawdown_predictor=False -> strategy receives None predictor."""

# Edge cases
def test_single_day_history():
    """1 day of data -> predict returns 0.0."""

def test_nan_metrics_handled():
    """DrawdownMetrics with NaN fields -> XGBoost handles natively."""

def test_all_zeros_metrics():
    """All-zero feature snapshot -> predict returns valid float."""

def test_consecutive_losses_high():
    """consecutive_losses=50 -> model can handle large int."""

def test_hmm_regime_values():
    """Regime values 0, 1, 2 all accepted."""

def test_metrics_to_array_shape():
    """_metrics_to_array returns shape (1, 8)."""

def test_retrain_resets_counter():
    """After retrain, _last_train_day is updated."""

def test_predict_proba_column():
    """predict_proba[:, 1] is the positive class (drawdown happening)."""

def test_no_model_no_crash():
    """kelly_scale() before any training -> returns 1.0 safely."""

def test_horizon_longer_than_history():
    """forecast_horizon > len(history) -> train handles gracefully (skip or fewer samples)."""
```

**Registry:** Update `drawdown-prediction` status: `proposed` -> `implemented`

---

## Task 4: H4 — Dynamic POT-EVT

**Files:**
- Modify: `src/sibyl/risk/tail_risk.py`
- Modify: `src/sibyl/cli/factory.py`
- Test: `tests/unit/risk/test_tail_risk.py` (add to existing)

**Design:**

Extend existing `TailRiskConfig`:

```python
@dataclass
class TailRiskConfig:
    # ... existing fields unchanged ...
    cvar_confidence: float = 0.95
    threshold_quantile: float = 0.90
    min_observations: int = 30
    elevated_cvar_cents: int = 5000
    extreme_cvar_cents: int = 10000
    equity_cents: int = 100_000
    window_days: int = 60

    # NEW: dynamic refit parameters
    refit_interval_trades: int = 50        # Only refit every N update() calls
    ewma_halflife_days: float = 30.0       # Exponential decay halflife (0 = uniform)
    min_refit_observations: int = 30       # Skip refit if fewer obs than this
```

Extend `TailRiskEstimator`:

```python
class TailRiskEstimator:
    # ... existing fit(), var(), cvar() unchanged ...

    def fit_weighted(self, daily_returns: list[float],
                     timestamps: list[float] | None = None) -> None:
        """GPD fit with EWMA sample weights.

        Weights: w_i = exp(-ln(2) * age_days / halflife)
        where age_days = (max_timestamp - timestamp_i) / 86400.

        If timestamps is None, assumes consecutive days (age = n-1-i).
        Falls back to uniform weights if halflife <= 0.
        """
        weights = self._compute_weights(len(daily_returns), self._halflife, timestamps)
        # Apply weights to the POT selection:
        # 1. Compute threshold as weighted quantile of losses
        # 2. Select exceedances above threshold
        # 3. Fit GPD to exceedances using weighted MLE (scipy genpareto.fit with floc=0)
        # Note: scipy genpareto.fit doesn't support weights natively --
        #   use bootstrap resampling with weights, or weighted-quantile threshold + unweighted GPD fit
        #   Pragmatic approach: use weights only for threshold selection,
        #   then fit GPD on the (unweighted) exceedances above weighted threshold.

    @staticmethod
    def _compute_weights(n: int, halflife: float,
                         timestamps: list[float] | None = None) -> np.ndarray:
        """Exponential decay weights, most recent = largest.

        Returns array of length n summing to 1.0.
        """
        if halflife <= 0 or n <= 1:
            return np.ones(n) / n
        if timestamps is not None:
            ts = np.array(timestamps)
            age_days = (ts[-1] - ts) / 86400.0
        else:
            age_days = np.arange(n - 1, -1, -1, dtype=float)
        raw = np.exp(-np.log(2) * age_days / halflife)
        return raw / raw.sum()
```

Extend `CVaRGate`:

```python
class CVaRGate:
    def __init__(self, config: TailRiskConfig):
        # ... existing init ...
        self._refit_interval = config.refit_interval_trades
        self._ewma_halflife = config.ewma_halflife_days
        self._min_refit_obs = config.min_refit_observations
        self._trade_count: int = 0
        self._timestamps: list[float] = []

    def update(self, daily_returns: list[float],
               timestamps: list[float] | None = None) -> None:
        """Store returns, refit only every refit_interval calls."""
        self._daily_returns = daily_returns  # or extend existing buffer
        if timestamps is not None:
            self._timestamps = timestamps
        self._trade_count += 1

        if self._trade_count % self._refit_interval != 0:
            return  # Skip refit this cycle

        if len(daily_returns) < self._min_refit_obs:
            return  # Not enough data to refit

        if self._ewma_halflife > 0:
            self._estimator.fit_weighted(daily_returns, self._timestamps or None)
        else:
            self._estimator.fit(daily_returns)
```

**Factory wiring:**

In `factory.py`, pass the new config fields through when constructing `TailRiskConfig`:

```python
tail_config = TailRiskConfig(
    # ... existing fields from risk_cfg ...
    refit_interval_trades=risk_cfg.cvar_refit_interval,
    ewma_halflife_days=risk_cfg.cvar_ewma_halflife_days,
)
```

**Config additions to `RiskConfig`:**

```python
# Add to RiskConfig:
cvar_refit_interval: int = 50
cvar_ewma_halflife_days: float = 30.0
```

**Key tests (~20, added to existing `test_tail_risk.py`):**

```python
# EWMA weights
def test_compute_weights_uniform_when_halflife_zero():
    """halflife=0 -> all weights equal = 1/n."""

def test_compute_weights_sum_to_one():
    """Weights always sum to 1.0 regardless of halflife."""

def test_compute_weights_most_recent_largest():
    """Last element has largest weight."""

def test_compute_weights_decay_rate():
    """With halflife=30, weight at 30 days ago = 0.5 * weight at day 0."""

def test_compute_weights_with_timestamps():
    """Explicit timestamps (non-uniform spacing) produce correct age-based weights."""

def test_compute_weights_single_observation():
    """n=1 -> weight = [1.0]."""

# Weighted fitting
def test_fit_weighted_recent_bias():
    """Calm period then volatile period: fit_weighted CVaR > fit() CVaR
    (recent volatile returns have higher weight)."""

def test_fit_weighted_old_bias():
    """Volatile then calm: fit_weighted CVaR < fit() CVaR
    (recent calm returns dominate)."""

def test_fit_weighted_equals_fit_when_uniform():
    """halflife=0 -> fit_weighted produces same CVaR as fit() (within tolerance)."""

def test_fit_weighted_insufficient_data():
    """< min_observations returns without fitting (existing estimator unchanged)."""

# Refit interval
def test_refit_interval_skips_intermediate():
    """update() called 10 times with interval=10: refits only on call 10."""

def test_refit_interval_one():
    """interval=1 -> refits every single call."""

def test_refit_interval_counter_increments():
    """_trade_count increases by 1 per update() call."""

def test_refit_skipped_below_min_observations():
    """Even at refit interval, skip if len(returns) < min_refit_observations."""

# Dynamic adaptation
def test_dynamic_cvar_adapts_to_volatile_regime():
    """Feed 60 calm returns, then 30 volatile returns: CVaR after second refit > first."""

def test_dynamic_cvar_adapts_to_calm_regime():
    """Feed 60 volatile returns, then 30 calm returns: CVaR decreases after refit."""

def test_cvar_gate_check_uses_latest_fit():
    """After dynamic refit with higher vol, gate scales signal more aggressively."""

# Edge cases
def test_all_zero_returns():
    """All returns = 0 -> no exceedances, CVaR stays at previous or default."""

def test_single_extreme_loss():
    """One -50% return among 49 zeros -> CVaR reflects the extreme."""

def test_timestamps_non_monotonic():
    """Out-of-order timestamps -> weights still computed correctly (based on age from max)."""
```

**Registry:** Update `dynamic-pot-evt` status: `proposed` -> `implemented`

---

## Task 5: H5 — TabPFN Ensemble Member

**Files:**
- Create: `src/sibyl/learning/tabpfn_expert.py`
- Modify: `src/sibyl/domains/crypto/model.py`, `src/sibyl/domains/crypto/trainer.py`
- Test: `tests/unit/learning/test_tabpfn_expert.py`

**Design:**
- `TabPFNExpert` class:
  - `__init__(n_ensemble: int = 16)` — wraps TabPFNClassifier
  - `fit(X: np.ndarray, y: np.ndarray) → None` — fit on training data (fast: in-context learning)
  - `predict_proba(X: np.ndarray) → np.ndarray` — return P(Y=1) for each row
  - `predict_single(features: dict[str, float], feature_names: list[str]) → float` — single prediction (for live use)
  - `save(path) / load(path)` — save training data (TabPFN doesn't have traditional model weights — it needs the training set for in-context prediction)
- Graceful degradation: if `tabpfn` not installed, class raises `ImportError` on instantiation. DirichletStacker skips missing experts.
- Integration into CryptoPredictionModel:
  - Add `tabpfn_expert: TabPFNExpert | None` attribute
  - In `predict()`, if tabpfn_expert exists: call `predict_single(features)` → add "tabpfn" to stacker expert_probs
  - DirichletStacker expert_names becomes `["ml", "bs", "catboost", "tabpfn"]` when TabPFN available
- Trainer: fit TabPFNExpert on val_cal split, save alongside model artifacts

**Key tests (~25):**
- `test_fit_and_predict_synthetic` — fit on linearly separable data, predict correctly
- `test_predict_proba_range` — all outputs in [0, 1]
- `test_predict_single_matches_batch` — single vs batch consistency
- `test_save_load_round_trip` — persistence
- `test_graceful_import_error` — mock tabpfn as unavailable, verify ImportError
- `test_stacker_with_tabpfn` — DirichletStacker with 4 experts combines correctly
- `test_stacker_without_tabpfn` — 3 experts still works
- `test_model_integration` — CryptoPredictionModel uses tabpfn when available
- Plus ~17 edge cases (NaN features, empty training set, single class)

**Config:** No config changes (TabPFN is auto-detected based on installation + model artifacts)

**Registry:** Update `tabpfn-ensemble` → status: implemented

---

## Task 6: H6 — Covariance Denoising

**Files:**
- Create: `src/sibyl/trading/covariance_denoising.py`
- Modify: `src/sibyl/trading/portfolio_allocator.py`
- Test: `tests/unit/trading/test_covariance_denoising.py`

**Design:**
- `denoise_covariance(cov: np.ndarray, n_observations: int) → np.ndarray`:
  - Compute eigenvalues λ and eigenvectors V of cov
  - Marchenko-Pastur upper bound: `λ+ = σ²(1 + √(p/n))²` where p = n_features, n = n_observations, σ² = median(λ) (robust noise estimate)
  - Replace eigenvalues below λ+ with their mean (noise averaging)
  - Reconstruct: `V @ diag(λ_denoised) @ V.T`
  - Ensure positive semi-definite (clip eigenvalues ≥ 1e-10)
- `detone_covariance(cov: np.ndarray, n_remove: int = 1) → np.ndarray`:
  - Remove top n_remove eigenvalues (market factor) to isolate idiosyncratic structure
  - Useful for correlation-based allocation (optional, not wired by default)
- Integration into BlackLittermanAllocator:
  - `update_from_tracker()` calls `denoise_covariance(raw_cov, n_obs)` before storing in `self._cov`
  - Only denoise when n_observations > n_features (otherwise MP doesn't apply)

**Key tests (~25):**
- `test_denoise_identity` — identity matrix unchanged (all eigenvalues = 1, well above noise)
- `test_denoise_random_noise` — random matrix → eigenvalues clipped to noise average
- `test_denoise_preserves_signal` — matrix with 1 large eigenvalue + noise → large eigenvalue preserved
- `test_positive_semidefinite` — output has no negative eigenvalues
- `test_mp_upper_bound_formula` — verify λ+ calculation for known p, n, σ²
- `test_detone_removes_market_factor` — top eigenvalue removed, rest preserved
- `test_insufficient_observations` — returns raw cov when n_obs <= p
- `test_allocator_integration` — BlackLittermanAllocator uses denoised cov
- Plus ~17 edge cases (2x2, singular, all zeros, negative eigenvalue input)

**Config additions to `PortfolioAllocatorConfig`:** `denoise_covariance: bool = True`

**Registry:** Update `covariance-denoising` → status: implemented

---

## Task 7: H7 — Implementation Shortfall Tracker

**Files:**
- Create: `src/sibyl/monitoring/implementation_shortfall.py`
- Modify: `src/sibyl/monitoring/trade_logger.py`, `src/sibyl/cli/__init__.py`, `src/sibyl/cli/factory.py`
- Test: `tests/unit/monitoring/test_implementation_shortfall.py`

**Design:**
- `Benchmark` dataclass: signal_time (float epoch), mid_price_cents (int), best_bid_cents (int), best_ask_cents (int), spread_cents (int)
- `FillRecord` dataclass: fill_time (float epoch), fill_price_cents (int), quantity (int), side (str), contract_id (str)
- `ShortfallResult` dataclass: delay_bps (float), impact_bps (float), opportunity_bps (float, optional), total_bps (float), delay_seconds (float)
  - delay_bps = (vwap_at_fill - mid_at_signal) / mid_at_signal × 10000 (for buys, negate for sells)
  - impact_bps = (fill_price - vwap_at_fill) / vwap_at_fill × 10000
  - opportunity_bps = filled after settlement comparison (set later)
  - total_bps = delay_bps + impact_bps
- `ImplementationShortfallTracker` class:
  - `__init__()` — tracks pending benchmarks and completed shortfall records
  - `record_benchmark(contract_id: str, side: str, benchmark: Benchmark) → None` — called at signal time
  - `record_fill(contract_id: str, fill: FillRecord) → None` — called at fill, computes shortfall
  - `get_stats() → ShortfallStats` — aggregate: mean_total_bps, mean_delay_seconds, mean_impact_bps, n_fills
  - `get_history() → list[ShortfallResult]`
  - `save(path) / load(path)` — JSON persistence
- TradeLogger extension:
  - `log_benchmark(contract_id, side, benchmark)` — new method, JSONL event type "benchmark"
  - Modify `log_signal()` to also capture benchmark if orderbook available
- CLI: `sibyl execution-report` command — reads trade logs, computes aggregate shortfall stats, prints table
- Factory: create ImplementationShortfallTracker, pass to TradeExecutor (records benchmark on signal, fill on execution)

**Key tests (~30):**
- `test_basic_shortfall_buy` — buy at 52 vs signal mid=50 → positive impact
- `test_basic_shortfall_sell` — sell at 48 vs signal mid=50 → positive impact
- `test_delay_cost_calculation` — known delay with price drift
- `test_impact_cost_calculation` — fill worse than arrival
- `test_total_is_sum` — total_bps = delay_bps + impact_bps
- `test_no_benchmark_no_crash` — fill without prior benchmark → skip gracefully
- `test_stats_aggregation` — multiple fills → correct means
- `test_save_load_round_trip` — persistence
- `test_logger_benchmark_event` — verify JSONL event format
- Plus ~21 edge cases (zero delay, exact mid fill, large spread, 1-cent prices)

**Config:** No config changes (always-on monitoring, no gate/filter behavior)

**Registry:** Update `implementation-shortfall` → status: implemented

---

## Task 8: H8 — Propagator Impact Model

**Files:**
- Create: `src/sibyl/execution/propagator_model.py`
- Modify: `src/sibyl/execution/trade_executor.py`
- Test: `tests/unit/execution/test_propagator_model.py`

**Design:**
- `PropagatorConfig` dataclass: eta=1.0, delta=0.5, gamma=0.5, min_calibration_fills=20, recalibrate_interval=100
- `PropagatorModel` class:
  - Bouchaud transient impact: `G(v, t) = η × v^δ × t^(-γ)` where v = order size (fraction of ADV), t = time since order (seconds), γ = decay exponent
  - `__init__(config: PropagatorConfig)`
  - `predict_impact_bps(order_size_frac: float, time_horizon_seconds: float = 60.0) → float` — expected market impact in bps
  - `calibrate(shortfall_history: list[ShortfallResult], fills: list[FillRecord]) → None` — OLS on log-log: `log(impact) = log(η) + δ*log(v) + γ*log(t)`. Updates eta, delta, gamma.
  - `save(path) / load(path)` — JSON persistence
- `PropagatorCostModel(DynamicCostModel)` — extends DynamicCostModel:
  - `__init__(..., propagator: PropagatorModel)`
  - Override `estimate_slippage()` to use propagator prediction when available, fall back to linear model when not calibrated
  - `per_side_cost_with_propagator(price_cents, order_size_frac, time_horizon) → int`
- Factory: if propagator model file exists in model dir, load and inject into DynamicCostModel

**Key tests (~25):**
- `test_predict_impact_basic` — known params, known size → expected bps
- `test_impact_increases_with_size` — larger v → larger impact
- `test_impact_decreases_with_time` — larger t → smaller impact (transient decay)
- `test_calibrate_recovers_params` — generate synthetic data from known params, calibrate → recover within tolerance
- `test_calibrate_insufficient_data` — <min_fills → no update (keeps defaults)
- `test_propagator_cost_model_uses_propagator` — verify cost estimate uses propagator
- `test_propagator_cost_model_fallback` — uncalibrated → falls back to linear
- `test_save_load_round_trip` — persistence
- Plus ~17 edge cases (zero size, zero time, negative values, extreme params)

**Config additions to `DirectionalStrategyConfig`:** `use_propagator_model: bool = False`

**Registry:** Update `propagator-impact-model` → status: implemented

---

## Summary

| Task | Phase | New Files | Modified | Tests | Est. LOC |
|------|-------|-----------|----------|-------|----------|
| 1 | H1 Vol Surface | 1 | 1 | ~25 | ~350 |
| 2 | H2 Dollar Bars | 1 | 3 | ~30 | ~500 |
| 3 | H3 DD Predictor | 1 | 3 | ~30 | ~500 |
| 4 | H4 Dynamic EVT | 0 | 2 | ~20 | ~200 |
| 5 | H5 TabPFN | 1 | 2 | ~25 | ~350 |
| 6 | H6 Cov Denoise | 1 | 1 | ~25 | ~300 |
| 7 | H7 Impl Shortfall | 1 | 3 | ~30 | ~500 |
| 8 | H8 Propagator | 1 | 1 | ~25 | ~400 |
| **Total** | | **7 new** | **16 mod** | **~210** | **~3,100** |

## Verification (per task)

```bash
.venv/bin/pytest tests/ -q                            # All tests pass
uv run ruff check src/ tests/                         # 0 lint errors
```
