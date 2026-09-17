# Economics Domain

Macro contracts on Kalshi use rule baselines and optional Bayesian artifacts.
CPI and individual FOMC decisions have explicit versioned target contracts;
other families retain their existing models and settlement limitations.

## CPI and Fed target contracts

| Family | Supported outcome | Prediction and settlement |
|--------|-------------------|---------------------------|
| `KXCPI-{YY}{MON}-T{signed strike}` | Original BLS headline CPI-U, seasonally adjusted monthly change, reported to one decimal; strictly greater than strike | Named monthly inputs and a rounded-value CDF cutoff; original archived BLS release |
| `KXFEDDECISION-{YY}{MON}-H0` | No change to the target range | One normalized five-category distribution; dated FOMC Committee statement |
| `...-H25` / `...-H26` | Exactly +25bp / greater than +25bp | Same distribution and source |
| `...-C25` / `...-C26` | Exactly -25bp / less than -25bp | Same distribution and source |

`targets.py` defines the predicates and versioned IDs. CPI equal to its strike
settles NO. Revised `CPIAUCSL` levels and effective `DFF` changes do not establish
these original contract outcomes. Unsupported bare/B CPI shapes, old Fed C1/C2/I
forms and FEDCOMBO serving return zero confidence with a refusal reason.
Recognized CPI/Fed release periods remain available to group existing portfolio
exposure even when their target geometry is unsupported.
Missing, corrected, delayed or ambiguous official releases remain pending;
no-publication/cancelled-meeting contingency rules are not implemented.

The settlement factory admits original CPI/FOMC records to `data/economics/original_releases`
(override with `SIBYL_ECONOMICS_RELEASE_ARCHIVE`) before resolving. `data/release_archive.py`
preserves the parsed HTML and checks it on reads; conflicting records cannot overwrite
the first source. `realized_source` carries the compact source snapshot through both
settlement paths and the ledger, using the shared nullable migration 068 from the
weather draft. Source issuance checks the archive again even for cached observations.
Keep this directory on retained storage; it is not automatically backed up or replicated.
See [the source-lineage audit](../../../../docs/audits/2026-09-16-economics-source-lineage.md).

Monthly CPI accepts only target/period/time-qualified nowcast or consensus data,
or the previous original BLS monthly release. Existing Cleveland/FRED YoY
fallbacks still serve annual consumers and cannot become monthly inputs. No
automatic Cleveland monthly or monthly FMP consensus adapter is enabled.

CPI artifacts must declare `us_cpi_u_sa_mom_pct_reported_1dp_v1`, original BLS
training provenance, indicator CPI and a distributional output. Existing YoY or
global binary artifacts are incompatible. Global binary Fed artifacts cannot
price the five categories. Their presence causes refusal rather than fallback.
No compatible replacement was trained, promoted or deployed by this change.

Fed rule scores are normalized as a complete partition; a complete valid quote
vector from the same event can be blended. This is a heuristic baseline, with
no new calibration claim. Independent per-category calibration is excluded
because it would destroy the partition. Maximum confidence remains 0.65.

## Features and data refresh

`EconomicsFeatureExtractor` emits 88 features. The new monthly fields are
`cpinow_mom_estimate`, `consensus_cpi_mom` and `prior_cpi_mom`; annual CPI features
retain their original meaning. See `features.py` for the current inventory.
The plugin reads a TTL-cached `MacroDataProvider` on each context request and
passes the same snapshot to nowcast fallback code. An expired cache sees newly
written parquet data, including after empty startup. This does not guarantee
that the upstream ingestion process wrote fresh observations.

## Training, evaluation and online updates

`bayesian/train_economics_cpi.R --original-releases releases.json --vintage-dir vintages --fit-before <UTC-cutoff>` requires retained original BLS releases and explicit daily FRED vintages. `data/vintage_archive.py` captures/imports bounded official responses with request identity, raw bytes, hashes and actual capture time. It never represents a later retrieval of an old upstream vintage as a contemporaneous capture.

`historical_context.py` constructs original monthly CPI inputs with the same serving feature extractor, using the previous New York date's FRED vintage and preceding original CPI release. The R preparation helper calls this Python path; fitted-row standardization is reversed on export, and cutoff/input metadata survives artifact save/load. Synthetic output remains incompatible with serving.

`evaluation.py` freezes one explicit CPI holdout and separate event contexts before either autopilot contender runs. Set `SIBYL_ECONOMICS_EVALUATION_PLAN` to a `cpi_pit_holdout_v1` plan with retained source paths, periods and thresholds. Both artifacts must reproduce their declared training inputs, satisfy `trained_through < fit_before < first holdout decision`, and share the same evaluation cohort/input hashes. Missing proof and unevaluated economics bootstrap are refused. This binds declared metadata to retained inputs; it does not attest when a training process ran or establish empirical skill. Other economics families retain separate evaluation gaps.

See [the historical evaluation audit](../../../../docs/audits/2026-09-17-economics-pit-evaluation.md) for the plan format and limits. No real captures, training, promotion or deployment were performed; the generic retraining schedule is not configured to produce these CPI artifacts automatically.

`EconomicsBacktester.generate_cpi_events()` returns no rows without explicit
validated release records. Refused/failed predictions produce no quality or PnL
row; a valid 50% forecast can still be scored. Generated events use default or
synthetic prices, including default 50 cents for CPI: simulated PnL is not
historical executable market performance across any family.

The settlement bus lacks authenticated scalar release evidence and release-level
deduplication for posterior updates. CPI, FED_DECISION, FED_COMBO and all explicit
target-specific experts therefore refuse binary online updates. Historical
rows and on-disk legacy posteriors are not rewritten.

See [the successor audit](../../../../docs/audits/2026-09-16-economics-target-contracts-audit.md)
for source links, regressions and activation limits.

## Contract Generator

`generate_paper_contracts()` currently returns an empty list. The retired strike-less event tickers cannot establish actual market outcomes. Configured contracts remain the input until a real venue strike-discovery path is implemented; the generator does not invent a current strike ladder.

## Data Sources

| Source | Series / Endpoint | Usage |
|--------|-------------------|-------|
| FRED API | DFF (fed funds rate) | Current rate, regime detection |
| FRED API | DGS10, DGS2 | Yield curve, term spread |
| FRED API | VIXCLS | Volatility regime |
| FRED API | DTWEXBGS | Dollar index, trend |
| FRED API | ICSA, CCSA | Weekly claims (leading indicators) |
| FRED API | IPMAN, MANEMP | Manufacturing PMI, employment |
| FRED API | T10YIE, T5YIFR | Inflation expectations (breakeven) |
| FRED API | BAMLH0A0HYM2 | High-yield spread |
| FRED API | UNRATE, CPIAUCSL, GDPC1, PAYEMS, PCE | Prior actuals |
| FMP API | Treasury rates, sector performance | Real-time macro |
| CrossDomainSignalProvider | Equities signals | Sector rotation, credit spread proxy |
| Shared calendar | FOMC/CPI dates | Event proximity features |

### Data Fetchers

| Fetcher | Source | Fallback |
|---------|--------|----------|
| `NowcastFetcher` | Atlanta Fed GDPNow, Cleveland Fed CPI nowcast | FRED proxy series (GDPC1, CPIAUCSL) |
| `FedWatchFetcher` | CME FedWatch | Kalshi rate cut contract prices |
| `ConsensusFetcher` | Consensus economics API | Cached prior values |
| `FedStatementFetcher` | federalreserve.gov (live scraping) | Local FOMC text files |

## Component Table

| File | Purpose |
|------|---------|
| `plugin.py` | `EconomicsDomainPlugin` -- feature health groups, macro data injection |
| `parser.py` | `EconomicsContractParser` -- 7 indicator patterns + generic fallback (10 prefixes) |
| `model.py` | Exact CPI/Fed target pricing and artifact refusal; legacy models for other families |
| `features.py` | `EconomicsFeatureExtractor` -- 88 features with isolated monthly CPI inputs |
| `targets.py` | Versioned CPI/Fed outcomes, strict CPI predicates and exact/tail Fed categories |
| `contract_generator.py` | `generate_paper_contracts()` -- upcoming macro event IDs |
| `bayesian_expert.py` | `EconomicsBayesianExpert` -- regime-switching Stan model, online updating |
| `bayesian_update_subscriber.py` | `BayesianUpdateSubscriber` -- SettlementBus subscriber for online regime learning |
| `backtest.py` | `EconomicsBacktester` -- historical event replay with Brier/calibration/PnL scoring |
| `prediction_cache.py` | Feature cache with 48h TTL for expensive API calls |
| `data/official_releases.py` | Original BLS/FOMC source parsing, process cache and offline CPI dataset validation |
| `data/nowcast_fetcher.py` | Existing GDP/annual CPI fetching plus explicit monthly target metadata |
| `data/fedwatch_fetcher.py` | FedWatch probabilities with Kalshi fallback |
| `data/consensus_fetcher.py` | Consensus estimates for macro indicators |
| `data/fed_statement_fetcher.py` | FOMC statement text scraping + local cache |
| `bayesian/` | Stan models + R training scripts (see below) |

### Bayesian Training Artifacts

| File | Purpose |
|------|---------|
| `bayesian/regime_switching.stan` | v1: 2-regime HMM logistic regression |
| `bayesian/regime_switching_distributional.stan` | v2/v3: distributional model with constant sigma per regime |
| `bayesian/train_economics.R` | v1 training (17 features, 310 weekly observations) |
| `bayesian/export_posterior.R` | v1 posterior export |
| `bayesian/train_economics_v2.R` | v2/v3 training (32→15 features, distributional outcome) |
| `bayesian/export_posterior_v2.R` | v2/v3 export (un-standardizes coefficients, sigma_regimes) |
| `bayesian/train_economics_v3.R` | v3 training (treedepth=14, adapt_delta=0.97) |
| `bayesian/train_economics_cpi.R` | Original monthly CPI model input path (K=1, 6 features), no revised-index labels |
| `bayesian/cpi_original_releases.R` | Shared Python source validation and exact previous-month data preparation |
| `bayesian/export_posterior_cpi.R` | Target, source-digest and feature-vintage metadata export |

## Historical Bayesian Experts

The labels and metrics below describe existing artifacts; they do not override
the CPI/Fed compatibility checks above or establish the current registry state.

### v1 (Historical production label)

| Metric | Value |
|--------|-------|
| Training data | 310 weekly FRED observations (2020-2026) |
| Posterior draws | 4000 (4 chains × 1000) |
| Regimes | 2 (hawkish, dovish) |
| Features | 17 (matching Python extractor groups 1-5) |
| Rhat max | 1.003 |
| ESS bulk min | 1438 |
| Divergences | 0 |
| Transition | [[0.983, 0.017], [0.030, 0.970]] |
| Artifact | `models/economics_bayesian_v1/bayesian/posterior.json` |

### v2 (Deprecated — superseded by v3)

| Metric | Value |
|--------|-------|
| Training data | 318 weekly observations |
| Features | 15 (reduced from 32 for parameter-to-observation ratio) |
| Model type | Distributional: continuous outcome in bps, constant sigma per regime |
| Rhat max | 1.008 |
| ESS bulk min | 720 |
| Divergences | 0 |
| Sigma | Regime 1: 6.15 (high var) vs Regime 2: 1.63 (low var) |
| Transition | [[0.987, 0.013], [0.008, 0.992]] |

### v3 (Historical staging label)

| Metric | Value |
|--------|-------|
| Features | Expanded to match 65-feature Python extractor (57 base + 8 KOL-thesis stress) |
| MCMC | treedepth=14, adapt_delta=0.97 (improved convergence) |
| Per-indicator | Additional CPI-specific K=1 Stan model (6 features) |
| Artifact | `models/economics_bayesian_v3/bayesian/posterior.json` |

### Training

```bash
# Install R deps (once)
Rscript -e 'install.packages(c("arrow","posterior"), repos="https://cloud.r-project.org")'
Rscript -e 'install.packages("cmdstanr", repos=c("https://stan-dev.r-universe.dev","https://cloud.r-project.org"))'
Rscript -e 'cmdstanr::install_cmdstan(cores=8)'

# Train v1
Rscript src/sibyl/domains/economics/bayesian/train_economics.R \
  --output models/economics_bayesian_v1/bayesian

# Train v3
Rscript src/sibyl/domains/economics/bayesian/train_economics_v3.R \
  --output models/economics_bayesian_v3/bayesian

# Smoke test (synthetic data)
Rscript src/sibyl/domains/economics/bayesian/train_economics.R --test --output /tmp/econ_test
```
