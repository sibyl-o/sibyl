# Proposed Registry Items: Integration Point Analysis

**Analysis Date**: 2026-02-27 (Session continuation)  
**Context**: READ-ONLY exploration of integration points for 6 proposed registry items  
**Status**: Exploration complete, waiting for user direction on implementation plan

---

## 1. Thompson Selector (Discounted Thompson)

### Current Implementation
- `src/sibyl/trading/thompson_selector.py` (260 lines)
- StrategyArm: tracks (alpha, beta) Beta posteriors per strategy
- select(): samples from all posteriors, returns strategy with highest sample value
- update(strategy_name, reward): increments alpha on win, beta on loss
- SettlementBus subscriber: on_settlement() looks up strategy via _contract_strategy mapping, binary reward (realized_pnl_cents > 0)

### Integration Point for Discounted Thompson
- **Where**: StrategyArm.sample() and update() methods
- **How**: Apply γ^t decay to historical observations
  - Option A: Decay alpha/beta directly: `alpha_effective = alpha * γ^t`, `beta_effective = beta * γ^t`
  - Option B: Maintain separate discount factor in StrategyArm, apply during sample/update
- **Configuration**: Add `discount_factor_gamma: float = 0.995` to ThompsonConfig
- **Dependency**: Time tracking (need update timestamp in on_settlement callback to compute t)

### Rationale
Addresses non-stationarity in strategy performance during market regime changes. Historical wins/losses decay in influence, allowing quick adaptation to new market conditions.

---

## 2. Favorite-Longshot Bias

### Current Implementation Status
**PARTIALLY IMPLEMENTED** in `src/sibyl/trading/directional.py` (lines 70, 115-128)

```python
DirectionalConfig:
  longshot_threshold_cents=15, longshot_edge_multiplier=2.0  # <15¢ require 2x edge
  favorite_threshold_cents=85, favorite_edge_multiplier=0.6  # >85¢ accept 0.6x edge
  yes_lowprice_threshold_cents=10, yes_lowprice_edge_multiplier=2.5
  no_highprice_threshold_cents=90, no_highprice_edge_multiplier=0.5
```

### Integration Point
- **Where**: DirectionalStrategy._compute_effective_min_edge(market_price_cents, candidate_side)
- **Current Logic**: 
  - Longshot (<15¢): multiply min_edge by 2.0 (require stronger conviction)
  - Favorite (>85¢): multiply min_edge by 0.6 (accept weaker conviction)
  - YES at very low price (<10¢): multiply by 2.5
  - NO at very high price (>90¢): multiply by 0.5
- **Signal Filtering**: _compute_signal() at line 579 gates emission by effective_min_edge vs gross_edge_cents
- **Regime Scaling**: After effective_min_edge computed, RegimeExecutionTactics.adjust() applies regime multiplier (lines 584-587)

### Enhancement Opportunity
Currently price-bucket dependent multipliers are static. Could be enhanced to:
- Make multipliers subject to regime state (bear market: tighten longshot requirements further)
- Track realized PnL by price bucket to adapt multipliers dynamically
- Add contract-type-specific biases (e.g., crypto volatility requires different longshot penalty than NFL)

---

## 3. Adverse Selection Measurement & Meta-Feature Integration

### Current Implementation
- `src/sibyl/monitoring/adverse_selection.py` (333 lines)
- AdverseSelectionAnalyzer: measures post-fill price movement at horizons [5m, 15m, 60m]
- Calculation (lines 259-264):
  - YES buy: adverse = fill_price - mid_after (positive = market moved against us)
  - NO buy: adverse = mid_after - fill_price (positive = market moved against us)
- AdverseSelectionResult: frozen dataclass with (n_fills, mean_adverse_5m/15m/60m, worst_horizon, is_severe)
- analyze() returns DataFrame with adverse_Xm columns
- from_dataframes() allows embedding in other systems

### Integration Points for Meta-Feature Feedback

#### Option A: Rolling Meta-Feature for DirichletStacker
- Compute rolling adverse_Xm averages (e.g., last 100 fills)
- Normalize: adverse_ratio = worst_horizon_mean / target_threshold (e.g., 3.0 cents)
- Create "AdverseSelectionExpert" that outputs predicted adverse selection impact
- Feed into DirichletStacker as new expert: expert_names = [..., "adverse_selection"]
- Responsibility weighting: on_settlement() computes if realized adverse was high vs predicted

#### Option B: Context Variable for LinUCB Selector
- Add adverse_ratio to ContextualStrategySelector context vector (7-dim → 8-dim)
- LinUCB learns coefficient for adverse_selection context: "which strategies handle high-adverse-selection markets"

#### Option C: VolatilityTracker Enhancement
- VolatilityTracker already does EWMA realized vol with Kelly scaling
- Could extend to compute rolling adverse selection as secondary kelly adjustment:
  ```python
  kelly_scale = base_kelly_scale * (1.0 - adverse_ratio * adverse_kelly_penalty)
  ```

### Metrics Available for Stacking
- mean_adverse_5m, mean_adverse_15m, mean_adverse_60m (3 metrics)
- worst_horizon (categorical: "5m", "15m", "60m")
- is_severe (boolean)
- n_fills (volume signal)
- Rolling Brier score (from calibration tracking) could measure forecast quality

---

## 4. Execution Quality & Edge-Captured Metric

### Current Implementation Status
**NOT FOUND** in monitoring layer. Related components:

- `src/sibyl/execution/trade_executor.py`: executes signals, tracks fills
- `src/sibyl/monitoring/pnl_tracker.py`: tracks realized P&L post-fill
- Cost model in DirectionalStrategy (lines 517-519): deducts transaction costs from edge

### Integration Points

#### Edge-Captured Metric
Should measure: (realized_pnl_cents) / (gross_edge_cents * quantity)

**Where to add**:
1. TradeLogger: log (signal_edge, fill_price, market_price_at_fill) triplet
2. New module: `src/sibyl/monitoring/execution_quality.py`
   - ExecutionQualityAnalyzer: post-fill price at T=0, T=1min, T=5min
   - Metrics: edge_captured_percent, slippage_cents, timing_luck
3. SettlementBus subscriber: on_settlement() computes edge_captured = realized_pnl / intended_edge

#### Retrain Trigger Mechanism
- Monitor rolling mean(edge_captured_percent) per strategy/domain
- If edge_captured drops below threshold (e.g., 40%), trigger retrain
- **Integration**: 
  - Hook into existing calibration drift detector (CalibrationDriftDetector)
  - Or create ExecutionQualityDriftDetector (similar pattern)
  - Signal via SettlementBus or separate pub/sub to training orchestrator

#### Missing Implementation
- No edge_captured metric currently exists
- Would follow AdverseSelectionAnalyzer pattern: 
  - Ingest fills + snapshots
  - Compute edge realized vs intended
  - Emit retrain_needed boolean

---

## 5. HRP (Hierarchical Risk Parity)

### Current Implementation Status
**NOT IMPLEMENTED**. Existing allocation:
- `src/sibyl/trading/portfolio_allocator.py` (330 lines)
- BlackLittermanAllocator: computes posterior returns, then weights = sigma_inv @ posterior_returns / delta
- Uses Marchenko-Pastur denoising on covariance if denoise_covariance=True

### Integration Point for HRP

HRP would replace the "optimal weights from posterior returns" step (BL step 3) with:

1. **Hierarchical Clustering**
   - Input: covariance matrix of domain P&L returns
   - Cluster domains into hierarchy (e.g., {(NFL, MLB), (crypto, economics), weather, NHL})
   - Algorithm: scipy.cluster.hierarchy with Ward linkage

2. **Recursive Bisection**
   - For each cluster, split into left/right subsets
   - Allocate capital inversely proportional to cluster risk (variance)
   - Recursively allocate to subclusters

3. **Output**: weights = {nfl: 0.15, crypto: 0.35, economics: 0.20, mlb: 0.15, nhl: 0.10, weather: 0.05}

### New Module Structure
```
src/sibyl/trading/hrp_allocator.py
├── HRPAllocator(PortfolioAllocatorABC)
│   ├── __init__(config: HRPConfig)
│   ├── allocate(covariance_matrix) → AllocationResult
│   ├── _cluster_hierarchy(cov) → linkage matrix
│   └── _recursive_bisect(linkage, indices) → weights
└── HRPConfig
    ├── linkage_method: str = "ward"
    ├── optimal_clustering: bool = False  # minimize within-cluster variance
```

### Why HRP vs Black-Litterman
- **BL**: Relies on accurate covariance matrix (which is noisy with 6 domains)
- **HRP**: Decomposes into clusters, less sensitive to covariance estimation error
- **Complement**: Could run both and combine via meta-weighting (e.g., HRP during high volatility, BL during stable periods)

### Regime Integration
- HRP could be regime-conditional: use different linkage thresholds or number of clusters in bear vs bull
- Example: bear regime → more conservative clustering (fewer large clusters)

---

## 6. DirichletStacker: Meta-Feature Integration

### Current Implementation
- `src/sibyl/learning/dirichlet_stacker.py` (150+ lines)
- Experts: configurable list (default: ["ml", "bs"])
- Alphas: per-expert concentration parameters (Beta distribution conjugate updating)
- combine(expert_probs, contract_id): weighted sum of expert predictions
- on_settlement(event): responsibility-weighted Dirichlet update per expert

### Integration Point for Meta-Features

#### Option A: Additional Expert Wrapping Meta-Features
```python
expert_names = [
    "ml", "bs", "options_implied", "tabpfn", 
    "chronos_lite", "patch_tst", "mamba", "itransformer", "kan", "bayesian",
    "adverse_selection_meta",  # NEW
    "brier_quality"             # NEW
]
```

- **adverse_selection_meta**: Wraps rolling adverse selection ratio
  - Inputs: last_100_fills.mean_adverse_5m / 3.0 (target threshold)
  - Outputs: predicted midpoint probability adjusted for execution friction
  - Likelihood: f_k = p_k^outcome * (1-p_k)^(1-outcome)
  - Responsibility: w_k ∝ f_k at settlement

- **brier_quality**: Wraps rolling calibration Brier score
  - Inputs: last_50_fills.rolling_brier (from CalibrationDriftDetector)
  - Outputs: adjusted predicted prob scaled by forecast quality
  - Higher Brier → lower weight in this expert

#### Option B: Context Parameter to on_settlement()
Extend signature:
```python
def on_settlement(
    self, 
    event: SettlementEvent,
    context: dict = None  # NEW: {"adverse_selection_ratio": 0.8, "brier_score": 0.22}
) -> None:
```

- Adjust responsibility calculation based on context
- Example: if adverse_selection_ratio > 0.8, reduce responsibility weight (execution friction high)

#### Option C: Separate Meta-Responsibility Layer
Introduce ResponsibilityModifier:
```python
responsibility = base_responsibility * adverse_selection_modifier * quality_modifier
```

- base_responsibility: standard Dirichlet (expert likelihood)
- adverse_selection_modifier: (1.0 - adverse_ratio) — penalize experts when execution friction high
- quality_modifier: (1.0 - brier_score) — penalize experts with poor calibration

### Recommendation
**Option A (Additional Experts)** is cleanest:
- Maintains DirichletStacker symmetry (all experts treated equally)
- Adverse selection becomes explicit expert, not implicit context
- Brier quality becomes explicit expert, not modifier
- Easy to enable/disable: just exclude from expert_names list
- Follows existing pattern (11 DirichletStacker experts already)

### Implementation
1. Create `src/sibyl/learning/meta_experts.py`
   - AdverseSelectionMetaExpert(SettlementSubscriber)
   - BrierQualityMetaExpert(SettlementSubscriber)
2. Extend DirichletStacker to accept these as additional expert_names
3. In on_settlement(): call each expert.predict() to get predicted_prob
4. Standard Dirichlet responsibility update applies

---

## Summary Table

| Item | Status | Integration Point | Effort | Priority |
|------|--------|-------------------|--------|----------|
| Thompson Discounted | Exists | StrategyArm.sample/update gamma decay | Low | High |
| Favorite-Longshot Bias | Partial | DirectionalStrategy._compute_effective_min_edge (already has 4 bucket multipliers) | Low | Med |
| Adverse Selection Meta | Partial | New AdverseSelectionMetaExpert + DirichletStacker expert_names | Med | High |
| Execution Quality | Missing | New ExecutionQualityAnalyzer + retrain_trigger hook | Med | High |
| HRP Allocation | Missing | New HRPAllocator module parallel to BlackLittermanAllocator | High | Med |
| DirichletStacker Meta-Features | Infra | Add experts to expert_names list; adverse_selection + brier_quality experts | Med | High |

---

## File Locations (Scanned)

- `/home/dro/rice/sibyl/src/sibyl/trading/thompson_selector.py` (260 lines)
- `/home/dro/rice/sibyl/src/sibyl/trading/contextual_selector.py` (363 lines)
- `/home/dro/rice/sibyl/src/sibyl/trading/directional.py` (1752 lines, lines 70, 115-128, 507-524, 579, 584-587)
- `/home/dro/rice/sibyl/src/sibyl/monitoring/adverse_selection.py` (333 lines)
- `/home/dro/rice/sibyl/src/sibyl/trading/portfolio_allocator.py` (330 lines)
- `/home/dro/rice/sibyl/src/sibyl/learning/dirichlet_stacker.py` (150+ lines)
- `/home/dro/rice/sibyl/src/sibyl/trading/volatility_tracker.py` (121 lines)
- `/home/dro/rice/sibyl/src/sibyl/trading/regime_tactics.py` (150+ lines)
- `/home/dro/rice/sibyl/src/sibyl/trading/signal_ensemble.py` (120+ lines)
