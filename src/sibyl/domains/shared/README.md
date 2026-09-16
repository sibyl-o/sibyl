# Shared Domain Utilities

Cross-domain utilities used by multiple domain plugins: event calendars, rating systems, cross-validation, feature testing, macro data infrastructure, sports artifact contracts, and cross-domain signal sharing.

## Components

```
shared/
├── calendar.py             ◀── crypto, economics (event proximity features, FOMC/CPI/JOBS/GDP)
├── event_engine.py         ◀── LiveTrader, DirectionalStrategy (event triggers + surprise detection)
├── glicko2.py              ◀── any sport domain (dynamic ratings with uncertainty)
├── cpcv.py                 ◀── crypto trainer (backtest overfit detection)
├── becker_loader.py        ◀── longshot fader (historical trade analysis)
├── feature_testing.py      ◀── crypto trainer (feature significance testing)
├── tail_gan.py             ◀── crypto trainer (synthetic tail-risk augmentation)
├── fomc_analysis.py        ◀── economics, crypto (FOMC text keyword scoring)
├── logit_diffusion.py      ◀── crypto (jump-diffusion pricing for prediction markets)
├── macro_provider.py       ◀── economics, equities (shared FRED parquet reader, 19 series)
├── cross_domain_signals.py ◀── economics, equities (bidirectional regime/consensus/sector signals)
└── fmp_macro_fetcher.py    ◀── economics, equities (sector perf, treasury rates, risk premium)
```

## FOMC/CPI/JOBS/GDP Calendar (calendar.py)

Static FOMC, CPI, JOBS (non-farm payrolls), and GDP release dates for 2024-2027, sourced from the Federal Reserve and BLS.

| Function | Returns |
|----------|---------|
| `days_until_next_fomc(dt, *, contract)` | Days to next FOMC announcement |
| `hours_since_last_fomc(dt, *, contract)` | Hours since last FOMC (for post-event drift) |
| `days_until_next_cpi(dt, *, contract)` | Days to next CPI release |
| `is_fomc_week(dt, *, contract)` | Boolean: is this FOMC week? |
| `days_until_next_jobs(dt)` | Days to next Jobs Report (no contract -- see below) |
| `days_until_next_gdp(dt)` | Days to next GDP advance release (no contract -- see below) |

`contract` is a **required keyword with no default**, of type `CalendarContract`.
Two trainers produce these features and they do not agree, so there is no single
correct answer -- only the answer each model was trained on:

| Member | Semantics | Who trains on it |
|--------|-----------|------------------|
| `CalendarContract.INSTANT` | Elapsed time from the statement instant, strict `>` | crypto (its trainer builds features through the same Python extractor), equities, cross-domain |
| `CalendarContract.ET_CIVIL_DAY` | The whole Eastern civil day, compared inclusively | economics (`bayesian/train_economics_v3.R` works in timezone-free R `Date` objects) |

Passing the wrong member is a train/serve skew, so the module fails closed in both
directions: omitting `contract` is a `TypeError`, and a value that is not a member
of the enum (`None`, the raw string `"et_civil_day"`) is also a `TypeError` rather
than silently taking one of the branches. `dt` must be timezone-aware.

`days_until_next_jobs` / `days_until_next_gdp` deliberately keep the single-contract
signature: `train_economics_v3.R` defines no jobs/GDP calendar feature, so there is
no second contract for them to represent. Give them one when an R-trained model
first consumes them.

Used by:
- `CryptoFeatureExtractor` -- 6 event calendar features (`INSTANT`)
- `EconomicsFeatureExtractor` -- 4 calendar features (`ET_CIVIL_DAY`)
- `EquitiesFeatureExtractor`, `CrossDomainSignalProvider` (`INSTANT`)

FOMC times are in UTC (announcement ~2:00 PM ET = 18:00-19:00 UTC).

## Glicko-2 Rating System (glicko2.py)

Sport-agnostic implementation of Glickman's Glicko-2 algorithm (2013). Extends Elo with:

| Property | Description |
|----------|-------------|
| `mu` (rating) | Team strength on internal scale (0.0 = 1500 Elo) |
| `phi` (deviation) | Uncertainty in rating -- increases when team is inactive |
| `sigma` (volatility) | Consistency of performance -- detects regime changes |

Key classes:

| Class | Purpose |
|-------|---------|
| `Glicko2Rating` | Dataclass: mu, phi, sigma, with `elo` and `rd` properties |
| `Glicko2System` | `update_ratings(team, opponents, scores)` using Algorithm 5.1 |

Constants: scale factor = 173.7178, default phi = 350/scale, default sigma = 0.06.

No external dependencies -- uses only `math` stdlib.

## CPCVSplitter (cpcv.py)

Combinatorial Purged Cross-Validation from De Prado's AFML Ch. 12. Detects backtest overfitting.

| Method | Purpose |
|--------|---------|
| `split(timestamps, n_groups, n_test_groups)` | Generate C(N,k) combinatorial splits with temporal purge |
| `evaluate(timestamps, X, y, model_factory)` | Run all splits, compute in-sample and OOS scores |
| `probability_of_backtest_overfit()` | PBO: fraction of splits where IS-best underperforms OOS |
| `deflated_sharpe_ratio()` | Haircut Sharpe for multiple testing (Bailey & de Prado) |

Key dataclasses:

| Class | Fields |
|-------|--------|
| `CPCVSplit` | train_indices, test_indices, train_groups, test_groups |
| `CPCVResult` | pbo, n_splits, is_scores, oos_scores, deflated_sharpe |

PBO < 0.5 is acceptable. Pure numpy/scipy, no ML dependencies.

## Becker Dataset Loader (becker_loader.py)

Optional module for loading the 33GB+ Kalshi historical trades parquet from Becker (2025). The dataset is NOT included in the repo.

| Function | Purpose |
|----------|---------|
| `load_becker_trades(path)` | Read parquet with essential columns |
| `bucket_analysis(df)` | Reproduce Becker's price-bucket win rates |
| `simulate_fading(df, threshold)` | Walk-forward longshot fading simulation |

Key dataclasses:

| Class | Fields |
|-------|--------|
| `BucketResult` | bucket_lo, bucket_hi, n_trades, yes_win_rate, roi_yes, roi_no |
| `FadingResult` | n_trades, total_profit_cents, roi, max_drawdown_cents, sharpe_ratio |

Used by `LongshotFaderStrategy` calibration.

## Target Permutation Test (feature_testing.py)

Null-distribution feature importance test. Trains XGBoost on permuted targets to build a null distribution of "random" importances. Features whose real importance does not significantly exceed the null are noise.

| Function/Class | Purpose |
|----------------|---------|
| `target_permutation_test(X, y, names)` | Run test with N permutations, return p-values per feature |
| `PermutationResult` | p_values, real_importances, `.significant` / `.insignificant` properties |

Parameters: `n_permutations=20`, `significance_level=0.05`

Simpler and faster than BorutaSHAPSelector. No SHAP dependency. Wired into crypto trainer as `use_target_permutation` flag.

## Component Table

| File | Purpose |
|------|---------|
| `calendar.py` | FOMC/CPI release dates (2024-2027), proximity functions |
| `glicko2.py` | `Glicko2System`, `Glicko2Rating` -- sport-agnostic dynamic ratings |
| `cpcv.py` | `CPCVSplitter` -- CPCV, PBO, Deflated Sharpe (De Prado AFML Ch. 12) |
| `becker_loader.py` | Kalshi historical trades parquet loader (optional 33GB dataset) |
| `event_engine.py` | `EventEngine`, `EventCalendar`, `MacroSurpriseDetector` -- event triggers + post-event surprise detection |
| `feature_testing.py` | `target_permutation_test()` -- p-value per feature via null distribution |
| `tail_gan.py` | `TailGAN` -- WGAN-GP for synthetic tail-risk training samples (extreme-quantile augmentation) |
| `fomc_analysis.py` | `FOMCMinutesAnalyzer` -- keyword hawkish/dovish scoring of local FOMC text files (2 features) |
| `logit_diffusion.py` | `LogitDiffusionCalibrator` (EM jump/diffusion separation), `implied_belief_vol()`, `first_passage_prob()`, `is_post_jump()` -- logit jump-diffusion pricing for prediction markets |
| `macro_provider.py` | `MacroDataProvider` -- shared FRED parquet reader across economics + equities, 19 series, TTL-cached 4hr |
| `cross_domain_signals.py` | `CrossDomainSignalProvider` -- bidirectional economics↔equities signals via DomainRegistry (regime/consensus/fed → equities; sector rotation/credit spread/VIX → economics), `get_housing_energy_stress()` composite housing+energy signals |
| `fmp_macro_fetcher.py` | `FMPMacroFetcher` -- sector performance, treasury rates, market risk premium from FMP API |
| `sports_artifacts.py` | NFL/MLB/NHL saved score membership, frozen adopted feature formulas, model schema and artifact digest checks |
| `sports_validation.py` | Disjoint evaluation rows scored with static serving transforms; common labeled game comparisons for sports promotion |
| `__init__.py` | Package init |

## Sports artifact contracts

New NFL/MLB/NHL training bundles include `sports_artifact.json` and
`sports_validation.json`. The manifest binds the actual model and calibrator
files, feature order, adopted formulas and raw score membership. Training and
serving evaluate the same saved pointwise formulas without querying FeatureStore
at inference time. Cross-row formulas have no supported single-game contract.

Promotion verifies the saved evaluation rows and compares identical game IDs and
labels using the static serving probabilities. Calibration and early-stopping
rows cannot contribute to that evaluation. `validation_partitions` keeps entire
NFL season/week or MLB/NHL provider game-date groups together, with calibration
strictly before final evaluation. Legacy artifacts without this
evidence require an offline evaluation or refit before they can pass the gate;
the gate does not invent evidence or discard a historical floor. These checks do
not certify optional runtime Bayesian or adaptive-calibration layers.
