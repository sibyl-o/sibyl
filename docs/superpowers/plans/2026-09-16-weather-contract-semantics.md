# Weather contract semantics implementation plan

> Execution: use the test-driven-development and verification-before-completion skills. The user authorized the design in `docs/audits/2026-09-15-weather-contract-geometry.md` and continuation on the remaining gaps. This plan makes that accepted design concrete.

**Goal:** Every new compact Kalshi weather forecast, independent strategy, settlement and score uses the same verified YES event, station and official report basis.

**Architecture:** Keep ticker parsing structural for inventory/risk. Add an immutable `WeatherTarget` snapshot parsed from structured venue strike fields and checked against the primary rule's metric, station, date and comparator. A process registry receives discovery metadata; a missing or conflicting snapshot prevents new probability/quote output, without erasing held positions. Store the snapshot on new prediction rows; settlement carries separate source provenance. Do not infer interval widths or tail directions from ticker suffixes. Legacy synthetic/ForecastEx thresholds remain explicitly separate.

**Projection:** Daily climate reports publish integer Fahrenheit values. Represent their bins with half-degree forecast cut points (an explicit discretization of the forecast distribution, not rounding of an observed value). Inclusive 75–76 means mass between 74.5 and 76.5; >78 means mass above 78.5; <71 means mass below 70.5. Project all scalar forecast CDFs through this same geometry. Register true endpoints for the model's coherent CDF cache. Strategies with only unsupported probability heuristics abstain on interval targets; they cannot consume a neutral model stub as permission to invent a threshold forecast.

**Settlement:** Compact Kalshi contracts settle money from the venue's final YES/NO result. A scalar is eligible for CRPS only when the final `expiration_value` is finite, on the target's declared integer grid, agrees with the result, and the fetched target matches the prediction snapshot. Source URL, retrieval timestamp, station, report product, target date and target ID travel with it. Unavailable scalar data does not prevent a known binary result from settling. No METAR/IEM extrema stand in for a final daily climatological report. Legacy synthetic observation settlement remains a separate path.

**Measurement:** Add nullable prediction `weather_target` and settlement `realized_source` JSONB columns, without rewriting existing rows. The corrected scorer reconstructs cumulative probabilities only from a complete, non-overlapping verified venue partition, requires explicit source-matched scalar truth, and uses a versioned metric discriminator (`daily_high@kalshi_daily_integer_v1`). Old NULL-target compact rows cannot be reinterpreted or combined with the corrected cohort. The existing legacy scorer remains separately callable for historical/synthetic diagnostics. No historical rescoring runs.

**Ownership:** Weather package, weather-specific sections of `execution/price_feed.py`, `execution/live_trader.py`, `cli/factory.py`, weather scoring helper and routing in `monitoring/scoreboard.py`; additive fields only in `learning/alpha_event_ledger.py`, `settlement_bus.py`, `pg_event_bus.py`; migration 068 after 067; related tests/docs. Root owns concurrent bus delivery changes and avoids these serialization fields. No service, DB, order, deployment, model artifact, or activation operation.

## Sequence / evidence

- [x] 1. Capture factual full-partition fixture from the public historical API; retain source/time/hash. Add failing target-validation/boundary/partition tests. Implement immutable target, source verification, shared projection and registry.
- [x] 2. Add failing discovery→parser→model/ladder and baseline tests, then wire metadata capture and endpoint projection. Keep structural risk grouping. Correct Chicago observation/forecast station binding to Midway; distinguish forecast/observation provenance.
- [x] 3. Add failing unknown-geometry and verified-interval tests across HRRR, tail, pair, cycle, precipitation, weather MM, threshold arb and synthetic price feed. Wire shared eligibility/projection; unsupported algorithms explicitly abstain. No new activation.
- [x] 4. Add failing authoritative settlement, scalar-source mismatch, missing scalar, transient retry and event replay tests. Add nullable migration/provenance plumbing and venue settlement adapter. No DB execution.
- [x] 5. Add failing versioned measurement/partition tests; implement new scorer and subscriber route. Ensure old compact rows cannot contaminate corrected series, and binary-only settlements cannot fabricate CRPS.
- [x] 6. Run weather plus non-weather regression suites, lint, type checks, migration/code documentation checks; document actual results and remaining deployment/calibration limits. Request independent review, fix confirmed findings, then commit without coauthors. No push/PR until root review.

## Acceptance fixture

`KXHIGHCHI-26JUN16-B75.5`: between 75 and 76°F inclusive, Chicago Midway, NWS Climatological Report (Daily), reported value 77, result NO. The same event includes `T71` (<71, not above) and `T78` (>78). Boundary truth: 74 NO, 75 YES, 76 YES, 77 NO; forecast centered at 50°F gives near-zero interval mass. Six sibling contract probabilities cover the entire integer support and sum to one when produced from one CDF.

## Open implementation constraints

Existing weather artifacts were trained/calibrated with legacy observation and target conventions. Changing target projection does not validate those artifacts against final climate reports; report this limitation and never promote/retrain them implicitly. Endpoint-CDF coherence and exact probability projection fix event semantics, not empirical forecast skill. Current paper strategy defaults remain unchanged.

## Accepted review correction: artifact compatibility

The parent review confirmed that `weather_v2` and the legacy training code have no
station/product label manifest. Require an explicit matching artifact basis for
verified compact targets before invoking any learned transform; bind that manifest
to component bytes. Legacy artifacts abstain, with no automatic analytical fallback
and no metadata relabeling. Compact Bayesian online updates remain disabled pending durable station/product/day/metric
observation identity and a compatible mutable-state/version contract; sibling
settlements and replay must not multiply one residual or mutate manifested bytes. Synthetic test
artifacts exercise the compatible branch. Fresh final-climate training/ingestion,
artifact promotion and runtime activation remain outside this change.

## Accepted independent review corrections

- [x] R1: Add a nonempty artifact/station/product/geometry discriminator only to admitted compact forecast memos. The baseline recorder independently requires the exact supported target and matching memo provenance. Legacy/static forecast activity cannot authorize verified rows, and a later legacy memo cannot replace an accepted compact distribution.
- [x] R2: Require successfully loaded usable declared components, including the XGBoost/features pair and optional calibrator/schema/Bayesian components, before accepting component-hashed target provenance. Preserve legacy-only loader fallback.
- [x] Combined IPC receipt: Return an explicit persistence result from both weather CRPS paths, preserving retry eligibility for skipped/no-score/failed cohorts under the #2216 consumer. Test first- and second-cohort failures and successful retry.
- [x] Run full pre-push after these corrections; obtain independent review at the committed final source head before publication. Source `f2f3d695` and real combined consumer `f483c994` passed review; the full gate at test-follow-up head `7e3481d1` passed with 10411 + 52 tests and OCaml build/test. Exact receipts and the test-only import-order correction are recorded in the implementation report.

Checkpoint validation is recorded in the implementation report: 1353 passed,
4 skipped; mypy on 34 source files clean; Ruff, migration safety and docs coverage
clean. Independent final-head review and full pre-push remain publication gates.
