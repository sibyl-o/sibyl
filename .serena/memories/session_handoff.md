# Session Handoff

## Last Completed: G1 — Config Drift Fix + Conformal/Meta-Labeler (2026-02-23)

### What was built

**G1: Config Drift Fix** — Fixed systemic config drift where TOML settings were silently dropped.

1. **Schema parity**: `DirectionalStrategyConfig` expanded from 24 to 55 fields (full parity with `DirectionalConfig`). Parity guard test in `tests/unit/config/test_schema_parity.py` prevents future drift.
2. **Factory passthrough**: All 55 schema fields now flow through factory to `DirectionalConfig`. **CRITICAL**: `use_wasserstein_kelly = true` in `paper_crypto_v6.toml` was being silently dropped — paper trading was running standard Kelly.
3. **Loader completeness**: All 9 strategy config types built from TOML (was only 4). Added unknown-key warnings via `_build_dataclass()`.
4. **Conformal intervals**: Wired into Kelly sizing — intersected with Venn-ABERS for tighter bounds.
5. **Meta-labeler injection**: Factory extracts from domain model plugins, passes to DirectionalStrategy.
6. **`default_n_effective`**: Fixed schema default from 250.0 to 2000.0 (Baker-McHale shrinkage).
7. **DomainConfig routing**: `_build_domain_config()` routes unknown keys into `extra` dict without warning.

### Also includes (from prior sessions)
- **F3**: PriceHistoryTracker — shared per-contract ring buffer, wired into LiveTrader + MeanReversion, `sibyl prices` CLI (+56 tests)
- **F4**: EventEngine — EventCalendar (FOMC/CPI/JOBS/GDP/OPTIONS_EXPIRY/CRYPTO_SETTLEMENT), MacroSurpriseDetector, event cooldown + approach boost in DirectionalStrategy (+74 tests)

### Verification
- 4673 unit tests pass, 50 deselected (integration)
- ruff: 0 errors
- mypy: 0 errors

### Current state
- Branch: `main` (all merged and pushed)
- 4673 unit tests + 50 integration (all passing)
- Research registry: 64 items (50 implemented, 14 proposed)
- Source: 245 files (235 Python + 7 R + 3 SQL) + 25 deploy
- ~64K LOC src, ~68K LOC tests

### Natural next steps
- **F5**: CryptoSentimentFetcher — sentiment data sources + new features
- **G2**: Strategy selector wiring — Thompson/Contextual → LiveTrader dispatch (deferred from G1, needs LiveTrader architectural changes)
- **P3 proposed**: drawdown-prediction, stacking-ensemble, TabPFN, tail-GAN, volume-dollar-bars, dynamic-POT-EVT, label-shift, covariance-denoising
- **P4 proposed**: PPO strategy tuning, TFT-crypto, CUSUM breaks, implementation-shortfall, propagator-impact
