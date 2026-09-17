# Trading Strategies

Domain-agnostic strategy layer: signal generation, position sizing, cost modeling, and adaptive strategy selection. All strategies implement the `TradingStrategy` ABC and produce `Signal` objects for the risk layer.

## Signal Flow

```
MarketData update
  │
  ▼
┌──────────────────────────────────────────────────────┐
│  Strategy Selection                                   │
│  (Thompson / Contextual Bandit / Ensemble / Direct)   │
└──────────┬───────────────────────────────────────────┘
           │
           ▼
┌──────────────────────────────────────────────────────┐
│  Strategy.on_market_data(contract_id, data, book)     │
│                                                       │
│  1. Parse contract via DomainRegistry                 │
│  2. Check cooldown                                    │
│  3. Get model prediction (cached with TTL)            │
│  4. Calculate edge = model_prob - market_price        │
│  5. Meta-labeling quality filter                      │
│  6. Kelly sizing (Wasserstein DRO or standard)        │
│  7. Emit Signal                                       │
└──────────┬───────────────────────────────────────────┘
           │
           ▼
      list[Signal] ──▶ RiskManager ──▶ TradeExecutor
```

## Strategy Taxonomy

`contextual_router.py` owns the explicitly configured contextual-bandit arms
and their lifecycle. It selects an initialized strategy for each market update,
forwards fills to every arm sharing the book, and attributes learning rewards
only to executed, unambiguous arm choices. Enforced feature health requires arms
that supply the prediction's own feature snapshot; incompatible configurations
are rejected at construction. The selector remains disabled by default.

| Strategy | Type | Description |
|----------|------|-------------|
| `DirectionalStrategy` | Edge-based | Model probability vs market price. Domain-agnostic via DomainRegistry routing. |
| `MarketMaker` | Two-sided | Posts bid/ask around fair value, earns spread. Inventory-aware. |
| `HybridStrategy` | Directional + MM | Directional on strong signals, market-making on weak. Bounded Kelly + shrinkage. |
| `ArbitrageStrategy` | Cross-contract | Exploits mispricing between related contracts on the same exchange. |
| `StatArbStrategy` | Statistical | Mean-reversion on contract pairs using z-score signals. |
| `CrossExchangeArbStrategy` | Cross-exchange | Kalshi vs Polymarket price divergences. Paired signals with `arb_pair_id`. |
| `LongshotFaderStrategy` | Structural bias | Fades favorite-longshot bias (Becker 2025 + Burgi 2025). TTE decay, split crypto/economics categories, half-Kelly. |
| `MeanReversionStrategy` | Mean-reversion | Bollinger-band Z-score mean-reversion with deque ring buffer, velocity deceleration filter, time decay. |
| `IntraMarketMicroArbStrategy` | Micro-arb | Detects YES+NO < $1 mispricing within single contracts, emits paired buy signals. |
| `VRPHarvestStrategy` | Vol selling | VRP-based volatility premium harvesting. VIX panic circuit breaker, VIX-damped Kelly, sell_put/sell_spread signals. |

### LongshotFaderStrategy Details

Exploits the well-documented bias where contracts priced under a threshold are systematically overpriced:

| Parameter | Default | Description |
|-----------|---------|-------------|
| `threshold_cents` | 15 | Fade contracts below this price |
| `skip_zone` | [40, 60] | Skip the weakest-bias zone |
| `category_multipliers` | politics=1.3, sports=1.0, economics=0.9, weather=0.8, crypto=0.7, finance=0.5 | Bias strength by category |
| `kelly_fraction_cap` | 0.125 | Half-Kelly (conservative) |
| `tte_decay_rate` | 2.0 | Exponential decay: FLB strongest far from expiry |

## Signal Ensemble

`SignalEnsembleStrategy` wraps N child strategies and combines via confidence-weighted majority voting:

```
MarketData ──▶ [Strategy_1, Strategy_2, ..., Strategy_N]  (parallel)
                          │
                          ▼
              Group by (contract_id, side)
                          │
                          ▼
              Majority vote filter (>50% agree)
                          │
                          ▼
              Confidence-weighted combination
                          │
                          ▼
                     list[Signal]
```

| Config | Default | Description |
|--------|---------|-------------|
| `min_agreement` | 0.5 | Strict majority required |
| `combination_method` | confidence_weighted | How to merge quantities/prices |
| `require_unanimous_edge` | True | All agreeing strategies must see positive edge |

## Bandit Strategy Selection

### Thompson Selector

`ThompsonStrategySelector` uses Beta posteriors per strategy, updated on trade outcomes via SettlementBus:

```
For each signal opportunity:
  1. Sample from Beta(alpha, beta) for each strategy
  2. Pick strategy with highest sample
  3. Route to that strategy's on_market_data()
  4. On settlement: update winner's alpha (win) or beta (loss)
```

### Contextual Selector

`ContextualStrategySelector` extends Thompson with LinUCB (Li et al. 2010):

| Context Feature | Description |
|----------------|-------------|
| `spread_pct` | Order book spread |
| `vol` | Realized volatility |
| `time_to_expiry_hours` | Contract TTE |
| `depth_ratio` | Bid/ask depth ratio |
| `regime_state` | HMM regime (0/1/2) |
| `domain_id` | Numeric domain ID |
| `recent_win_rate` | Rolling win rate |

UCB score: `theta^T @ x + alpha * sqrt(x^T @ A_inv @ x)`. Falls back to Thompson when context unavailable or `min_context_updates` not reached.

## Kelly Sizing Pipeline

```
Model probability (p)
  │
  ├──▶ Standard Kelly: f* = (p - c) / (1 - c), capped at kelly_fraction_cap
  │
  └──▶ Wasserstein DRO Kelly (if enabled):
         p_worst = max(0, p - radius)
         radius from: Venn-ABERS interval > ensemble_std > default
         radius *= regime_multipliers[hmm_regime]  (if configured)
         f* = KL(p_worst || c) / -log(c)
  │
  ▼
Baker-McHale shrinkage: f_shrunk = f* * n / (n + n_effective)
  │
  ▼
Bayesian Kelly: integrate over Venn-ABERS [p_lower, p_upper]
  │
  ▼
EWMA correlation scaling: reduce if |corr(BTC,ETH)| > 0.85
  │
  ▼
Regime-dependent Kelly cap (if regime_kelly_caps configured):
  kelly_cap = regime_kelly_caps[hmm_regime]  # 0=bear, 1=neutral, 2=bull
  │                                           # e.g. {0: 0.15, 1: 0.25, 2: 0.33}
  ▼
Black-Litterman domain weight: scale by allocator.get_domain_weight()
  │
  ▼
quantity = max(1, bankroll * f_final / price_cents)
```

### Wasserstein-Kelly (`WassersteinKellyConfig`)

| Parameter | Default | Description |
|-----------|---------|-------------|
| `enabled` | False | Must be explicitly enabled |
| `default_radius` | 0.05 | Fallback uncertainty radius |
| `min_radius` | 0.01 | Floor on radius |
| `std_multiplier` | 2.0 | `radius = 2 * ensemble_std` |

### Black-Litterman (`PortfolioConfig`)

| Parameter | Default | Description |
|-----------|---------|-------------|
| `risk_aversion` | 2.5 | Risk aversion coefficient (delta) |
| `tau` | 0.05 | Prior uncertainty scaling |
| `min_weight` | 0.05 | 5% minimum per domain |
| `max_weight` | 0.60 | 60% maximum per domain |
| `equilibrium_method` | equal | "equal" or "tracker" (from PerModelTracker) |

## Cost Models

| Model | Description |
|-------|-------------|
| `CostModel` | Fixed slippage + exchange fees. Presets: `KALSHI_COSTS` (1c slip, 1c fee), `POLYMARKET_COSTS` (1c slip, 0c fee, 2% pct) |
| `DynamicCostModel` | Order-book-aware: `slippage = half_spread + impact_coeff * quantity`. Presets: `KALSHI_DYNAMIC_COSTS`, `POLYMARKET_DYNAMIC_COSTS` |

Cost is deducted from edge before sizing: `effective_edge = edge - cost_model.per_side_cost_cents(price)`.

## Component Table

| File | Purpose |
|------|---------|
| `festina/` | ADR-002 Festina operating-mode subpackage (ConvictionComposite → gate → SLSQP allocator → broker); see CLAUDE.md row |
| `sleeves/` | Phase-4/5 pre-registered paper-sleeve measurement: fail-closed `manifest.py` loader (RESERVED_NAMES), `options_sleeve.py` net-of-cost NAV ledger (NBBO-mid booking, per-side cost debit, per-leg `filled_qty` booking for unequal ratio-spread legs #1244), `kill_criteria.py` observe-only evaluator (#1223/#1224/#1225) |
| `hedging/` | Deep-hedger cross-domain glue (ADR-012): gate, promote, policy inference, registry sync |
| `basis/` | US-legal CME cash-and-carry basis-harvest paper track (#1200) |
| `futures/` | TSMOM + beta-overlay futures strategies (ADR-003) |
| `crypto_rv_overlay/` | US-legal paper-only Kalshi crypto scalar-bracket RV-overlay taker + shadow-proof soak (#1422/#1437): pure Phase-C taker gates `rules.py` (`TakerDecision`) + stateful `as_state.py` (`JumpZTracker`/`AsStateTracker`/`CooldownTracker`, rules 4 & 8), conservative poll-cadence anti-pickoff `fills.py` (`PendingFill`→`FillResult`), per-event exposure `settlement.py` (`OpenLeg`/`SettledLeg`), `sampler.py` (`SamplerState`, full 8-rule chain), append-only JSONL `ledger.py` (`SoakEvent`), STOP/GO P&L gate `paired_stats.py`, durable open-leg sidecar `open_leg_store.py`. Density variant selected via `domains/crypto/density_v18.py` (`V18Density`, flag `SIBYL_CRYPTO_V18_DENSITY`) |
| `strategy.py` | `TradingStrategy` ABC, `StrategyConfig`, lifecycle hooks, `update_bankroll()` for dynamic Kelly sizing |
| `signal.py` | `Signal` dataclass: contract_id, side, quantity, price, edge, model_prob, metadata |
| `directional.py` | `DirectionalStrategy`: domain-agnostic edge trading via DomainRegistry |
| `market_maker.py` | `MarketMaker`: two-sided quoting with inventory management |
| `hybrid.py` | `HybridStrategy`: directional + MM with bounded Kelly and shrinkage |
| `arbitrage.py` | `ArbitrageStrategy`: cross-contract mispricing on same exchange |
| `stat_arb.py` | `StatArbStrategy`: statistical mean-reversion on contract pairs |
| `cross_exchange_arb.py` | `CrossExchangeArbStrategy`: Kalshi vs Polymarket divergences, paired signals |
| `longshot_fader.py` | `LongshotFaderStrategy`: structural favorite-longshot bias fading |
| `signal_ensemble.py` | `SignalEnsembleStrategy`: multi-strategy voting with confidence weighting |
| `thompson_selector.py` | `ThompsonStrategySelector`: Beta posterior bandit for strategy switching |
| `contextual_selector.py` | `ContextualStrategySelector`: LinUCB bandit with 7-dim market context |
| `portfolio_allocator.py` | `BlackLittermanAllocator`: cross-domain capital allocation (6x6 covariance) |
| `hrp_allocator.py` | `HRPAllocator`: Hierarchical Risk Parity (Lopez de Prado 2016), correlation-distance clustering |
| `wasserstein_kelly.py` | `wasserstein_kelly()`, `estimate_radius()`: DRO Kelly sizing |
| `mean_reversion.py` | `MeanReversionStrategy`: Bollinger Z-score, velocity filter, time decay, cold-start |
| `vrp_harvest.py` | `VRPHarvestStrategy`: VRP-based vol selling, VIX panic circuit breaker, VIX-damped Kelly sizing |
| `microarb.py` | `IntraMarketMicroArbStrategy`: YES+NO < $1 mispricing detection |
| `claude_signal_validator.py` | Claude-powered signal validation (optional, uses anthropic API) |
| `covariance_denoising.py` | `denoise_covariance()`, `detone_covariance()`: Marchenko-Pastur RMT covariance denoising |
| `ppo_tuner.py` | `PPOStrategyTuner`, `TradingEnv`: PPO RL agent for online tuning of min_edge_cents + kelly_fraction_cap |
| `_legacy_parsing.py` | Extracted NFL regex parsing for backwards compatibility |
| `regime_tactics.py` | `RegimeExecutionTactics`: regime-conditional min_edge/Kelly multiplicative scaling |
| `rebalancing_engine.py` | `RebalancingEngine`: Sharpe/correlation-triggered cross-domain rebalancing |
| `avellaneda_stoikov.py` | `AvellanedaStoikovMM`: optimal market making (reservation price + optimal spread) |
| `volatility_tracker.py` | `VolatilityTracker`: EWMA realized vol with kelly_scale() for DirectionalStrategy |
