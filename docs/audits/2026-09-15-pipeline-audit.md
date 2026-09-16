# Sibyl pipeline audit — factory, brain, IPC and domain contracts

Audit started 2026-09-15; review and verification continued 2026-09-16.
Source base: `4213fe4cde18738060cc66292bddfc8ff9658751` (fetched `origin/main`).
The inspected main checkout and gmk checkout were both at
`233af9fd9ba87e28c12ded84d783bde53f34a8e5`; deployed observations below are
timestamped snapshots, not assertions that gmk already runs these drafts.

## Conclusion

The shared factory, trading loop and local settlement/measurement bus form a real
pipeline. Several boundaries nevertheless change the meaning of their inputs:
home-team probabilities become away-contract probabilities, side-relative
confidence is compared with a YES outcome, cash is mistaken for portfolio NAV,
and a process-wide model label is applied to another domain's predictions.
Other advertised connections exist only as interfaces or partially wired paths.

The audit produces six focused code drafts and a separate weather geometry
design/reproduction draft. These repair reproduced defects without activating
dormant execution, changing promotion policy, rewriting historical outcomes, or
deploying models. They do **not** establish that every domain's forecasts or
automatic actions are trustworthy. The most important remaining blockers are:

1. **Weather market meaning:** real bounded Kalshi temperature contracts are
   interpreted as cumulative thresholds; Chicago station provenance disagrees
   with the venue rule. Forecasts, settlement and CRPS can agree with each other
   while describing the wrong event.
2. **Economics target meaning:** CPI training/default distributions use YoY where
   configured contracts and settlement use MoM; Fed parser/model categories do
   not match the settler's corrected categories. Backtest evidence does not
   independently catch these errors.
3. **Brain actuation:** pause/resume, supervisor model reload and advertised
   confirmation gates do not have complete consumer-side implementations.
4. **Delivery and IPC:** traders publish PG events but never start their PG
   receiving lifecycle; several options IPC safety interfaces lack runtime
   callers. Enabling them requires scoped replay/idempotency and execution
   integration, not just one missing method call.
5. **Sports training/serving parity:** NFL calibration uses a different raw score
   from the served seed ensemble; adopted training features lack equivalent
   serving injection. These require artifact/feature contracts and fresh evidence.

## Scope and evidence limits

Covered all factory domain branches (NFL, MLB, NHL, weather, economics, crypto,
equities, and the parallel futures strategy), shared prediction/risk/execution,
settlement and measurement, supervisory observation/action consumers, and
Python/OCaml/R transport. Deep vertical reviews and new regressions concentrate
on the five requested sports/environment domains. The preceding OCaml math
audit is in draft PRs #2209–#2212; this audit does not duplicate its changes.

Evidence consists of symbol/reference tracing, actual internal writer/reader
objects with external dependencies injected, red-to-green regressions, local
subprocess and OCaml tests, read-only gmk process/config/registry/ledger probes,
and independent reviews. It does not include a live broker execution, a full
historical replay, model refitting, or proof of predictive value. Optional
DuckDB/R/Stan/model artifacts and live APIs are covered only where explicitly
reported. All changes are on isolated branches; main and the running fleet
were not modified.

## Architecture: what talks to what

```mermaid
flowchart TD
    Service[CLI / service config] --> Factory[cli.factory.create_live_trader]
    Registry[ModelRegistry JSON or PG] --> Factory
    Factory --> Plugins[DomainRegistry and domain plugins]
    Market[MarketClient / price feeds] --> Trader[LiveTrader]
    Plugins --> Context[Parser + prediction context + model]
    Context --> Strategy[Directional / hybrid / domain strategy]
    Strategy --> Quality[Prediction quality]
    Quality --> Risk[RiskManager fixed gate ladder]
    Risk --> Executor[TradeExecutor and venue]
    Factory --> Trader
    Trader --> Strategy
    Executor --> Book[PnLTracker + checkpoints]
    Trader --> Forecast[AlphaEventLedger forecasts]
    Settlers[Domain / venue settlers] --> Trader
    Trader --> Bus[Local settlement bus + PG publishing]
    Forecast --> Measure[Forecast settlement sweep]
    Measure --> Score[Measurement bus / scoreboard]
    Bus --> Score
    Bus --> Learning[Calibration / drift / lessons / anomalies]
    Learning --> Queue[ResearchQueue / tournament]
    Queue --> Registry
    Book --> Brain[Supervisor / Architect observation]
    Brain -. incomplete action consumers .-> Trader
    Bus -. receiver lifecycle missing in traders .-> Remote[Other trader processes]
    Trader --> DX[Python / OCaml file bridge]
    Factory --> RPC[Warm R / OCaml RPC clients]
```

### Shared boundary map

| Boundary | Actual contract | Audit result |
|---|---|---|
| CLI → factory | `cli/trading.py::run_impl` resolves config and calls `create_live_trader`; factory splits comma-delimited domains. | Fixed CLI rejection of valid domain lists, and startup suppression of plugin `ValueError`. A requested domain must not silently disappear. |
| Registry → plugin | `_resolve_model_dir` chooses a path; plugin constructs/loads the domain model. A registry promotion is a label mutation, not a reload of an existing process. | Economics/weather sentinel handling fixed separately. Selected-path identity is captured per domain in this draft. Path equality is provenance intent, not proof of loaded bytes or fallback-free inference. |
| Plugin → strategy | `DomainRegistry` routes via each parser's `can_handle`; `get_prediction_context` supplies domain data; model returns prediction and feature metadata. | Deep sports/environment reports trace each context join and target definition. Contract metadata lives in `.extra`; the cohort scripts previously read nonexistent flat attributes. |
| Strategy → risk → execution | Quality checks precede the fixed `RiskManager` ladder; `LiveTrader` records and submits approved signals. Scalar-event/binary dedup is a separate exposure contract. | Existing order preserved. Opt-in feature-health enforcement is not given features by the LiveTrader risk calls; contextual selector can return a string where the caller needs a strategy object. Both remain explicit wiring gaps. |
| Decision → provenance | Minted `prediction_id`, model ID/version, feature-set and regime fields travel in signal metadata and the pairing registry. | Fixed process-primary identity leakage across domains and loss of pinned/deprecated-artifact measurement. Decision registry, ledger, settlement JSONL and validator bridge now agree when identity is known. |
| Outcome → learning | `SettlementEvent.outcome` is YES-relative; `predicted_prob` is chosen-side-relative; `prob_yes` is the normalization boundary. | Drift, auto-refit, lessons and economics Bayesian update fixed to consume that boundary. Unknown-side history must not invent probability errors. |
| Settlement → scoreboard | Factory subscribes alpha ledger before scoreboard. Forecast-only sweeps update ledger rows and publish measurement events; model/version defines the measured series. | Fixed cross-model/version event dedup and premature seen markers. Deferred queues/fail-soft callbacks still do not provide durable delivery. |
| Research → deployment | Domain tournament adapters and registry promotion exist; newer sports/autopilot routes use `serving_restart`. | Supervisor uses SIGUSR1 config reload instead, which does not reload model weights. Common gate/reload semantics remain incomplete. |
| Checkpoint → central brain | PnLTracker stores cash separately from realized/unrealized PnL; kill state is nested. Registry metrics are nested too. | Brain draft repairs real writer/reader mismatches. Filename discovery is not authoritative ownership or process liveness. |

### Domain matrix

| Domain | Factory and context | Forecast / settlement / measurement | Principal result |
|---|---|---|---|
| NFL | Registry sentinel → NFL plugin; canonical schedule/season/week, DB feature context. | Game model + separate futures; native/venue settlement; binary ledger metrics. | Serving context inspected; cohort parser/week/context repaired. Ensemble/calibrator score mismatch and adopted-feature parity remain. |
| MLB | Pinned or registry-selected plugin; DB games, starter/boxscore and other context. | Home classifier must project to contract team; completed-game/doubleheader-safe settlement; binary metrics. | Away probability and interval orientation fixed; pinned identity captured; cohort real context restored. |
| NHL | Registry/plugin; schedule uses season end-year and canonical team codes. | Game model plus cached futures bracket; game/finalized venue settlement; binary metrics. | Short aliases/splits, raw-score intervals and known futures season mismatch fixed. Futures model identity/rule calibration remains distinct work. |
| Economics | Registry posterior + FRED startup snapshot and optional side inputs. | Mixed monthly scalar and Fed categories; monthly/Fed settlers; threshold scoreboard family. | Sentinel, exact reference-month settlement and Bayesian side convention fixed. CPI/Fed target contracts, stale context, vintage and backtest evidence remain. |
| Weather | Registry/pinned artifact + forecast service/cache + wrapper; independent ensemble components. | Forecast distribution / baseline observations; station-local closure and realized values; CRPS. | Sentinel and multi-domain refresh fixed. Bounded geometry/station mismatch is an unresolved semantic blocker across this entire path. |
| Crypto | Price/data services and registry model; option/LOB/macro context; in-process shadow forecasts. | End-of-cycle coherent bracket records; result sweeps; paired RPS. | Shared identity and scoreboard dedup reviewed. Model's DX regime writer lacks the factory bridge assignment. No new crypto model math claim. |
| Equities | v7/configured artifact and equity context; Festina and ordinary directional entrypoints differ. | Alpha-ledger/Festina/strategy accounting use different measurement paths and horizons. | Shared brain/accounting and registry boundaries audited; v7 training and the separate Festina executor were not re-audited in depth. |
| Futures | Domain plugin is a parser/stub; TSMOM/beta strategy emits signals directly. | IBKR/paper executor and continuous-PnL evidence, not a binary classifier path. | Do not infer classifier provenance from plugin registration. Shared checkpoint NAV applies; futures strategy math is outside this vertical audit. |

## Code drafts and detailed reports

All branches start at the source base above. PR links and exact final validation
are supplied in their descriptions. No branch is merged or deployed by the audit.

| Branch | Corrections / artifact | Detailed report |
|---|---|---|
| `codex/pipeline-core-audit-2026-09-15` | Requested-domain startup failures, comma-list CLI, selected-artifact identity with bounded outage recovery and consistent outcome sinks. | This report. |
| `codex/pipeline-brain-audit-2026-09-15` | NAV, nested halt, deployed weather filename, real registry backend/format, nested quality metrics. | `2026-09-15-pipeline-brain-audit.md` in that branch. |
| `codex/pipeline-sports-audit-2026-09-15` | MLB away target, MLB/NHL calibration intervals, NHL aliases/season, sports artifact completeness. | `2026-09-15-pipeline-sports-audit.md`. |
| `codex/pipeline-cohort-audit-2026-09-15` | Real parser metadata, canonical schedule/context, team/side projection, missing-feature refusal. | `2026-09-15-pipeline-cohort-audit.md`. NHL short-alias support also needs the sports branch. |
| `codex/pipeline-environment-audit-2026-09-15` | Economics/weather artifacts and feeding; economics reference months and Bayesian orientation. | `2026-09-15-pipeline-environment-audit.md`. |
| `codex/pipeline-ipc-audit-2026-09-15` | Persistent risk halts, correlated/deadline-bounded RPC, probability orientation, measurement retry/dedup. | `2026-09-15-pipeline-ipc-audit.md`. Coordinate halt changes with existing #2199. |
| `codex/pipeline-weather-geometry-audit-2026-09-15` | Offline reproduction and complete correction/migration design; no partial runtime activation. | `2026-09-15-weather-contract-geometry.md` and `repros/weather_geometry_20260915.py`. |

### Core correction details

- **Fail construction rather than drop a requested plugin.** The old registry
  loop treated every `ValueError` as an unknown domain, including absent model
  artifacts/schema failures and live-routing validation. Those errors now reach
  the caller. The CLI validates each nonempty trimmed comma-list member.
- **Attribute each domain to its selected artifact.** A unique normalized path
  match within that domain resolves `(model_id, version, path)`, independent of
  production/deprecated status. Ambiguous or missing identities remain unknown
  and cannot borrow the primary domain's model. Absolute selected paths remain
  available for recovery. Unresolved lookups retry at most once per minute per
  domain; successful identities stay fixed for the process. One domain's lookup
  failure does not stop the next domain's resolution.
- **Carry the same identity through settlement.** Both signal registration
  paths use the per-domain identity. Minted decision provenance updates the
  top-level pairing identity as well as nested metadata; observation rows cannot
  replace traded-decision provenance. Settlement JSONL and validator sinks use
  decision metadata first and do not fall back to a foreign process-wide label.
  Legacy directly constructed single-domain traders retain their fallback path.
  Known model identity does not arm the optional validator-outcome bridge:
  decision records preserve its tournament eligibility separately. Restored
  legacy records retain their prior eligibility while using corrected identity.

Independent review found the initial implementation's permanent `None` cache
and its remaining validator/JSONL split. Regressions now cover recovery without
following a changed production label and all four actual prediction/settlement
sinks. Artifact content mutation, model fallback and the separate NHL futures
predictor still require a stronger loaded-model manifest than path matching.
Final review also caught unintended validator-bridge activation from newly known
IDs; actual cycle/tick decision-to-settlement regressions now preserve the
existing tournament opt-in. The affected execution suite returned **331 passed**
with three existing AsyncMock warnings. Four new mypy narrowing errors were
corrected; the changed-source type check then returned no issues.

## Timestamped deployed observations (read-only)

These commands inspected unit state, whitelisted configuration/checkpoint fields
and SELECT queries. No credentials were printed; no services or books changed.

### Process observations

`2026-09-15 23:57:49 UTC`, `systemctl [--user] show`:

| Surface | Observed state |
|---|---|
| System Architect | `inactive/dead` |
| System supervisor-watch timer | `active/waiting` |
| System autopilot-canary timer | `active/waiting` |
| User NFL, NHL, MLB, weather, equities, futures | Each `active/running` |
| User economics and crypto | Each `inactive/dead` |
| User retrain-consumer timer | `inactive/dead` |

`2026-09-15 23:59:33 UTC`, separate system-scope probe: sports/environment/crypto
counterparts were `inactive/dead`; the system economics market-maker was
`activating/auto-restart` after SIGABRT, with an ExecStart for the independent
`scripts/paper_mm_kalshi.py --domain economics` path. Its existence does not make
the inactive directional economics book active. The weather-ForecastEx service
and system retrain-consumer timer were also `inactive/dead`.

### Configuration, checkpoints and registry

- Actual service configs selected NFL/NHL `@production`, MLB
  `models/mlb_20260712`, and weather `models/weather_v2`. MLB had no explicit
  tournament model ID. Weather wrote **`data/paper_state_weather_v2.json`**,
  outside the old watcher's glob.
- Observed weather checkpoint: initial `100000`, cash `1516294`, realized
  `1459196`, unrealized `-16538` cents, 27 open positions. PnLTracker's NAV
  identity gives `1542658`; old brain readers gave `1499756`. This is an
  accounting-contract comparison, **not a valid performance claim** given the
  unresolved market geometry/settlement errors.
- The stale economics checkpoint had initial `1000000`, cash `987628`, realized
  `-8885`, unrealized `-1165`: writer NAV `989950`, old reader `986463` cents.
  Futures likewise differed (`10184007` versus `10188621`).
- Registry SELECT returned production rows for `nfl_lf4_20260711`,
  `nhl_honest_20260711`, `economics_bayesian_v3`, `weather_v2`, `crypto_v16b`,
  `equities_v7`; no MLB production row and no `paper_active` rows. A separate
  path query found the unique **deprecated** `mlb_20260712` entry for the served
  pin. This demonstrates why production-label lookup alone loses that book's
  measurement identity; it does not by itself explain all missing live rows.

### Measurement activity

Read-only ledger query timestamp: **`2026-09-16 00:14:58.171984+00`**.
Window: predictions in the preceding seven days; settled counts are among those
predictions, not all settlements in the window.

| Domain returned by query | Predictions | Of those, settled |
|---|---:|---:|
| NFL | 36 | 6 |
| Weather | 1,307 | 768 |
| Equities | 301 | 0 |

No MLB, NHL, economics or crypto rows appeared in that window. This is activity
evidence, not a causal diagnosis or a model-skill score. Seasons, process state,
prediction guards and horizon can all affect counts; equities' zero settled
rows alone does not establish a settlement defect.

## Remaining work, ordered by dependency

1. Establish venue-grounded weather geometry/station/product metadata and
   economics target units/categories. Version historical measurements before
   rescoring. The weather design enumerates independent strategy bypasses that
   make a model-only guard incomplete.
2. Define training/serve manifests: feature names plus computability, classifier
   score basis, calibrator basis, target identity, artifact digest/version and
   fallback behavior. Validate sports promotion on common held-out games and
   the actual served post-processing.
3. Build a declared active-book inventory. Preserve domain/sleeve ownership
   through checkpoints, metrics and control actions; historical files must not
   masquerade as active processes. Align cross-domain returns by timestamp
   before correlation; kill-switch agreement is not market-regime agreement.
4. Unify promotion/reload/pause acknowledgment with existing gates. Do not
   report successful actuation from registry/file writes alone. The inactive
   Architect observation limits current exposure but does not repair its APIs.
5. Design scoped event delivery with durable IDs, cursors/outbox and subscriber
   idempotency, then connect trader listener lifecycle. Retry eligibility fixes
   do not supply a retry scheduler or recover fail-soft swallowed failures.
6. Connect options execution only after identifying actual producers, canonical
   live-book ownership and terminal idempotency. Intent-Ack schema coverage and
   a synthetic book seed are not evidence of protected runtime orders.
7. Repair opt-in contextual selection/feature-health forwarding before enabling
   those paths. Keep unknowns visible instead of filling missing model features
   or substituting an unrelated identity.

## Verification and documentation drift

The existing static wiring report returned **139 tested-but-not-runtime-imported
modules**, classified as 61 `DARK_TOOL`, 64 `DARK_DEFERRED`, and 14 `WIRED_FP`.
It did not discover a new forgotten module. This classification is not 139
runtime defects, and import reachability cannot validate payload meaning,
service lifecycle or the writer/reader disagreements reproduced here.

Each detailed report records exact focused/broad test commands, red failures
and final results. The publication pass also combines all code branches for
integration checks, verifies final review heads, runs Ruff/whitespace checks and
`just pre-push`, and verifies remote draft status. A known baseline repository
check flags undocumented `src/sibyl/domains/nfl/season_week.py`; this audit does
not claim the full repository pre-push suite passes if that blocker remains.

Core final regression command returned **734 passed, 3 warnings in 34.57s**;
the warnings are existing un-awaited AsyncMock reconciliation fixtures. Ruff
and `git diff --check` passed. The first broader run exposed an old test that
expected registered pins to remain unmeasured; it now tests unresolved identity
separately from the real registered-pin path. The new end-to-end settlement test
also had a mistyped mocked helper name, corrected before the final run.

```sh
PYTHONPATH=/private/tmp/sibyl-pipeline-core-20260915/src \
RENV_CONFIG_AUTOLOADER_ENABLED=false \
/Users/dro/rice/sibyl/.venv/bin/python -m pytest \
  tests/unit/cli/test_factory*.py tests/unit/cli/test_run_validation.py \
  tests/unit/execution/test_alpha_ledger_crypto.py \
  tests/unit/execution/test_live_trader*.py \
  tests/unit/execution/test_settlement_publish.py \
  tests/unit/execution/test_weather_baseline*.py \
  tests/unit/models/test_registry*.py \
  -q -o addopts= --disable-socket --allow-unix-socket
```

Historical AGENTS prose supplied with the request conflicts internally over
#1205's status and predates the current `CLAUDE.md`/ADR-028 equities evidence
basis. It must not be used as an oracle for today's models, mergers, service
liveness or generated module counts. This audit flags that drift and uses
source bytes plus timestamped probes; it does not overwrite historical notes
or the user's main-checkout edits.
