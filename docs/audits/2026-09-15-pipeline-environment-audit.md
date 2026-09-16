# Economics and weather pipeline audit — 2026-09-15

## Scope and evidence

Audited source baseline: `4213fe4cde18738060cc66292bddfc8ff9658751` (`origin/main` supplied by the parent audit). Worktree: `/private/tmp/sibyl-pipeline-environment-20260915`. This report distinguishes repository intent from current deployment: no service was restarted, no model was trained or promoted, and no ledger row was changed. The parent audit owns timestamped gmk observations.

Serena tools were unavailable in this agent's tool inventory. Navigation used targeted file reads, symbol listings from Python AST, and scoped reference searches. The repository `CLAUDE.md` and debugging/test/verification skills were read. The existing weather station-local settlement-day fix was inspected and retained.

**Conclusion:** the pipeline has real end-to-end wiring, but passing unit tests do not establish correct market meaning. Four bounded defects are fixed in this draft. Weather compact-contract geometry/station provenance and economics CPI/Fed target meaning remain material blockers to claiming valid forecasts or promotion evidence.

## Wiring matrix

Paths are repository-relative; line numbers refer to this draft after its fixes.

| Stage | Economics | Weather | Result / limit |
|---|---|---|---|
| Service → configuration | `deploy/systemd-user/sibyl-paper-economics.service:14` runs `sibyl run --paper --config configs/paper_economics.toml --domain economics`. Config pins registry sentinel `@production` and disables generated contracts. | `deploy/systemd-user/sibyl-paper-weather.service:14` reads `/etc/sibyl/paper_weather.toml`; ensemble unit reads its separate `/etc` config. Repository weather config pins `models/weather_v2`. | Source documents intended commands, not proof that services are active or `/etc` equals the repository. |
| Other entrypoints | `scripts/paper_mm_kalshi.py:53` has its own economics ticker list; `:208` constructs a model directly, defaulting to `models/economics_bayesian_v3`. | `deploy/systemd/sibyl-paper-weather-fx.service:31` launches `scripts/paper_weather_fx.py`, a separate ForecastEx simulation. | These paths do not inherit the canonical directional config. MM's list still contains March–May 2026 and legacy `C1`/YoY CPI forms. |
| Factory → artifact | `src/sibyl/cli/factory.py:733` now resolves economics sentinels before configuring its plugin. `domains/economics/model.py:164` loads `bayesian/posterior.json` and per-indicator artifacts beneath it. | `cli/factory.py:763` now resolves weather sentinels. `domains/weather/model.py:194` loads bias, XGBoost, calibration and Bayesian artifacts from that path. | **Fixed:** literal sentinel paths no longer silently select fallback models. Missing registry entries raise; shared registry exception propagation is owned by the parent audit. A plain filesystem path remains a pin. |
| Discovery / parser | `domains/economics/parser.py:167` extracts indicator, period, strike and direction; `cli/factory.py:2053` respects `auto_generate_contracts`. | `cli/factory.py:1748` discovers real Kalshi tickers; `domains/weather/market_scanner.py:147` parses ticker text. `domains/weather/parser.py:211` currently interprets compact `B` as below. | Economics curated-list freshness is manual. Weather market geometry is discarded; **open blocker WX-1** below. |
| Data / prediction context | `cli/factory.py:4065` loads FRED parquet at startup; `domains/economics/plugin.py:111` supplies that macro snapshot plus optional nowcast, consensus, FedWatch and statement signals. | `domains/weather/plugin.py:63` synchronously reads the forecast cache. `forecast_feeder.py:24` drives refresh; `strategy_wrapper.py:91` warms the first observed city/date before scoring. | **Fixed:** multi-domain factory runs now wrap weather when it is one member of `domain_names`. Economics macro data remains a startup snapshot. |
| Calendar / availability | Settler uses the FOMC effective-day availability check, monthly release prefilters, and explicit GDP quarter rows. | Fetchers request station-local timezone and reject old cache files without that basis. `station_tz.py:105` gates settlement on a closed local day plus margin. | Existing local-day settlement fix retained. `forecast_service.py:103` still starts refresh dates at UTC today, excluding a still-open prior local date after UTC midnight. |
| Forecast → signal / risk | `domains/economics/model.py:293` emits features and trained feature names for quality checks; directional strategy and shared `RiskManager` own trading gates. | `domains/weather/model.py:405` blends forecast/CDF/XGBoost; coherent ladder memo feeds normal signals and baseline observations. Ensemble has additional probability calculations. | Shared signal/risk paths are covered by the parent audit. Weather custom strategy/CRPS semantics are affected by WX-1. |
| Settlement | `cli/factory.py:4682` creates the economics settler; `_monthly_levels` now selects exact reference and previous months, then returns outcome plus observed scalar. | `cli/factory.py:5676` creates the weather settler, waits for local-day closure, batches NWS reads, returns outcome plus observed scalar. | **Fixed:** monthly backlog no longer uses the release month's value; missing/ambiguous/non-finite reference data remains pending. Weather station and bounded-market outcomes remain wrong for the concrete WX-1/WX-2 cases. |
| Ledger / scoreboard | `cli/factory.py:103` subscribes the alpha ledger before scoreboard; economics binary scoring is enabled in `monitoring/scoreboard.py:134` and threshold prefixes are selected at `:1169`. | Forecast-only rows are settled directly before measurement fanout; `scoreboard.py:148` enables weather CRPS and `:2641` dispatches it. | Wiring exists; economics Fed outcomes are outside the threshold scoreboard family. Weather CRPS's cumulative-threshold assumption conflicts with actual compact Kalshi partition markets. |
| Online update | `domains/economics/bayesian_update_subscriber.py:57` updates the global expert and periodically saves it. | `domains/weather/bayesian_update_subscriber.py:81` updates bias using cached forecast features and observed weather. | **Fixed:** economics uses `event.prob_yes` and skips unknown probability side. Cache loss on restart and global-only economics update routing remain limitations. |
| Retraining / promotion | `autopilot/retrain_loop.py:52` invokes Bayesian training. `:1164` runs the economics backtester against curated historical events. | `autopilot/retrain_loop.py:50` invokes weather training; `:1249` explicitly returns empty backtest metrics (`NO_BASELINE`). | Weather automatic gate evidence is unimplemented. Economics evaluation has no loaded historical macro context and uses incorrect CPI/Fed labels; it is not reliable out-of-sample promotion evidence. Pretraining services are intentionally stubs (`scripts/pretrain_runner.py:39`). |

## Fixed defects and reproductions

### ENV-1 — Registry identity and served artifacts diverged

`configs/paper_economics.toml` requests `@production`. The old economics branch forwarded that literal to the plugin, whose model tried `Path("@production") / "bayesian" / "posterior.json"`. Registry-derived measurement identity could therefore name a production model whose posterior was never loaded. Weather used the same inconsistent path treatment when configured with a sentinel.

The regressions write real miniature model artifacts, resolve them through each supported sentinel, then verify an actual loaded economics posterior or weather bias-corrected temperature. Before the fix, eight sentinel cases failed, both missing-entry cases failed to raise, and both explicit-path control cases passed. The fix uses the existing common resolver; it adds no new promotion policy.

### ENV-2 — Multi-domain weather scored a cold cache

`create_live_trader` only applied `WeatherStrategyWrapper` when the unsplit argument equaled `"weather"`. For `"nfl,weather"` or `"weather,nfl"`, the plugin existed but its forecast service was never refreshed. Both new tests reached the real plugin context at the child scoring boundary and failed with missing `forecast_high_f`. Membership in the already-parsed domain list now selects the existing wrapper.

Independent review then found a composition regression: the wrapper hid the child's `set_shadow_forecaster` hook. In a mixed crypto/weather book, the trader retained the crypto shadow forecaster while the child strategy never received it. The wrapper now forwards attachment and explicit `None` detachment to a supporting child. Four factory regressions using the real wrapper, forecaster, and directional/hybrid strategies in both domain orderings failed before this follow-up and pass after it. Unsupported children retain an explicit warning.

### ENV-3 — Monthly economics settlement used the wrong reference period

The prior implementation checked that a series extended at least through the data month, then called `latest_value` / `change_value` using the **following month's release date**. On replay after another print arrived, July contracts read August changes. A hole in July also passed the old latest-date check.

Reproduction: June/July/August CPI levels `300.0, 300.3, 303.303` should give July `0.1%`; the old settler used August `1.0%` and settled `KXCPI-26JUL-T0.3` YES. Payroll levels `160000, 160100, 160600` should give July `100k`; the old settler used August `500k` and reversed `KXPAYROLLS-26JUL-T150000` too. NaN/Inf levels could also append a false outcome with a non-finite realized value.

Exact current/prior month-start selection now produces the correct scalar regardless of later rows. Both periods must exist unambiguously and be finite; otherwise the contract is pending. This is a forward code fix only: it does not rewrite historical outcomes, resolve release-vintage policy, or alter published-threshold rounding conventions.

The final pre-push civil-day gate caught an unnamed `.dt.date` conversion in this new selector. FRED's observation dates are reference labels, encoded at midnight UTC by `macro_fetcher.py:166` and normalized by `MacroDataProvider._load_uncached`; dropping the display timezone can shift a valid label into the preceding month. The selector now compares typed timestamps directly with month-start labels derived using `day_bounds(..., Basis.INTERNAL_UTC)`. Known legacy naive frames are restored to UTC. Equivalent aware representations preserve their instant; shifted/intraday or untyped target labels remain pending. No civil baseline exemption was added.

### ENV-4 — NO-side economics settlements inverted the Bayesian update

`SettlementEvent.predicted_prob` is side-relative while `outcome` is YES-relative (`learning/settlement_bus.py:132`). The economics subscriber passed the former unchanged into likelihood computation. With symmetric priors and P(YES)=0.2, a YES outcome should update the posterior to `[0.2, 0.8]`; a NO position with stored P(NO)=0.8 instead produced `[0.8, 0.2]`. The real-expert regression demonstrates that inversion. Another regression showed unknown-side history changed the posterior rather than abstaining.

The subscriber now uses the existing `prob_yes` normalization and skips unknown-side events before updating or persisting state.

## Open correctness findings

### WX-1 — Compact Kalshi temperature brackets are treated as cumulative thresholds

**High severity; confirmed with source and the venue's own rules.** The [Kalshi Chicago market page](https://kalshi.com/markets/KXHIGHCHI) identifies `KXHIGHCHI-26JUN16-B75.5` as the interval **75–76°F**, with a mutually exclusive event. Its primary rule is a bounded range, not a below-75.5 contract. The [API documentation](https://docs.kalshi.com/getting_started/targets_and_milestones) identifies `floor_strike` and `cap_strike` as numeric strike metadata.

Current parser/model/settler/CRPS all treat `B` as below. A local reproduction on this HEAD produces P(YES)=0.99 for that `B75.5` contract with a 50°F forecast, although 50°F is far outside its range. The settler would similarly resolve a 50°F observed high YES. `monitoring/weather_crps.py:35` then complements the bounded market's probability as if it were a CDF threshold. Existing tests largely encode the mistaken market meaning and therefore pass.

A complete correction must preserve authoritative market geometry through discovery, parsing, prediction, independent ensemble probability paths, baseline observation recording, settlement, and scoring. It must distinguish real compact Kalshi partitions from synthetic legacy/ForecastEx threshold contracts. Historical ledger rows cannot be reinterpreted using corrected parser semantics without provenance/versioning. The companion `codex/pipeline-weather-geometry-audit-2026-09-15` draft documents every affected surface and provides an offline reproduction. No partial runtime guard was added: model-only abstention is bypassed by independent strategies, while parser rejection erases existing-position risk groups and changes historical interpretation.

### WX-2 — Chicago's configured observing station differs from the venue rule

The same official Kalshi page names **Chicago Midway** and the final NWS Daily Climatological Report. `domains/weather/data/nws_fetcher.py:30` uses **KORD (O'Hare)**, and its IEM fallback uses ORD too (`:56`). These are different observing stations. Additionally, reconstructed METAR extrema are not proven equivalent to the venue's final daily report; the venue explicitly distinguishes preliminary methods and rounding. Merely fixing timezone closure cannot fix station/product provenance. A safe correction needs venue/station mapping and historical-cohort handling, not a silent change to old realized values.

### EC-1 — CPI forecast/training units disagree with live settlement units

`configs/paper_economics.toml` lists MoM CPI thresholds `0.1/0.2/0.3`; the settler computes MoM percentage. However, `distribution_model.py:46` describes CPI YoY and defaults its mean to `2.5`; `:155` takes `prior_cpi_yoy`. `bayesian/train_economics_cpi.R:128` explicitly trains a 12-month percentage change. `model.py:345` feeds the live threshold directly to that expert. `backtest.py:350` also labels `KXCPI` as YoY, so current evaluation can agree with the wrong target definition.

The registry wiring fix makes the configured artifact reachable; **that is not evidence the CPI artifact is appropriate**. Target-unit metadata and matching training/serve/settle/backtest contracts are a prerequisite to trusting that family. No model was activated or retrained in this audit.

### EC-2 — Fed prediction metadata disagrees with the already-corrected settler

`parser.py:329` multiplies the ticker integer by 25 and maps all `H` to hold. The settler separately reparses the actual categories: H0=hold, H25=+25bp, H26=>25bp, C25=-25bp, C26=<-25bp. Direct model reproduction yielded:

| Ticker suffix | Parsed action / bp | Rule probability with empty features |
|---|---|---|
| H0 | hold / 0 | 0.60 |
| H25 | hold / 625 | 0.60 |
| H26 | hold / 650 | 0.60 |
| C25 | cut / 625 | 0.125 |
| C26 | cut / 650 | 0.125 |

The five mutually exclusive contracts do not describe the quantities the model thinks it predicts. `backtest.py:335` generates old `C1/C2` forms, further hiding the mismatch. Correct action/basis-point/range semantics must reach the model, FedWatch blending, backtest and contract fixtures together.

### Other source-confirmed gaps

- Economics macro parquet is loaded once (`factory.py:4065` → `plugin.set_macro_data`), with no refresh caller in the directional trader. Optional API side inputs can refresh independently while primary FRED features remain frozen until restart.
- The economics directional universe is manually curated. Most listed monthly contracts are July/August 2026; only September Fed and year-end rate-count legs remain forward-looking at this audit date. The MM script maintains an even older independent universe.
- Weather refresh dates begin at UTC today (`forecast_service.py:103`), so cold starts after UTC midnight cannot warm contracts for a still-open prior station-local day. This is separate from the existing fixed settlement boundary.
- Economics GDP tickers with explicit release dates lose that date and share a quarter key. The settler uses current FRED levels, not a stored first/second/third-release vintage. Exact-month selection alone does not establish the exchange's revision/rounding convention.
- Economics backtest dispatch does not pass historical macro context (`retrain_loop.py:1186` → `backtester.run(events)`); missing-feature fallback can make reported metrics independent of an artifact's substantive forecast skill. Weather backtest dispatch explicitly returns no baseline. These are promotion-evidence limitations, not proof of a live promotion.

## Validation

All commands used the existing interpreter; no dependencies were installed:

```bash
PYTHONPATH=/private/tmp/sibyl-pipeline-environment-20260915/src \
  /Users/dro/rice/sibyl/.venv/bin/python -m pytest \
  tests/unit/cli/test_environment_pipeline_artifacts.py \
  tests/unit/cli/test_economics_monthly_settlement.py \
  tests/unit/cli/test_weather_strategy_wiring.py \
  tests/unit/cli/test_factory_model_dir.py \
  tests/unit/cli/test_factory.py \
  tests/unit/cli/test_fed_decision_settler_waits_for_data.py \
  tests/unit/domains/economics tests/unit/domains/weather \
  -o addopts='' --disable-socket --allow-unix-socket -q --tb=short
```

Result: **1,677 passed, 56 warnings in 22.23s**. Warnings were existing network-attempt guards in optional-data tests and NumPy constant-series correlation warnings. The targeted new cases were observed failing before implementation: 21 artifact/monthly failures, two multi-domain context failures, and two probability-side failures. Explicit-path and YES-side controls passed before the fix. The first async test invocation omitted `--allow-unix-socket` and failed event-loop setup; rerunning with that repository-compatible socket allowance produced the expected two missing-context assertions before the implementation changed.

After the wrapper/shadow composition follow-up, the four environment regression modules plus `tests/unit/domains/weather/test_strategy_wrapper.py` and `tests/unit/execution/test_shadow_forecaster.py` passed: **100 passed in 6.19s**. This run used the same interpreter, `PYTHONPATH`, and socket flags above, with these test paths:

```text
tests/unit/cli/test_environment_pipeline_artifacts.py
tests/unit/cli/test_economics_monthly_settlement.py
tests/unit/cli/test_weather_strategy_wiring.py
tests/unit/domains/economics/test_bayesian_update_subscriber.py
tests/unit/domains/weather/test_strategy_wrapper.py
tests/unit/execution/test_shadow_forecaster.py
```

Changed Python files pass Ruff; `git diff --check` passes. Broad tests do not include R/Stan execution, live feeds, a live database, real model artifacts, or replay/migration of existing settlement and performance rows. No deployment, service mutation, model promotion or historical rewrite was performed by this sub-audit.

### Civil reference-label follow-up — 2026-09-16

The focused additions produced **10 failures and 11 passing controls** before the fix: equivalent Eastern display-zone frames missed both monthly settlements; local-midnight/intraday labels incorrectly settled; untyped labels raised instead of staying pending. After the fix, monthly tests plus existing Fed settler regressions passed: **80 passed in 3.78s**.

```bash
PYTHONPATH=/private/tmp/sibyl-pipeline-environment-20260915/src \
  /Users/dro/rice/sibyl/.venv/bin/python -m pytest \
  tests/unit/cli/test_economics_monthly_settlement.py \
  tests/unit/cli/test_fed_decision_settler_waits_for_data.py \
  -o addopts='' --disable-socket --allow-unix-socket -q --tb=short
/Users/dro/rice/sibyl/.venv/bin/python scripts/check_civil_day_basis.py
/Users/dro/rice/sibyl/.venv/bin/python scripts/check_day_basis_declared.py --quiet
```

Both exact gate entrypoints passed: no new unnamed civil-day derivations;
20 DX book configs declare their expected basis and one off-repo configuration
is recorded. The changed Python files also pass Ruff checks and formatting.
