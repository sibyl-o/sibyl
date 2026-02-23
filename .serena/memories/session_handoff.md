# Session Handoff

## Last Completed: F1+F2 — Strategy Gap Closure: Mean-Reversion + Settlement Rules (2026-02-23)

### What was built

**F1: MeanReversionStrategy** — Standalone TradingStrategy that fades probability overshoots using Bollinger-band Z-scores.
1. **`src/sibyl/trading/mean_reversion.py`** (NEW, ~280 LOC) — `MeanReversionStrategy(TradingStrategy)` + `MeanReversionConfig(StrategyConfig)`: per-contract deque ring buffer (configurable lookback=50), Z-score entry/exit triggers (|z|>2.0 entry, |z|<0.5 exit), velocity filter (only trade when price decelerating), time decay (scale size by days-to-expiry), cold-start protection (min_observations=20), exit signals for open positions.
2. **`src/sibyl/markets/base.py`** — Added `expiration: datetime | None = None` field to `MarketData` dataclass.
3. **`src/sibyl/config/schema.py`** — Added `MeanReversionStrategyConfig` + `mean_reversion` field on `StrategyConfigs`.
4. **`src/sibyl/cli/factory.py`** — Added `mean_reversion` case in `create_strategy()`, added to candidate strategy list.
5. **`src/sibyl/trading/__init__.py`** — Lazy imports for `MeanReversionConfig`/`MeanReversionStrategy`.
6. **`research/registry.json`** — Added `mean-reversion-strategy` (status: implemented).
7. **Tests**: 41 tests in `tests/unit/trading/test_mean_reversion.py`.

**F2: SettlementRuleEngine** — Timezone-aware settlement zone detection with edge boost for high-confidence near-settlement crypto trades.
1. **`src/sibyl/domains/crypto/settlement_rules.py`** (NEW, ~225 LOC) — `SettlementRuleEngine` + `SettlementWindow` dataclass: parses Kalshi crypto contract IDs (both numeric and alpha formats), computes settlement time in ET (DST-correct via zoneinfo), `is_in_settlement_zone()`, `hours_to_settlement()`, `settlement_edge_boost()` (linear interpolation [1.0, 1.5] for confidence>0.7).
2. **`src/sibyl/trading/directional.py`** — Added `use_settlement_boost`, `settlement_zone_hours`, `settlement_edge_boost` fields to `DirectionalConfig`. Wired settlement boost logic after options-divergence block in `on_market_data()`.
3. **`src/sibyl/config/schema.py`** — Added 3 settlement fields to `DirectionalStrategyConfig`.
4. **`src/sibyl/cli/factory.py`** — Wired settlement config fields into `DirectionalConfig`.
5. **`research/registry.json`** — Added `settlement-rules-engine` (status: implemented).
6. **Tests**: 41 tests in `tests/unit/domains/crypto/test_settlement_rules.py`, 13 tests in `tests/unit/trading/test_directional_settlement.py`.

### Also included (from P3/Phase 5 worktree, merged same session)
- 6 new P3 modules (adverse selection, alpha decay, expiry scaler, VPIN gate, microarb, sample weights)
- Polymarket wash discount in LiquidityGate
- ExpiryGammaScaler + VPIN gate wired into strategy/risk layers
- Sample uniqueness in crypto trainer + CLI
- 8 registry items marked implemented (39→47/62)

### Verification
- 4568 unit tests pass, 50 deselected (integration)
- ruff: 0 errors
- ~243 source files + 25 deploy files

### Current state
- Branch: `main` (feature/f1-f2-strategy-gap merged, branch deleted)
- 4568 unit tests + 50 integration (all passing)
- Research registry: 62 items (48 implemented, 14 proposed)
- Trained models: NFL v3 (production), Crypto v6 (production), Crypto v7 (experimental A/B)

### Natural next steps (F-series roadmap)
- **F3**: PriceHistoryTracker — shared per-contract price history service wired into LiveTrader
- **F4**: EventEngine — transform FOMC/CPI calendar into active event-triggering system
- **F5**: CryptoSentimentFetcher — sentiment data sources + 5 new features
- **F6**: VPIN toxicity gate + alpha decay monitor (partially done via P3)
- **F7**: WebSocket streaming integration
