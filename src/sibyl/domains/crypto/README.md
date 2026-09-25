# Crypto Domain

BTC/ETH binary price contracts on Kalshi and Polymarket. The most complex domain: ML ensemble + Black-Scholes fallback + options-implied probability, parquet-based data pipeline, cross-exchange arbitrage matching.

## Model Performance

| Metric | v11 (production) | v12 (experimental) | v13 (experimental) |
|--------|:----------------:|:------------------:|:------------------:|
| Accuracy | **87.45%** | 76.21% | 76.39% |
| AUC | **0.963** | 0.879 | 0.883 |
| Total features | 129 | 129 | 129 |
| Surviving features | 31 | 32 | 60 |
| PBO | 0.838 | 0.810 | -- |
| Calibration | Platt + Beta + Venn-ABERS | Platt + Beta + Venn-ABERS | Platt + Beta + Venn-ABERS |
| Ensemble | XGBoost x5 | XGBoost x5 | XGBoost x5 |
| Stacking | DirichletStacker (up to 11 experts) | DirichletStacker (up to 11 experts) | DirichletStacker (7 experts) |
| DL experts | ChronosLite + NeuralRegime | All 6 (TFT, ChronosLite, PatchTST, Mamba, iTransformer, KAN) | 7 experts |
| HMM regime | saved + passed to extractor | saved + passed to extractor | saved + passed to extractor |
| Status | **Production** | Experimental | Experimental |

### Prediction Pipeline

```
Contract ──▶ CryptoFeatureExtractor (223 features)
                    │
         ┌──────────┼──────────────────┬──────────────┐
         ▼          ▼                  ▼              ▼
     ML Ensemble   Black-Scholes   OptionsImplied  TabPFN  TFT  PatchTST  Mamba  ChronosLite  iTransformer
     (5 models)    (N(d2) fallback) (4 methods)    (opt)  (opt) (opt)     (opt)  (opt)       (opt)
         │          │                  │              │      │     │         │       │
         └──────────┼──────────────────┴──────────────┴──────┴─────┴─────────┴───────┘
                    ▼
            DirichletStacker
            (responsibility-weighted combination, up to 11 experts)
                    │
                    ▼
            CatBoostMetaStacker / RegimeMOEStacker
            (8 meta-features / 3 per-regime + global)
                    │
                    ▼
             BetaCalibrator
                    │
                    ▼
             MetaLabeler
             (P(trade profitable))
```

## Feature Extractor (223 features, 24+ groups, frequency-aware)

The extractor accepts an `interval` parameter (`"1h"`, `"4h"`, `"1d"`) and scales all lookback windows via `_bars()` so feature semantics remain consistent across bar frequencies (e.g., `ret_7d` always represents 7 calendar days of return regardless of interval).

| Group | Count | Features |
|-------|-------|----------|
| Momentum | 8 | Returns at 1h, 4h, 1d, 3d, 7d, 14d, 30d, 90d |
| Volatility | 6 | Realized vol (multi-timeframe), vol-of-vol, Parkinson |
| Volume | 4 | Volume ratios, trend, relative volume |
| Contract-specific | 4 | Moneyness, TTE, normalized distance, IV-RV gap |
| Regime | 3 | RSI, trend strength, drawdown from ATH |
| Calendar | 3 | Hour-of-day, day-of-week, month |
| Microstructure | 3 | IBS, return skewness, SMA cross |
| Derivatives | 7 | Funding rate, 7d avg, OI change, term premium, annualized basis |
| Implied vol | 1 | Live Deribit IV |
| Macro | 9 | VIX, DXY, 10Y yield, yield curve, Fed balance, M2, HY spread |
| VRP | 3 | Regime, z-score, momentum |
| Event calendar | 6 | Days to FOMC/CPI, FOMC week/day/hours flags |
| Cross-asset | 2 | BTC/ETH spread, z-score |
| Support/Resistance | 2 | Pivot distance, Donchian position |
| Fear & Greed | 2 | Index level, 7-day change |
| Options expiry | 3 | Days to expiry, expiry week flag, IV term structure |
| IV skew | 3 | 25-delta skew proxy, BTC/ETH IV divergence, IV term |
| Options/GEX | 4 | Dealer gamma, gamma flip distance, max pain, total OI |
| HMM Regime | 3 | Regime state, bull prob, bear prob |
| Liquidation | 2 | Liquidation risk score, post-liquidation bounce |
| Contrarian | 2 | Contrarian signal, smart money indicator |
| Entropy | 3 | Shannon entropy (returns/volume), Renyi entropy q=2 |
| Vol Surface (SVI) | 5 | ATM variance level, skew, curvature, min-variance moneyness, smile width |
| CUSUM Breaks | 5 | cusum_pos, cusum_neg, break_count, time_since_break_pct, max_stat |
| Liquidity | 4 | Amihud illiquidity (20d/60d), Roll spread (20d/60d) |
| Network Health | 5 | Active addresses change, hash rate change, mempool size, NVT ratio, MVRV zscore |
| Exchange Flow | 5 | Inflow zscore, netflow ratio, reserve change, whale ratio, stablecoin flow |
| Seasonality | 6 | Month sin/cos, DOW sin/cos, DOW return zscore, hour sin |
| Realized Measures | 5 | Realized vol, realized kernel, bipower variation, jump component, jump count |
| FOMC Minutes | 2 | fomc_hawkish_score, fomc_surprise_delta |
| News Sentiment | 2 | news_sentiment_score, news_sentiment_volume |
| LLM Signals | 12 | llm_news_sentiment, llm_news_confidence, llm_event_count, llm_regime_risk_on/off, llm_regime_regulatory_fear, llm_regime_neutral, llm_event_severity, llm_event_type_encoded, llm_event_recency_hours, llm_social_sentiment, llm_social_momentum |
| eSSVI Surface | 3 | essvi_atm_total_var, essvi_power_law_eta, essvi_curvature_rho |
| Implied Bracket Priors | 3 | implied_bracket_prob, implied_ladder_entropy, implied_vs_market_prob_gap (S5a — from the TTL-cached `implied_density.FittedVolSurface`; NaN without a fittable chain) |
| Logit Diffusion | 4 | logit_diffusion_fair_price, logit_diffusion_vol, logit_diffusion_jump_intensity, logit_diffusion_mispricing |
| CEX LOB (S5b) | 6 | lob_cex_depth_imbalance, book_slope, book_curvature, relative_spread, microprice_dev, near_touch_depth — **forward-accruing**: sourced from the `sibyl-lob-capture` parquet corpus (Kraken spot XBTUSD/ETHUSD — a CF Benchmarks settlement-index constituent; Bybit was US-geo-blocked); NaN for every sample predating the daemon's first enable (no historical LOB data exists) |

## Data Pipeline (14+ fetchers/processors)

| Fetcher | Source | Data |
|---------|--------|------|
| `fetcher.py` | Binance (US) | OHLCV candles |
| `derivatives_fetcher.py` | OKX (primary), Bybit-mainnet (fallback, unauthenticated) | Funding rates, open interest |
| `iv_fetcher.py` | Deribit | Implied volatility |
| `options_fetcher.py` | Deribit | Options chains (GEX, expiry, skew) |
| `macro_fetcher.py` | FRED API | VIX, DXY, yields, M2, HY spread (9 series) |
| `fear_greed_fetcher.py` | Alternative.me | Crypto Fear & Greed Index |
| `onchain_fetcher.py` | Blockchain.com | Hash rate, mempool, active addresses |
| `defi_fetcher.py` | DeFi Llama | TVL, stablecoin supply |
| `coinmetrics_fetcher.py` | CoinMetrics | Network health metrics (active addresses, NVT, MVRV) |
| `cryptoquant_fetcher.py` | CryptoQuant | Exchange flows, whale ratio, stablecoin flows |
| `calendar.py` | Static | FOMC/CPI event dates |
| `price_service.py` | `CryptoPriceService` | Rolling OHLCV cache (parquet-backed) |
| `store.py` | `CryptoDataStore` | Parquet read/write for all data types |
| `schema.py` | -- | Dataclasses: PriceBar, FundingRate, OptionsChain, etc. |
| `lob_store.py` | `data/lob/kraken/` capture parquet | S5b read-side: latest captured CEX book snapshot (staleness-guarded, ≤120s) + recent trades → `lob_books` / `dollar_bar_data` context slices; file reads only, zero network on the prediction path |

Storage: parquet files in `data/crypto/` (no PostgreSQL for crypto).

## Cross-Exchange Matching

```
Kalshi Contract                    Polymarket Contract
KXBTC-260215-T95000  ────▶  CanonicalContract  ◀────  token_id (opaque hex)
                            BTC:95000:2026-02-15:above
                                     │
                              ContractMatcher
                            (direction inversion:
                             Kalshi B = Poly NO)
                                     │
                          UnifiedContractRegistry
                           (keyed by match_key)
```

| Component | Purpose |
|-----------|---------|
| `CanonicalContract` | Frozen dataclass: asset, strike, expiry_date, direction, match_key |
| `ContractMatcher` | Match Kalshi <-> Polymarket via canonical keys |
| `UnifiedContractRegistry` | In-memory registry, `update_from_kalshi()`/`update_from_polymarket()` |
| `PolymarketCryptoScanner` | Discover contracts via Gamma API (regex on question text) |
| `PolymarketCryptoParser` | Registry-backed parser for opaque Polymarket token IDs |

## Contract Parser Patterns

### Kalshi (CryptoContractParser)

| Format | Example |
|--------|---------|
| `KXBTC-{YYMMDD}-{T\|B}{LABEL}` | `KXBTC-260215-T95000` |
| `KXETH-{YY}{MON}{DD}{HH}-{T\|B}{LABEL}` | `KXETH-26FEB2017-B2700` |
| Generic fallback | `KXBTC-*` / `KXETH-*` |

**The `T`/`B` letter is a rung LABEL, not a direction (#2283).** Read live on
2026-09-16, one Kalshi event carried `KXBTC-26SEP1717-T85249.99` with
`strike_type=greater` and `KXBTC-26SEP1717-T65750` with `strike_type=less`; a
`B` ticker is commonly a two-sided `between` band. Direction therefore comes
only from the venue's `strike_type`:

| API call | Returns |
|----------|---------|
| `parse_from_market(market)` | `price_above` / `price_below` / `price_between` from `strike_type`; `None` when the market carries no **supported** `strike_type` — absent, null, or a value outside `SUPPORTED_STRIKE_TYPES` such as Kalshi's own `"custom"` |
| `parse(contract_id)` | the same, via the `bracket_scan` cache; `None` for an unscanned contract **and** for a scanned one whose `strike_type` is unsupported |
| `parse_expiry_fields(contract_id)` | a plain dict of ticker-string facts (asset, expiry instant, strike label) — never a direction, never a `ContractMetadata`. A `KXBTC-WEEKLY-*` generic ticker has no expiry in its string, so the expiry keys are absent; check before relying on them |

### Polymarket (PolymarketCryptoParser)

Opaque token IDs resolved via `UnifiedContractRegistry` lookup (populated by scanner).

## Options-Implied Probability

| Method | Formula | Weight |
|--------|---------|--------|
| Vertical Spread (Moontower) | `P = spread_price / strike_distance` | 0.30 |
| Z-Score | `Z = ln(strike/spot) / (IV * sqrt(T))`, `P = Phi(Z)` | 0.30 |
| Touch Probability | `P(touch) = 2 * abs(delta)` | 0.20 |
| BAW American | Barone-Adesi & Whaley (1987) early exercise approximation | 0.20 |

Integrated as 3rd expert in DirichletStacker alongside ML and BS.

## Component Table

| File | Purpose |
|------|---------|
| `plugin.py` | `CryptoDomainPlugin` -- EWMA correlation tracker, 7 feature health groups |
| `parser.py` | `CryptoContractParser` -- Kalshi KXBTC/KXETH regex (numeric + alpha date) |
| `expiry.py` | `contract_expiry` / `time_to_expiry_days` -- the ONE answer to "when does this contract settle". Kalshi crypto settles on an EASTERN wall-clock hour (`Basis.KALSHI_ET`; the ticker's trailing `HH` is ET, and the venue's `rules_primary` states the instant as e.g. "5 PM EDT"), so an end-of-UTC-day stand-in is a different quantity, not an approximation. Read by `features/extractor.py`, `model._time_to_expiry` and `execution/price_feed.py`; synthetic training/backtest metadata with no resolved hour keeps its historical end-of-`Basis.INTERNAL_UTC`-day instant |
| `model.py` | `CryptoPredictionModel` -- XGBoost ML + BS fallback + ensemble + stacking |
| `event_ladder.py` | `band_probabilities` → `LadderResult`: the coherent PMF over one scalar-bracket event (one `less` tail + `between` rungs + one `greater` tail). It PAVA-regularises the per-boundary survival (so no band goes negative) and reads bands by telescoping (which is what makes Σp = 1). Two diagnostics are never folded together: `n_violations` counts monotonicity breaks PAVA corrected, and `mass_violation` fires when \|Σp − 1\| > `MASS_TOL` (1e-6), meaning the market set is not a partition (#2298/#2308). The model stamps the latter as `coherent_mass_violation`, and the cohort daemon counts it as `mass_violations`. Diagnostic only: it does not change which path prices the contract. |
| `trainer.py` | `CryptoModelTrainer` -- 4-way val split, decay 60d, diverse ensemble training |
| `backtest.py` | Walk-forward backtesting for crypto models |
| `correlation.py` | `EWMACorrelationTracker` -- RiskMetrics lambda=0.94 BTC/ETH correlation |
| `contract_generator.py` | Generate paper trading contract IDs |
| `contract_matcher.py` | `CanonicalContract`, `ContractMatcher`, `MatchedContract` |
| `contract_registry.py` | `UnifiedContractRegistry` -- cross-exchange matching store |
| `market_scanner.py` | Kalshi crypto market scanner |
| `polymarket_scanner.py` | `PolymarketCryptoScanner` -- Gamma API discovery |
| `polymarket_parser.py` | `PolymarketCryptoParser` -- registry-backed token lookup |
| `options_implied.py` | `OptionsImpliedCalculator` -- 4-method probability extraction (vertical spread, z-score, touch, BAW American) |
| `implied_density.py` | `FittedVolSurface` + TTL-cached live surface fit (eSSVI/SVI) -- options-implied bracket priors; 1h horizon is an extrapolation (documented approximation) |
| `density_v18.py` | `V18Density` -- vol-scaled Student-t tail density (v18), flag-gated fail-safe swap for `lognormal_p_above` in `model.py`; gate `SIBYL_CRYPTO_V18_DENSITY` (default off), params dir `SIBYL_CRYPTO_V18_PARAMS_DIR` (default `models/crypto_v18`). Consumed by the paper-only RV-overlay soak (`trading/crypto_rv_overlay/`) |
| `settlement_rules.py` | `SettlementRuleEngine` -- timezone-aware settlement zone detection, edge boost |
| `features/extractor.py` | `CryptoFeatureExtractor` -- 217 features across 23+ groups |
| `features/denoising.py` | `SavitzkyGolayDenoiser` -- S-G smoothing on training features |
| `features/frac_diff.py` | `FractionalDifferentiator` -- De Prado AFML Ch.5, training-time only |
| `data/fetcher.py` | Binance OHLCV fetcher |
| `data/derivatives_fetcher.py` | OKX + Bybit fallback: funding rates, open interest |
| `data/iv_fetcher.py` | Deribit implied volatility |
| `data/options_fetcher.py` | Deribit options chains |
| `data/macro_fetcher.py` | FRED API (9 series) |
| `data/fear_greed_fetcher.py` | Crypto Fear & Greed Index |
| `data/onchain_fetcher.py` | Blockchain.com on-chain data |
| `data/defi_fetcher.py` | DeFi Llama TVL + stablecoin supply |
| `data/calendar.py` | FOMC/CPI event date lookups |
| `data/price_service.py` | `CryptoPriceService` -- rolling OHLCV cache |
| `data/store.py` | `CryptoDataStore` -- parquet read/write |
| `data/sentiment_fetcher.py` | `CryptoSentimentFetcher`: CryptoCompare Social Stats (Reddit/Twitter activity) |
| `vol_surface.py` | SVI vol surface fitting (Gatheral 2004): 5 features from Deribit options chains |
| `itransformer_model.py` | `ITransformerModel` -- inverted attention over features (9th DirichletStacker expert) |
| `itransformer_trainer.py` | `ITransformerTrainer` -- sliding-window training with temporal val split |
| `patch_tst_trainer.py` | `PatchTSTTrainer` -- sliding-window training for PatchTST (same pattern as ITransformerTrainer) |
| `mamba_trainer.py` | `MambaTrainer` -- sliding-window training for Mamba SSM (same pattern as ITransformerTrainer) |
| `llm_signals/news_analyzer.py` | `ClaudeNewsAnalyzer` -- Claude haiku structured news analysis |
| `llm_signals/narrative_regime.py` | `NarrativeRegimeDetector` -- 4-regime keyword classification |
| `llm_signals/signal_cache.py` | `LLMSignalCache` -- thread-safe TTL cache with background refresh |
| `data/bar_aggregators.py` | `DollarBarAggregator`, `VolumeBarAggregator`: information-driven bar sampling (De Prado AFML Ch.2) |
| `data/schema.py` | Dataclasses for all data types |
| `tft_model.py` | `TFTCryptoModel` -- LSTM+attention temporal model (~500K params), 5th DirichletStacker expert |
| `tft_trainer.py` | `TFTTrainer` -- sliding-window sequence construction, temporal split, early stopping |
| `data/news_sentiment.py` | `NewsSentimentAnalyzer`: CryptoCompare News API headline keyword scoring (2 features: news_sentiment_score + news_sentiment_volume) |
| `chronos_lite.py` | `ChronosLiteModel`: tokenized-OHLCV Transformer (~67K params), DirichletStacker expert |
| `patch_tst_model.py` | `PatchTSTModel`: channel-independent patched Transformer (~200K params), DirichletStacker expert |
| `mamba_model.py` | `MambaCryptoModel`: selective SSM sequential model (~300K params), DirichletStacker expert |
| `kan_model.py` | `KANModel`: Kolmogorov-Arnold Network with B-spline basis (~variable params), 10th DirichletStacker expert |
| `kan_trainer.py` | `KANTrainer`: sliding-window sequences, temporal val split, BCE + early stopping |
| `neural_regime.py` | `NeuralRegimeDetector`: LSTM soft regime assignment via HMM distillation (~13K params) |
| `contract_lifecycle.py` | `ContractLifecycle`: 4-stage lifecycle model (inception→active→settlement→expired) |
| `settlement_risk_model.py` | `SettlementRiskModel`: proximity/oracle/timing/convergence risk scoring |
| `embedding_similarity.py` | `EmbeddingSimilarity`: TF-IDF + optional transformers contract matching |
| `features/liquidity_features.py` | `LiquidityFeatureExtractor`: Amihud illiquidity + Roll spread (4 features) |
| `features/lob_features.py` | `LOBFeatures`: limit order book depth imbalance + book slope |
| `features/efficiency_test.py` | Lo-MacKinlay variance ratio test |
| `features/realized_measures.py` | `RealizedMeasuresExtractor`: realized vol/kernel, bipower variation, jump detection (5 features) |
| `data/coinmetrics_fetcher.py` | `CoinMetricsFetcher`: network health metrics (active addresses, NVT, MVRV) |
| `data/cryptoquant_fetcher.py` | `CryptoQuantFetcher`: exchange flows, whale ratio, stablecoin flows |
| `dist_model.py` | S4 distributional challenger (`crypto_dist_v1`): `CryptoDistModel` LightGBM 49-quantile pinball ensemble over log-returns → sort-repaired monotone CDF → `bracket_pmf_from_cdf` (floor 0.005 + L1 renorm, fail-closed `CoherenceError`); `DistCohortPredictor` cohort-shadow adapter (SingleExpertPredictor duck-type) |
| `dist_training.py` | Dist-challenger sample builder (strict as-of discipline, truncate-and-compare leakage-tested), walk-forward folds w/ settle-time embargo, settle-proxy validation vs `alpha_event_ledger` |
| `dist_eval.py` | RPS-native eval helpers: synthetic Kalshi ladders, naive trailing-30d baseline, market-PMF from real quotes, PIT/coverage, S1-style difficulty bands, paired Wilcoxon |
