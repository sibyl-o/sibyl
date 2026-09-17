# Weather contract semantics correction

Date: 2026-09-16. Base: `a2b47911120e978723e5504d576c60a486207653` (environment pipeline audit). Branch: `codex/weather-contract-semantics-2026-09-16`.

## Result and activation consequence

New compact Kalshi temperature forecasts use a frozen, verified YES event, station and final-report product. Main prediction, independent strategies, settlement and the corrected measurement cohort share that definition. `B` and `T` ticker letters grant no probability semantics.

**The shipped `models/weather_v2` artifact is ineligible for corrected compact targets.** Its metadata has no station/product/location training contract, and its trainers use observation extrema. Serving now requires an explicitly compatible, component-hashed training manifest. No existing artifact was relabeled, retrained or promoted; no analytical fallback was automatically activated. Existing positions can still settle from a final venue YES/NO result. This change therefore repairs semantics while deliberately withholding model output whose learned adjustments have an unverified basis.

Compact Bayesian online updates remain disabled: sibling contracts and replay would multiply the same station/product/day/metric observation, and saving a mutable posterior would change bytes covered by an immutable artifact manifest. Durable observation identity plus a mutable-state/version contract are prerequisites, outside this change. Verified scalar truth is available for measurement, not for implicit learning activation.

No service, DB migration, order, deployment, historical rescoring or artifact promotion was performed.

## Venue evidence and temporal separation

The selected-field fixtures record the source URLs, retrieval times and SHA-256 of the original public responses:

- `tests/fixtures/weather/kalshi_chicago_20260616.json`: six historical sibling markets. `B75.5` means **75–76°F inclusive**, at **Chicago Midway/KMDW**, under the **NWS Climatological Report (Daily)**. Final scalar is 77°F and the interval outcome is NO. `T71` is **less than 71**, while `T78` is **greater than 78**. Full response hash: `21461870554d6d381b574d745d9cf8abdbf68fdf7bc129f30a498834f3e29433`.
- `tests/fixtures/weather/kalshi_current_20260916.json`: five current series' market rules identify **The Weather Company** and CLIMDW/CLINYC/CLILAX/CLIMIA/CLIDEN. These snapshots are a distinct product from the historical NWS definition; current series rules never reinterpret an old contract.
- `tests/fixtures/weather/nws_station_locations_20260916.json`: official station coordinates for KMDW, KNYC, KLAX, KMIA and KDEN. Forecast grids now request those station locations. Grid provenance is a forecast input, not proof of a final observed climate report.

Public factual sources: [historical Chicago event API](https://api.elections.kalshi.com/trade-api/v2/historical/markets?event_ticker=KXHIGHCHI-26JUN16&limit=100), [dated venue event page](https://kalshi.com/markets/kxhighchi/highest-temperature-in-chicago/kxhighchi-26jun16), [numeric strike fields](https://docs.kalshi.com/getting_started/targets_and_milestones), [Midway station](https://api.weather.gov/stations/KMDW). The earlier [geometry report](2026-09-15-weather-contract-geometry.md) preserves the defect reproduction at its own pre-fix SHA.

## Producer → payload → consumer

| Boundary | Implemented contract and evidence |
|---|---|
| Kalshi HTTP → discovery | `exchanges/kalshi/schemas.py::parse_market_listing` retains primary/secondary rules. Factory weather discovery and `weather/market_scanner.py` register complete raw definitions. Explicit configured IDs acquire the same snapshot in `execution/quote_feed.py::_fetch_public_quote`; a mismatched ticker response is refused. No current-series metadata fetch is substituted for historical market rules. |
| Rules → structural parser | `weather/contract_geometry.py::WeatherTarget.from_market` checks station, product, metric, date, event identity, integer strikes and rule comparator. Frozen dataclass plus content identity excludes source retrieval timestamps. Conflicting replacements block eligibility. `parser.py` retains ticker/risk identity when metadata is missing, including NY versus internal canonical NYC. |
| Forecast → artifact → distribution | Five forecast caches require `location_basis`. `plugin.py::get_prediction_context` rejects old in-memory/cache/static data for compact targets. `model.py::_load_target_basis` verifies component hashes **and successful usable component loading**; `supports_weather_target` checks station/product/metric/units/geometry/location before any learned transform or forecast cache write. `ladder_cache` registers actual interval endpoints and rebuilds atomically after quote refresh. |
| Distribution → YES probability | `WeatherTarget.probability` projects one endpoint CDF into the exact interval or tail; 75–76 uses cutpoints 74.5 and 76.5. These are an explicit integer-report discretization, never rounding an observation. Full-partition mass sums to one. Baseline observations require the same artifact/target admission and reuse only a compact CDF carrying the matching nonempty provenance token; a legacy prediction cannot populate or replace that distribution. |
| Independent strategies | HRRR uses the same normal-CDF target projection and records YES-relative forecast probability separately from side-relative trade probability. Cycle, pair, tail, precipitation and weather MM explicitly reject unknown compact geometry before any independent path. Pair/tail abstain on bounded bins their heuristic cannot model. MM clears stale fair values. Threshold arb only compares verified tails with like comparators; synthetic quotes cannot invent unknown geometry. |
| Venue final result → settlement | `weather/settlement.py` batches current/historical market snapshots by event, keeping absence/outage pending. Final YES/NO settles money. `expiration_value` enters scalar measurement only if finite, on the declared integer grid and consistent with the governing target and final binary outcome. Missing/unknown/mismatched scalar leaves realized value/proof NULL. `_make_weather_settler` never uses METAR extrema for compact contracts. Legacy synthetic observation settlement is separate. |
| Decision → ledger → event/replay | `LiveTrader._record_alpha_prediction` stamps the verified target. Migration **068** adds nullable `weather_target` and `realized_source` JSONB without updating history. Alpha ledger SQL, `SettlementEvent`, PgEventBus serialization and SettlementBus JSONL replay preserve the snapshots; restored open forecasts retain their decision target. LiveTrader money and forecast settlement paths propagate scalar provenance. |
| Ledger → scoreboard | `weather_partition_scoreboard.py` requires a complete non-overlapping partition from one forecast timestamp, station, product, metric, date, event and row kind, unit probability mass and matching frozen-target scalar proof. It reconstructs cumulative cutpoints from interval masses. Old NULL-target compact rows and binary-only settlements cannot create corrected CRPS. |
| Cohort → downstream | New metric names end in `@kalshi_daily_integer_v1:<product>:decision` or `:baseline`. Baseline and decision rows are never unioned; historical CRPS rows are not overwritten. Primary measurement-health excludes baseline series, and weather remains outside live-confirmation's enabled domains. The new baseline series is explicit observation evidence, not strategy skill or capital authorization. |

## Artifact compatibility contract

`weather_target_basis.json` is an input emitted by a future provenance-correct training workflow, never generated by this change. Its `version` is `weather_artifact_basis_v1`; `target_bases` declare station, product, metric, units, geometry version and requested forecast location. `artifact_sha256` must exactly cover the relevant present bias, XGBoost, feature names, calibrators, feature schema and Bayesian posterior files. Admission also requires the declared components to have loaded: XGBoost and feature names are a required pair with matching feature count; declared calibration/schema/Bayesian components must be present and usable. A hashed but unloadable component cannot attest the legacy loader's fallback composition. A missing manifest, changed/uncovered or unusable component, or mismatched target returns zero confidence with `incompatible_weather_artifact_basis` before learned prediction. A supplied in-memory bias corrector cannot borrow an on-disk manifest.

Compact baseline observations obey that same admission. Their memo key includes the admitted artifact/station/product/metric/geometry basis; legacy memos retain an empty discriminator. An artifact-compatible model whose compact input was refused for missing forecast provenance therefore cannot gain verified observations through later legacy/static prediction activity. Old six-field memo entries are usable only by the legacy recorder path.

`trainer.py` and `bias_trainer.py` currently consume `NWSFetcher` extrema, while `models/weather_v2/metadata.json` only records counts and metrics. Their outputs do not qualify merely because a JSON declaration could be added. A future repair must train/evaluate from the actual final report product and preserve the source and forecast vintage. The composition test uses a temporary synthetic fixed-parameter artifact with an explicit test manifest; it is not proof of production model compatibility or empirical skill.

## Validation

New failing tests were observed before implementation for true interval/tail geometry, missing metadata, the independent HRRR bypass, scalar-source separation, serialization, complete-partition scoring, wrong quote-response identity, wrong metadata bypass and artifact compatibility. The review regression demonstrated one compact settlement calling the posterior update before the final unconditional refusal was added.

The latest broad checkpoint before that final review refinement: **1351 passed, 4 skipped**. It includes all weather domain tests; factory settlers for weather and non-weather domains; quote/price feeds; real factory→quote→prediction→baseline→ledger composition; alpha ledger; SettlementBus/PgEventBus; binary scoreboard and corrected weather CRPS. Type check: **34 source files, no issues**. Final verification receipts are appended below after the final source head is frozen.

Reproducible broad command (in this worktree):

```bash
RENV_CONFIG_AUTOLOADER_ENABLED=false PYTHONPATH=src \
  /Users/dro/rice/sibyl/.venv/bin/python -m pytest \
  tests/unit/domains/weather tests/unit/cli/test_factory_settlers.py \
  tests/unit/execution/test_weather_price_feed.py tests/unit/execution/test_price_feed.py \
  tests/unit/execution/test_weather_quote_wire.py tests/unit/execution/test_quote_quality.py \
  tests/unit/execution/test_scanned_quote_recovery.py \
  tests/unit/execution/test_weather_baseline_wiring.py \
  tests/unit/execution/test_weather_baseline_aliveness.py \
  tests/unit/execution/test_weather_baseline_admission.py \
  tests/unit/learning/test_alpha_event_ledger.py \
  tests/unit/learning/test_weather_target_provenance.py \
  tests/unit/learning/test_pg_event_bus.py tests/unit/learning/test_settlement_bus.py \
  tests/unit/monitoring/test_verified_weather_crps.py \
  tests/unit/monitoring/test_scoreboard.py -o addopts= -q --tb=short
```

## Remaining limits

- This is source/fixture evidence, not deployment or live profitability evidence. Migration 068 must precede use of new ledger SQL; no DB migration ran here.
- Existing learned artifacts and trainers remain incompatible. No production compact main-model output is expected until provenance-correct training and review occur. Independent heuristics with supported verified geometry remain their existing strategies; no new strategy was enabled.
- Compact Bayesian online updates are withheld pending durable deduplication and mutable-state provenance. No process-local dedup claim substitutes for that prerequisite.
- The accepted rule grammar is deliberately narrow. Unknown stations, products, formats, strike conventions or noninteger scalar reports abstain. New examples require authoritative fixtures and an explicit geometry version.
- A full verified partition may be unavailable when the tracked universe/quote coverage is incomplete or decisions do not share one timestamp. CRPS remains absent rather than pooling partial or cross-snapshot forecasts. The existing finite-cutpoint/tail CRPS approximation remains explicit; this work does not claim a full continuous forecast density.
- The process registry and ladder retain the existing one-LiveTrader-per-process assumption. Immutable rule conflicts are blocked, not silently reconciled. Open historical forecasts without a persisted target cannot enter the corrected cohort.
- A final binary settlement with no verified scalar does not later fabricate one. Late scalar completion/revision/backfill is not implemented, and no historical measurement was rewritten.
- Legacy synthetic/ForecastEx threshold behavior remains explicit and separate. This correction does not certify those conventions as venue metadata or fix broader precipitation/ForecastEx target support.
- Read-only public API evidence includes historical NWS and contemporary Weather Company contracts. It does not establish that all future report formats or rounding conventions are supported.

## Final checkpoint verification

- Final broad command above after W1/W2 corrections: **1353 passed, 4 skipped in 13.30s** (`/private/tmp/weather-semantics-final.log`).
- Mypy on all **34 changed/new source files**: no issues (`/private/tmp/weather-mypy-final.log`).
- Ruff check/format on changed/new Python plus the preserved historical reproduction: passed.
- Migration-safety lint: **67 migrations scanned, all clean**. Documentation coverage: no unacknowledged undocumented modules. The inherited NFL `season_week.py` README row was copied from the sports workstream; no NFL behavior changed.
- Stats and module map were regenerated **after staging new modules**, so counts use the tracked inventory. `git diff --check` passed.
- Full repository pre-push and independent exact-head review follow this checkpoint before publication; their receipts are separate from the test claims above.

## Independent review corrections

At checkpoint `6cbd44d70da1133b7f457fa94474468c68a729dc`, the independent reviewer reproduced two bounded defects: a legacy memo could become six verified baseline rows and one corrected CRPS event (including with a compatible artifact but refused compact forecast input), and a hashed malformed XGBoost component could authorize a fallback model. Both are now regression-tested through real loaders and the model→memo→baseline→ledger→settlement→scorer path. The accepted compact distribution also survives a later different legacy forecast.

The tracked regressions failed before source changes (**9 failed, 8 passed**, then expanded component checks **11 failed, 9 passed**). After the fixes, tracked admission/component tests plus all three independent external probes passed (**26 passed**). XGBoost tests use tiny temporary fixtures; no production training or artifact change ran. Six older test files were updated for the additive settlement-source argument/column or explicit legacy synthetic fixtures; crypto/MLB probability semantics were unchanged.

The expanded broad command above after R1/R2 passed **1368 tests, 4 skipped in 12.37s** (`/private/tmp/weather-semantics-review-green.log`). Mypy on the three source files changed by review passed; Ruff check/format and the civil-day gate passed.

The civil-day lint correction parses the rule's already-named station-local calendar date without treating it as an instant. No lint baseline was expanded. Full pre-push receipts and exact-head review disposition follow in a separate verification update.

## Composition with the IPC persistence receipt

The combined review with IPC draft #2216 exposed a return-contract mismatch: its caller marks a settlement seen only when `_on_settlement_crps` reports a persisted point, while the compact helper originally returned `None`. The weather handler now returns `False` for empty/incomplete/skipped cohorts and `True` only after at least one cohort has persisted. Persistence failures still raise to the existing fail-soft wrapper; neither an unwritten cohort nor a partially failed second cohort is locally marked scored. The older environment-base caller can ignore this additive return value; retry-aware delivery requires the IPC caller from #2216.

Five tracked receipt regressions were observed failing before the change, then passed in the **60-test** CRPS/crypto/binary scoreboard suite. They cover no rows, partial partition, a persisted complete partition, first-write failure, and second-cohort failure followed by recovery without rewriting the completed cohort. The reviewer also has separate probes against the real combined consumer, including failure/replay admission.

At source head `11b9adad4a4f693cb15cac7978538f7a35603919`, before this receipt follow-up, full `just pre-push` exited **0**: **10406 passed, 161 skipped**, plus **52 passed, 5 skipped** in its additional marker leg; mypy on **34** source files and repository gates passed. Its PATH skipped the installed OCaml executable, so `opam exec -- dune build && opam exec -- dune test` was run separately with the CommandLineTools SDK and Homebrew library paths: exit **0**, **117 suites / 1538 tests**. Existing compiler/linker warnings about stale Homebrew search paths remained; the explicit current library paths resolved the build. Logs: `/private/tmp/weather-pre-push-reviewed.log`, `/private/tmp/weather-ocaml-reviewed.log`.

Independent review at that same source head closed R1/R2: **3 external probes passed** and an expanded affected suite passed **1634 tests, 4 skipped**. The receipt follow-up is independently reviewed and rechecked after its own commit; no publication precedes those gates.

The receipt source commit `f2f3d695020646bf11a8f3ddd4f35af04c4cf36b` passed independent producer review. At combined head `f483c994782aa4f67cfce79b5e24d6e3c8fb1f47`, the reviewer ran five real #2216 consumer probes plus affected tests (**57 passed**): incomplete/unverified/no-score and DB/sidecar failure remain retryable, successful retry marks the event seen, and replay does not rewrite it.

The next full run exposed a pre-existing endpoint test import-order failure after **10410 passed, 161 skipped**: `promotion_candidates` was cached in `sys.modules` but absent from its parent package, so pytest's string-target monkeypatch could not traverse it. The unchanged endpoint tests passed alone. A saved external setup hook reproduced that exact cache state (**2 failed**); test-local `importlib.import_module` plus object-target patching then passed both actual endpoint tests in the same forced state. Production imports and endpoint behavior were unchanged. The final full rerun follows this test-only correction.

## Final publication-gate receipt

At clean head **`7e3481d180c5455266a7c27ca8190effeed4938c`**, full `just pre-push` exited **0**. Production source is identical to the independently reviewed receipt commit `f2f3d695020646bf11a8f3ddd4f35af04c4cf36b`; the intervening commit changes only the endpoint test and this report.

- Affected-package parallel suite: **10411 passed, 161 skipped, 47 warnings in 52.40s**. Additional serial-marker leg: **52 passed, 5 skipped**, 10580 deselected. Integration tests are excluded by this gate; no live DB claim follows.
- Mypy: **34 source files**, no errors. Ruff, lock/config validation, civil-day, portal, migration, wiring, producer, docs/module-map, workflow and session-guard gates passed. Existing informational baseline/config warnings remain visible in the log; none was suppressed or newly waived.
- The installed **OCaml build/test leg executed and passed** in this final pre-push. The preceding uncached standalone run recorded **117 suites / 1538 tests**; no OCaml source changed afterward.
- Final log: `/private/tmp/weather-pre-push-final-green.log`. Prior red runs and independent raw reviews remain separate evidence, not erased by the final green result.

Reproduction environment (run in this worktree):

```bash
PATH=/Users/dro/rice/sibyl/.venv/bin:/Users/dro/.opam/default/bin:/Library/Developer/CommandLineTools/usr/bin:/opt/homebrew/bin:/usr/bin:/bin \
DEVELOPER_DIR=/Library/Developer/CommandLineTools \
SDKROOT=/Library/Developer/CommandLineTools/SDKs/MacOSX.sdk \
LIBRARY_PATH=/Library/Developer/CommandLineTools/SDKs/MacOSX.sdk/usr/lib:/opt/homebrew/opt/openssl@3/lib:/opt/homebrew/opt/libffi/lib \
BASE_REF=a2b47911120e978723e5504d576c60a486207653 \
UV_PROJECT_ENVIRONMENT=/Users/dro/rice/sibyl/.venv UV_NO_SYNC=1 \
UV_CACHE_DIR=/private/tmp/sibyl-audit-uv-cache \
RENV_CONFIG_AUTOLOADER_ENABLED=false PYTHONPATH=src just pre-push
```

Temporary localhost/Unix-domain test binds were authorized for these checks. No service, deployment, order, DB migration, historical rescore or production artifact operation occurred.

## Source-backed offline corpus follow-up (2026-09-16)

This section supersedes the earlier blanket statement that no trainer can emit a
compatible artifact. The new **v2** workflow is a narrow offline bias baseline for
**KMDW / NWS daily-high / integer Fahrenheit**, with actual source documents and
parameter reproduction required at load. Legacy XGBoost/API trainers remain
research-only and cannot emit this compatibility basis. No replacement production
model has been trained or promoted.

### Source facts and limitations

- [NWS Chicago's observations FAQ](https://www.weather.gov/lot/weather_observations_faq)
  distinguishes afternoon summaries from full-day CLI reports, states that CLI
  data remain preliminary/revisable, and defines the day using **local standard
  time** even during DST. Therefore the parser requires the full-day temperature
  section, product/PIL/office/issue-time/header/date identity, and integer maximum.
  It refuses intraday, missing, corrected and unsupported report formats. A parsed
  report is never independently declared final: its value must equal the finalized
  venue's `expiration_value`, and the binary result must match the frozen rule.
- [NOAA's GEFS archive description](https://www.ncei.noaa.gov/products/weather-climate-models/global-ensemble-forecast)
  identifies archived original ensemble runs. This slice does not substitute an
  ensemble or a reconstructed analysis for the deterministic input.
  [Open-Meteo's Single Runs API](https://open-meteo.com/en/docs/single-runs-api)
  documents explicit `run=` initialization selection, with non-ECMWF archive
  coverage from April 2, 2026. The accepted request pins `gfs_global`, units, UTC,
  coordinates and one run. Request coordinates and returned grid coordinates are
  recorded separately. This is an hourly forecast predictor, not observed extrema.
- The public NWS MDW index inspected September 16 returned **14 products**, oldest
  issue September 10 06:39Z. It did not contain June 16's CLI. That is evidence of
  this endpoint's returned window, not proof that no other archive exists.
- Three complete public response captures, request URLs, capture timestamps and
  SHA-256 digests are retained under `tests/fixtures/weather/corpus_sources/`.
  The real September 15 venue fixture specifies **The Weather Company**; it cannot
  pair with the NWS report. The September 14 GFS run was downloaded September 16,
  after the historical decision. Executing the checked-in `capture_plan.json`
  through the builder gives **exit 1, zero accepted pairs, unsupported product,
  and no corpus output**. Separate real-source tests confirm the 85°F NWS maximum
  and the historical-capture refusal. No genuine fitting corpus is asserted.

### Implemented producer and admission chain

1. `scripts/weather_corpus.py capture` fetches a bounded allowlisted HTTPS document
   with redirects disabled, preserving exact response bytes, URL, capture time and
   hash in a content-addressed file. `import` validates an existing envelope and
   retains its original timestamp; it never invents an earlier capture. Hashes are
   local integrity evidence, **not cryptographic proof of origin**; the trusted
   source-capture chain remains part of review.
2. `build --plan ... --output ...` loads explicit forecast/report/venue capture
   paths, parses source fields rather than asserted normalized rows, joins exact
   station/product/date/metric identities, checks final scalar/rule agreement,
   and reconstructs the 24 hourly values from midnight-to-midnight **CST**. Missing
   hours, changed bytes, duplicate station-days, unsupported products, ambiguous
   requests, wrong locations and captures after the cohort decision are refused.
   Build errors identify the offending pair; no partial corpus is published.
3. `train-bias --corpus ... --output ...` / `bias_trainer.train_bias_from_corpus`
   revalidates every source, partitions whole dates, purges training labels whose
   report/venue capture was unavailable before the first held-out decision, and
   fits residual mean/std using at least five remaining dates per city/season.
   Each group has exactly one run horizon and returned grid. At least two untouched
   dates provide a labeled, untuned temperature-RMSE diagnostic. This small minimum
   is an implementation floor, **not a skill or promotion criterion**. Held-out
   outcomes never fit bias; no XGBoost or calibration is fitted by this route.
4. A fresh atomic bundle retains its entire corpus, materialization hash, temporal
   partitions, purged dates, metric role, fitted components and
   `weather_artifact_basis_v2` manifest. Loading reparses all sources and reproduces
   every fitted parameter, supported basis and receipt. Rehashing altered fitted
   parameters or declaring additional support cannot authorize the bundle.
5. The existing `WeatherForecastService.refresh()` can configure a
   `VerifiedForecastService` from the validated artifact's supported bases. It
   captures only the matching original run, checks complete standard-day coverage
   and the actual returned grid, persists source evidence, and provides immutable
   context via the weather plugin. The model reconstructs its forecast directly
   from those bytes, bounds the capture against actual decision time and refuses
   unsupported season/horizon/location or legacy fallback contexts. Caller-supplied
   temperatures, ensembles and context timestamps cannot modify this bias-only
   composition. Supported outputs include their exact numeric feature snapshot and
   `domain=weather` for the domain-specific feature-health gate.

The existing integer cutpoint projection and coherent baseline memo are reused;
there is no station-day label in the predictor context. Supported source-backed
forecasting ends at the report day's start; intraday nowcasting needs its own
explicit information set and training design.

### Remaining bounded weather work

| Item | Disposition after this slice |
|---|---|
| Source capture/import, materialization, offline trainer, fresh compatible artifact reload and real forecast producer | Implemented for the narrow NWS KMDW high baseline; synthetic end-to-end fitting proves mechanics only. |
| Empirical production replacement | Still absent: zero admissible real corpus pairs in the captured packet; original pre-decision captures and matching governing final labels, sufficient multi-season coverage and preregistered evaluation are needed. No training/promotion authorization is inferred. |
| Low/TWC/other stations/precipitation/ForecastEx | Not supported by this v2 trainer; existing unrelated heuristics are not certified by its manifest. Authoritative examples and a product-specific support/refusal matrix remain a bounded follow-up. |
| XGBoost compact training | Legacy trainer remains research-only. The v2 route establishes a fitted Gaussian baseline; it does not relabel legacy XGBoost or optional components. A new nonlinear candidate requires the same corpus plus a separately reviewed estimator/evaluation design. |
| Report revisions, late scalar completion | Corrected reports are refused; no append-only completion/revision mechanism is added here. Existing missing-scalar ledger history remains unchanged. |
| Bayesian online updates | Remain disabled for compact targets pending durable deduplication and mutable-state provenance. The v2 artifact cannot include a Bayesian posterior or other unaccounted learned component. |
| Deployment and current applicability | No daemon, migration, registry, order or live data collection was enabled. Contemporary captured TWC contracts remain ineligible for the NWS baseline. |

Verification receipts for this follow-up are appended after final code freeze.

### Independent source-corpus review corrections

Root reviewed source `f19863e5` (raw review:
`/private/tmp/weather-corpus-independent-review.md`) and reproduced a loader race:
`manifest_admitted=true`, loaded bias mean **99**, verified replay mean **1.0**.
The legacy loader read bias before the later evidence check, so changed files
could attest a different in-memory predictor. The correction installs bias from
**the validated source replay**, retains a detached serving-parameter snapshot,
and refuses the frozen target/memo identity if mutable bias state later changes.
A mutation racing after admission cannot change that prediction's detached
parameters. The external probe now reports loaded **1.0**, verified **1.0**.

The review also identified partial capture publication and absent restart recovery.
Capture writing now syncs a private temporary inode before atomic non-replacing
link publication and syncs the directory. The forecast producer rehydrates retained
content-addressed captures, validates their bytes and basis, and reuses the earliest
admissible original capture before attempting the network. Regression tests fail
on the original code and pass after correction for loader swap, later bias mutation,
forced disk-sync failure and restart without network.

The cold-start correction now initializes the admitted source configuration when
the actual weather wrapper first observes a contract, before its feeder warms the
forecast cache. Source-backed models require a verified capture even when the
ordinary forecast cache is populated. Two actual wrapper → feeder → service →
raw-source capture → plugin → model regressions start with no model preload and
cover empty and warm ordinary caches; both failed before the correction and pass
after it. HTTP transport and ordinary forecast fetches are isolated fixtures;
artifact validation, source parsing, capture persistence and prediction are real.

Full `just pre-push` at `6f3f044e` completed with exit 0, 956 weather tests and
OCaml checks passing (`/private/tmp/weather-corpus-pre-push-reviewed.log`). The
final cold-start delta receives a separate gate receipt below. The captured public
packet still contains **zero eligible historical pairs**, and this work supplies no
production model or empirical skill claim.

### Final cold-start gate receipt (2026-09-17)

Source freeze: `71f341cec0615490017f406363cc4723f3442dda`.
Full `just pre-push` against `BASE_REF=fb58c2e` completed with exit 0;
`/private/tmp/weather-corpus-pre-push-cold-start.log` retains the raw output.
The gate ran 958 weather tests (15.47 s), mypy on 10 changed source files,
repository-wide Ruff checks, configuration/drift/migration/documentation checks,
88 repository safety-hook cases, and the OCaml build/test target. An independent
unparallelized weather-suite run also passed 958 tests (18.54 s), recorded in
`/private/tmp/weather-corpus-cold-start-tests.log`. These are mechanics and
regression checks, not empirical forecast evaluation. No production training,
registry changes, deployment, restart or order activity was performed.
