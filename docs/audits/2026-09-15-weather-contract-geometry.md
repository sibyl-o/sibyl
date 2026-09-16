# Weather contract geometry and settlement-source audit

Date: 2026-09-15 (America/New_York). Source: `4213fe4cde18738060cc66292bddfc8ff9658751`. Worktree: `/private/tmp/sibyl-pipeline-weather-geometry-20260915`.

## Historical report

This report records the pre-fix source at the SHA above. The successor implementation,
activation consequence and validation results are in
[2026-09-16-weather-contract-semantics.md](2026-09-16-weather-contract-semantics.md).
The reproduction below belongs to that historical checkout; its old predictions are
not expectations for the successor.

## Finding

The real compact Kalshi temperature markets are not the cumulative threshold markets implemented by the current weather pipeline. This changes what a YES contract means at prediction, settlement and scoring. A one-line direction correction cannot repair it.

The [official Kalshi Chicago page](https://kalshi.com/markets/KXHIGHCHI) identifies `KXHIGHCHI-26JUN16-B75.5` as a **75–76°F interval** at **Chicago Midway**, settled from the final NWS Daily Climatological Report. The page also identifies the event as mutually exclusive. This is direct venue evidence; it is not a convention inferred from another market's ticker.

The repository interprets `B75.5` as below 75.5°F (`src/sibyl/domains/weather/parser.py:211`), prices its lower tail (`model.py:547`), settles it from that inequality (`src/sibyl/cli/factory.py:5749`), and complements its probability to an exceedance curve for CRPS (`src/sibyl/monitoring/weather_crps.py:234`). Chicago observations come from KORD/O'Hare (`src/sibyl/domains/weather/data/nws_fetcher.py:30`) rather than the rule's Midway station.

The venue's [numeric strike documentation](https://docs.kalshi.com/getting_started/targets_and_milestones) provides the authoritative `floor_strike` / `cap_strike` path. During final review on September 16, the live-market endpoint returned 404 for this archived contract; the documented [historical market endpoint](https://api.elections.kalshi.com/trade-api/v2/historical/markets/KXHIGHCHI-26JUN16-B75.5) returned its metadata. The captured [selected-field fixture](repros/weather_contract_metadata_20260916.json) has `strike_type="between"`, `floor_strike=75`, `cap_strike=76`, `expiration_value="77.00"`, `result="no"`; its rules confirm Midway and the daily climatological report. The exact-date [event page](https://kalshi.com/markets/kxhighchi/highest-temperature-in-chicago/kxhighchi-26jun16) independently shows the intervals. General endpoint inclusivity, rounding and tail interpretation still require full-partition fixtures plus corresponding rules before implementation. A midpoint ticker alone is insufficient evidence for the boundaries or a `T` leg's direction.

## Executable evidence

The companion [offline reproduction](repros/weather_geometry_20260915.py) imports real parser/model/settler/strategy/arbitrage code. It replaces the weather observation boundary with a specified 50°F reading and uses an isolated zero-confidence stub only to test the proposed partial guard's sufficiency. It changes no persisted state and contacts no external service.

```bash
PYTHONPATH=/private/tmp/sibyl-pipeline-weather-geometry-20260915/src \
  /Users/dro/rice/sibyl/.venv/bin/python \
  docs/audits/repros/weather_geometry_20260915.py
```

Observed on this source:

| Check | Actual result | Market meaning / consequence |
|---|---|---|
| Model prediction for B75.5 at 50°F | P(YES)=0.99 | 50°F is outside the 75–76°F range. |
| Settler for B75.5 with observed high 50°F | `(contract, True, 50.0)` | YES is false under the official range rule. |
| Chicago station | KORD | The venue names Chicago Midway. |
| Adjacent bounded intervals priced 11¢ and 31¢ at mid | One threshold-arbitrage opportunity | Ordered interval masses need not be monotone; this is not a threshold-order arbitrage. |
| HRRR strategy after model returns probability 0.5, confidence 0, reason `missing_authoritative_geometry` | One signal | A model-only abstention does not stop the independent probability path. |
| Correlated-position event key | `WX:DAILY_HIGH:2026-06-16:CHI` | Risk grouping depends on structural parsing and must survive any eligibility guard. |

This is a defect reproduction, not a claim that live trades or historical rows were queried. Deployment and data impact require timestamped service/ledger evidence from the main audit.

The reproduction exited successfully; its complete [captured output](repros/weather_geometry_20260915.json) is included. The script passes Ruff formatting and lint checks. `git diff --check` passes. No production code or test expectation changed in this draft.

## Producer and consumer map

| Surface | Current boundary | Required complete change |
|---|---|---|
| Discovery | `cli/factory.py:1770` reads complete market objects but retains only `ticker`; `weather/market_scanner.py:147` similarly derives metadata from text. | Persist or atomically register the authoritative geometry/rule identity for every scanned contract. Missing or conflicting data must be explicit. |
| Structural parsing / risk | `weather/parser.py:131`; `domains/shared/scalar_bracket.py:242` parses weather to create correlated-exposure event keys. | Keep structural identity separate from permission to forecast, quote, trade or settle. Unknown geometry must not erase risk groups for already-held positions. |
| Registry routing | `domains/registry.py:124` and `:183` route metadata and models. | All forecast-producing entrypoints need the same eligibility decision; ordinary parsing remains available to accounting/history. |
| Main model | `weather/model.py:405` calls canonical threshold probabilities, then flips B. | Evaluate a common event distribution at verified endpoints, then obtain YES probability from tail probability or bounded mass. Preserve native synthetic-threshold semantics explicitly. |
| Event coherence | `weather/ladder_cache.py:107` registers ticker midpoint/threshold values; model memo keys their canonical probabilities. | Register the union of true endpoints. Coherence belongs to the CDF at endpoints; interval masses are differences, not values to monotonize across brackets. |
| Independent strategies | `hrrr_override.py:137` computes its own CDF; `tail_harvester.py:310` computes probabilities from percentiles; `pair_trader.py:209` can modify an initial model probability. | Apply shared contract eligibility before any independent probability/sizing path. Each strategy must express the probability of the actual YES event. A generic confidence-zero result is insufficient. |
| Other strategy consumers | `cycle_sniper.py:101`, `precip_timing.py:126`, `weather_mm.py:86` consume predictions; the MM bridge can still set fair value from an abstention stub. | Explicit abstention must prevent new quotes/signals and clear stale actionable fair values where applicable. Preserve unrelated precipitation/legacy behavior. |
| Threshold arbitrage | `weather/threshold_arb.py:91` sorts every event by threshold and asserts monotone pricing. | Restrict cumulative-order checks to genuinely nested contracts. Partition/no-arbitrage checks are a different calculation. |
| Alternate synthetic pricing | `execution/price_feed.py:280` (`WeatherPaperPriceFeed`) computes raw one-threshold CDF prices without direction geometry. | Explicitly restrict it to supported synthetic threshold contracts, or use the same verified-geometry projection. It is separate from the main factory's venue quote feed. |
| Baseline observation writer | `execution/live_trader.py:6272` indexes a canonical threshold ladder directly; `weather/baseline_observations.py:117` writes the resulting probabilities. | Snapshot the same event distribution and project it to each verified contract. New record-only rows require the same eligibility as decision rows. |
| Ledger provenance | `execution/live_trader.py:6582` deliberately leaves weather strike geometry NULL and expects future parsers to recover it. `learning/alpha_event_ledger.py:741` already accepts basic strike fields. | Stamp immutable geometry, interpretation version, venue/rule identity and units on new rows. Do not make historical meaning depend on the currently installed parser. Basic numeric strike fields alone do not capture source/rounding conventions. |
| Settlement | `cli/factory.py:5662` applies T/B inequalities to NWS-derived extrema after the recently fixed local-day gate. | Resolve actual contract geometry against the rule's exact station/product/rounding; preferably use the official exchange result for binary outcome and an independently provenance-stamped official scalar for scoring. Keep unresolved held positions visible without fabricating outcomes. |
| Observation source | `weather/data/nws_fetcher.py:30`, `:54`, `:260` choose station and reconstruct extrema; final NWS climate reports are not what the live METAR endpoint returns. | Map exchange series to official station and final report product. Validate field, local date and revision identity. Updating KORD to KMDW alone does not establish final-product equivalence. |
| CRPS / scoreboard | `monitoring/weather_crps.py:430` reparses old ledger IDs; `:234` interprets B as complement; `scoreboard.py:2641` persists the series. | Route rows by immutable semantics/version; a partition needs a consistent distribution reconstruction and documented endpoint treatment. Never silently rescore older rows using corrected interpretation. |
| Training / backtest | `weather/trainer.py:267` and `backtest.py:180` generate synthetic single-threshold labels. | Such labels may still train an endpoint CDF, but evaluation must include actual held-out venue partitions and the same official scalar/source. Synthetic threshold accuracy is not proof of real-contract validity. |

## Guard assessment

No runtime guard was added in this draft. Two tempting small changes were investigated and found incomplete:

1. **Model-only abstention** leaves HRRR, ensemble-tail, spatial-bump, alternate paper-price and MM paths able to calculate actionable values. The executable reproduction demonstrates an HRRR signal after confidence-zero abstention.
2. **Returning `None` for compact tickers from the parser** removes risk grouping for existing positions and changes how historical CRPS rows are parsed. It also conflates structural ownership with market eligibility.

A coherent temporary guard is feasible only as an explicit multi-surface behavior change: preserve structural parsing; carry an unsupported/verified geometry decision; reject new signal, quote and baseline production everywhere; refuse synthetic settlement without hiding held positions; and keep historical score interpretation unchanged. Since all current compact discovery paths discard geometry, this would suspend the compact temperature books until their metadata and scoring path are rebuilt. That operational consequence belongs in a separately reviewed implementation, not inside a parser cleanup or the four focused environment fixes.

## Proposed complete correction

1. **Capture contract truth.** Add immutable market-rule/geometry snapshots from the discovery API, including venue, event, metric, station/report source, reference day, units, bounds, inclusivity/rounding and fetch/rule version. Require validated metadata for compact venue contracts. Preserve synthetic legacy/ForecastEx contracts as an explicitly separate interpretation.
2. **Centralize YES-event projection.** Derive each contract probability and outcome from that snapshot. The model may supply an endpoint CDF; a range uses probability mass between its endpoints. Every independent strategy either supplies its own event distribution to that projection or abstains.
3. **Keep measurement versions separate.** Stamp new geometry semantics on predictions and settlement provenance. Exclude or quarantine unsupported historical rows from new evaluation cohorts through a reviewed, reproducible data operation. Retain the original records and previous series lineage; do not overwrite history in a deployment hook.
4. **Reconnect all consumers.** Carry the snapshot through risk/quote/signal, baseline rows, settlement bus, ledger, scoreboard and tournament inputs. Correlated-position keys continue to identify the underlying event independently of tradability.
5. **Prove release behavior.** Re-enable only with captured primary-source fixtures and end-to-end tests spanning a full partition, both tails, station/date boundaries, and restart/replay with missing metadata.

### Acceptance tests

- For the official Chicago interval example, observed integers 74/75/76/77 settle NO/YES/YES/NO; forecast mass is low far below and far above the interval and peaks inside it.
- Both low and high tails use captured exchange metadata; no `T` prefix or guessed midpoint decides direction or width.
- A complete fixture partition has nonnegative masses with a documented total; endpoint-CDF coherence does not impose monotonicity on interval probabilities.
- Missing/malformed/conflicting metadata produces no new order intent, MM quote, synthetic paper price or ledger forecast from **every** independent strategy and observation writer.
- Held unsupported positions remain in risk exposure groups; settlement refuses unsupported truth without fabricating a scalar or YES outcome.
- Chicago uses the final Midway product/date and preserves that source in the recorded scalar. A test where KORD and KMDW differ must select the rule's station.
- Existing local-day-close tests stay green, including DST and the post-midnight publication margin.
- New model/scoring semantics cannot mix with old NULL-geometry rows, even after a restart, scoreboard replay or parser upgrade. Historical rows remain unchanged.
- Legacy synthetic thresholds and unrelated domains keep their documented behavior; their tests do not masquerade as venue-contract tests.

## Delivery boundary

This draft contains this audit/design and the reproducible diagnostic only. It changes no production code, configuration, model artifact, live service, registry label or historical row. It is a reviewable follow-up to the environment wiring fixes, with an explicit unresolved correctness blocker rather than an assertion that weather forecasts or scoreboards are valid.
