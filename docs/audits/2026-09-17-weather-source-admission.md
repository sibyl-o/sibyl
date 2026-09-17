# Weather source admission follow-up

Parent source: `0dec0c5fd` (source corpus and cold wrapper correction). This slice
repairs executable producer admission; it trains no replacement and supports no
new venue/source/metric family.

## Confirmed defect and repair

The actual captured `KXHIGHCHI-26SEP15-T87` governing rule names The Weather
Company. `WeatherPredictionModel` returned confidence zero and
`incompatible_weather_artifact_basis`, but `EnsembleTailHarvester` still emitted a
YES signal with probability 0.225 from an ordinary cached ensemble. Geometry was
verified; predictor composition was not. The reproduction and initial remaining
weather audit are retained in `/private/tmp/weather-support-audit-20260917/`.

Positive baseline confidence alone also cannot authorize an independent ensemble,
HRRR, forecast-cycle, spatial or precipitation-timing probability. The five
independent repricers now explicitly refuse compact venue targets until their own
input/composition contract exists. Legacy synthetic contracts retain their
separate research behavior, with finite probability and explicit positive
confidence required from the model before signal emission. Tail now consults the
model on that path rather than bypassing a refusal.

WeatherMM preserves its qualified model-probability path. Its bridge consumes the
actual admitted model result, does not apply the unrelated ensemble confidence
adjustment for compact contracts, and retains the exact probability and a detached
feature snapshot for signal metadata. A compact quote requires this bridge
snapshot; directly installing a numeric fair value cannot authorize it. Clearing
or replacing the fair value also clears its snapshot. No new predictor is fitted.

## Producer audit and route impact

| Producer | Compact venue behavior after correction |
|---|---|
| CycleSniper | Refuses independent forecast-high cycle bonus; no low target inherits a high-temperature adjustment. |
| HRRROverride | Refuses independent HRRR repricing, even when the baseline prediction is valid. |
| CrossCityPairTrader | Refuses independent spatial adjustment from unverified forecast shifts. |
| EnsembleTailHarvester | Refuses independent cached-ensemble CDF; cannot bypass rejected model or borrow a baseline admission. |
| PrecipTimingScanner | Refuses compact targets; actual compact rain remains unsupported by the parser. |
| WeatherMM | Uses admitted model probability/features, with compact ensemble adjustment disabled. Refusal clears old fair values. |

The CLI factory directly exposes the first five names and includes them as
children of `weather_ensemble`, where one child's vote can pass through. This
makes tail's producer bypass material before downstream risk. The composed root
feature-health fix separately refuses missing required weather features; that
secondary gate does not validate an ensemble's governing product or repair the
producer probability. WeatherMM now forwards `prediction_features`, the field
consumed by that risk path. The main directional/hybrid source-backed baseline is
unchanged. WeatherMM remains available through its existing factory/bridge API;
this slice does not add a new daemon/configured strategy or claim it was deployed.

## ForecastEx refusal backed by governing source evidence

[ForecastEx NTM 2026-68](https://data.forecastex.com/notices_to_members/NTM_2026-68.pdf),
dated February 23 and effective March 9, 2026, describes native daily U products:
high, low or average temperature from Weather Underground's final daily summary
for the specified station/date, after the next day's first temperature observation.
Those products are not synthetic `FX-KXHIGH-...` Kalshi IDs. The evidence fixture
retains a rendering of PDF page 4 plus its source URL, capture time, full-document
SHA-256 and manually checked transcription. It does not pretend to be an API
instrument binding or establish that any particular broker contract is listed.

Weather parser and shared eligibility reject FX-/FORECASTEX- aliases. Discovery
returns zero candidates with an explicit unsupported reason, performs no broker
qualification and writes no successful freshness marker. Weather settlement keeps
such existing unsupported IDs pending, rather than applying a synthetic NWS
`>=` result. Legacy string-conversion helpers remain inert compatibility helpers;
they grant no venue admission. The standalone paper-ForecastEx runner consequently
receives no candidates; this is not an enabled ForecastEx model.

Current low (`KXLOWTCHI`, parsed city `TCHI`) and actual precipitation examples
remain safely unsupported. This slice does not guess city prefixes, implement
trace precipitation semantics, or substitute NWS labels for TWC/Weather Underground.

## Verification plan and receipts

Red tests on the parent source: actual TWC tail bypass, ForecastEx alias parser,
scanner reaching broker qualification, observation-based alias settlement, and
actual compact bias baseline with malicious ensemble changing MM confidence.
Initial receipt: `/private/tmp/weather-admission-red-final.log`, six failures and
two existing safe refusals passing. The baseline test uses only the existing tiny
synthetic corpus fixture to exercise the real offline fit/load/predict machinery;
no real corpus, production model or empirical skill claim is created.

Focused final checks and independent review receipts are appended after source
freeze. Full combined verification belongs to root on the integration branch with
the concurrent #2255 DX IPC test isolation seal. No broad old-base suite is run.

## Remaining separately bounded work

- Late scalar completion and append-only source revisions, with durable receipts
  proving scalar and weather provenance; no monetary settlement replay.
- Compact Bayesian observation deduplication and mutable-state/version lineage;
  compact learning remains disabled.
- Legacy civil-DST observation aggregation versus fixed local-standard report
  days, and historical quarantine provenance; no row rewrite in this slice.
- Any additional predictor/family requires a verified source/metric/station/day
  contract and offline evidence. Five independent compact strategies remain
  explicitly unadmitted, not silently certified by the baseline artifact.

### Focused verification receipt

- Weather suite: **964 passed in 6.67 s**,
  `/private/tmp/weather-admission-weather-final.log`.
- Mypy: **10 changed source files passed**,
  `/private/tmp/weather-admission-mypy.log` (ordinary informational notes about
  pre-existing untyped factory functions).
- Ruff check and format check: passed for changed source scopes and weather tests.
- Final source-admission regression also verifies that replacing a bridged compact
  fair value with a manual number invalidates its prediction snapshot.
- Full combined gate and independent review remain root's publication checks;
  no old-base DXBridge test or production runtime was invoked.

- Final exact-probability MM and source-admission checks: **26 passed in 1.42 s**,
  `/private/tmp/weather-admission-final-mm.log`. YES/NO signals retain the exact
  admitted probability/complement even when quote prices are rounded or clamped.

### Combined-suite test corrections

The composed full gate exposed a test helper importing `tests` as a top-level
package (which works under `python -m pytest` but is absent under the pytest console
entry point), plus two stale shared scalar-bracket assertions that still admitted
ForecastEx aliases. The helper now uses a package-relative import. Shared tests
explicitly reject those unsupported aliases while retaining the genuine Kalshi
scalar event key. Production code is unchanged.

Targeted console-entry-point reproduction: **3 failed, 65 passed** before the test
fixes, `/private/tmp/weather-admission-composition-red.log`. The corrected tests
under two xdist workers with sockets disabled: **69 passed in 1.67 s**,
`/private/tmp/weather-admission-composition-green.log`. Ruff and formatting checks
passed. Root reruns the full gate on the composed branch containing the IPC test
isolation seal; no broad suite was run on this older branch.
