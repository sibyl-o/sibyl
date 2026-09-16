# Sports cohort recording audit — 2026-09-15

Source baseline: `4213fe4cde18738060cc66292bddfc8ff9658751` (`origin/main`).
Worktree: `/private/tmp/sibyl-pipeline-cohorts-20260915`, branch
`codex/pipeline-cohort-audit-2026-09-15`. Validation completed 2026-09-16 UTC.

This is a source audit and fixture-backed repair of the NFL/MLB/NHL cohort
recording path. It is not proof that a deployed service loaded this source or
that a live database contains the required features. No service, live database,
model artifact, registry entry, cohort roster, or training policy was changed.

## Findings and repairs

| Boundary | Confirmed fault | Repair and source evidence |
|---|---|---|
| Scanner → contract | All three entrypoints looked for matchup fields directly on `ContractMetadata`; actual parsers put them in `.extra`. Every parsed game was discarded. | NFL adapter reads `.extra` at `scripts/run_nfl_cohort_shadow.py:176`; MLB at `scripts/run_mlb_cohort_shadow.py:157`; NHL at `scripts/run_nhl_cohort_shadow.py:119`. Only game moneylines are eligible. Legacy no-matchup contracts, spreads, totals, futures, and unrecognized contracts are excluded. |
| NFL → feature address | The ticker supplies a civil game date, not an NFL week. Reading a nonexistent `week` still drops every game after correcting `.extra`. | The domain DB uses `NFLDatabaseConfig.from_env()` at `scripts/run_nfl_cohort_shadow.py:141`; the same `resolve_season_week` used by production resolves season, week, canonical team spellings, and orientation at line 179. Unresolved schedules are skipped. |
| MLB/NHL → supporting data | Calling `extractor.extract(game)` without supporting frames leaves DB-dependent feature families missing. | Reuse each plugin's cached production context and the model's feature extraction arguments: MLB `scripts/run_mlb_cohort_shadow.py:181`, NHL `scripts/run_nhl_cohort_shadow.py:143`. MLB also reuses game-row augmentation for starters and schedule fields at line 188. Empty game history raises and the daemon skips recording. No model weights are loaded by these feature-only helper instances. |
| Predictor → contract probability | Artifacts emit P(home wins), but the shared runner wrote that value for away-team contracts too. A selected NO side also needs a separate P(YES) forecast for scoring. | Daemons carry parsed `is_home` over static base fields: NFL `cohort_shadow_daemon.py:202`, MLB line 168, NHL line 134. `src/sibyl/domains/shared/cohort_runner.py:452` projects to P(contract YES), stamps `forecast_prob`, then converts `Signal.model_prob` to the selected side. JSONL and alpha-ledger therefore retain the same YES forecast. |
| Feature vector → XGBoost | Absent trained columns were silently replaced with zero. The wrapper could record a probability even when its trained inputs were mostly missing. | `src/sibyl/domains/shared/tabular_single_expert.py:288` preserves missing/None/nonfinite inputs as NaN and invokes the existing sports starvation guard before prediction. This reuses the production threshold and environment override. Real zero remains zero. The runner also skips empty dictionaries at `src/sibyl/domains/shared/cohort_runner.py:297`. |

## Per-domain wiring after repair

| Domain | Contract and feature context | Recording |
|---|---|---|
| NFL | Real `NFLMarketScanner` → `NFLContractParser` moneyline `.extra` → `resolve_season_week` → `NFLFeatureExtractor(home, away, season, week)` using the same domain DB handle. January postseason games use the schedule's prior-year season label. | `NFLCohortShadowDaemon` passes the same extracted dictionary to each configured artifact, preserving model IDs. Parsed `is_home` determines contract orientation. |
| MLB | Real `MLBMarketScanner` → `MLBContractParser` win `.extra`, including canonical Baseball-Reference team codes → `MLBDomainPlugin.get_prediction_context` → `MLBPredictionModel._augment_game_from_games_df` and `_extract_features`. | `MLBCohortShadowDaemon` → shared predictor and runner. Starter features consume point-in-time boxscores; season-cumulative removed features are not reintroduced. |
| NHL | Real `NHLMarketScanner` → `NHLContractParser` moneyline `.extra`, using the season end year → `NHLDomainPlugin.get_prediction_context` → `NHLPredictionModel._extract_features`. | `NHLCohortShadowDaemon` → shared predictor and runner. Cup/conference/division, totals, and puck-line contracts do not receive game-win forecasts. |

The shared runner still resolves registry versions at construction
(`src/sibyl/domains/shared/cohort_runner.py:231`), writes validator JSONL, then
mirrors with `mint_signal_provenance` and `record_only=True` (lines 396–397).
Unknown versions remain unmirrored; no identity is invented. It never calls a
strategy, risk manager, or executor. The nine checked-in XGBoost members in
`configs/paper_{nfl,mlb,nhl}_cohort.toml` are unchanged. No historical rows are
rewritten or backfilled.

## Reproduction and validation

`tests/unit/scripts/test_sports_cohort_live_io.py:215` starts from synthetic raw
Kalshi response fixtures, runs the real scanners and parsers, injects only the
DB/API/clock/learned-classifier boundaries, and runs the real feature extractors,
tabular predictor, daemon, JSONL writer, provenance stamper, and alpha-ledger
INSERT builder. The SQL boundary captures inserts in memory; tests never write
to PostgreSQL. The class score is fixed only at the learned-model boundary, where
the fixture also checks the actual extracted feature value it receives.

The fixtures cover NFL alias normalization and January season/week resolution,
MLB aliases and starter ERA from boxscores, NHL season labels and recent form,
home/away projection under YES and NO, unchanged model identity/version,
unsupported contracts, unavailable context, empty extraction, and unavailable
trained columns. `tests/unit/domains/shared/test_tabular_single_expert.py:101`
also covers native missing-value semantics and refusals before calling XGBoost.

Red evidence: **6 failures** initially reproduced the all-games-dropped fault;
after restoring IO, **8 failures** reproduced fabricated zero inputs and rows
recorded from starved features. Focused cohort suite: **90 passed** before the
additional three empty-extraction cases. Final broader command/result is below.

```bash
RENV_CONFIG_AUTOLOADER_ENABLED=false \
PYTHONPATH=/private/tmp/sibyl-pipeline-cohorts-20260915/src \
/Users/dro/rice/sibyl/.venv/bin/python -m pytest \
  tests/unit/domains/nfl tests/unit/domains/mlb tests/unit/domains/nhl \
  tests/unit/domains/shared/test_tabular_single_expert.py \
  tests/unit/domains/shared/test_cohort_runner.py \
  tests/unit/domains/shared/test_starvation_guard.py \
  tests/unit/scripts/test_sports_cohort_live_io.py \
  -o addopts= -q --tb=short
```

Result: **2,396 passed**, with two existing MLB deprecation warnings about removed
season-cumulative feature frames. Ruff check/format and `git diff --check` pass.
The R environment setting prevents the repository's `.Rprofile` from attempting
an unrelated renv installation during its base-R parity tests.

## Dependencies and remaining limits

- NHL's two-character venue team codes still require the separate sports audit
  parser repair on `codex/pipeline-sports-audit-2026-09-15`. This branch consumes
  canonical parser output and does not duplicate that normalization. Tests here
  use a three-character NHL matchup that the baseline parser already recognizes.
- The context loaders retain their current-season queries and cache policy
  (`src/sibyl/domains/mlb/plugin.py:112`, `src/sibyl/domains/nhl/plugin.py:105`).
  This does not establish that real feed coverage satisfies each artifact's
  feature set. The existing starvation guard may honestly suppress recording.
- The shared wrapper's Bayesian path is unchanged at
  `src/sibyl/domains/shared/tabular_single_expert.py:309`. In particular, NHL's
  legacy Bayesian feature adapter and group identifiers need a separate audit
  before adding Bayesian members; the checked-in rosters contain only XGBoost.
- Artifact files and registry versions are still separate startup reads. These
  tests prove identity propagation given a version, not atomic artifact/version
  provenance. They do not certify saved model calibration or ensemble semantics.
- Cohorts use independent periodic scans, not production's same-tick context or
  complete trading gates. Restoring this stream does not by itself establish a
  fair paired promotion comparison or pregame-only sampling.
- Existing startup constructor failures return permanent idle IO callables for
  that process. That recovery behavior, exchange quote/schema changes, actual
  deployed rosters/artifacts, and live settlement/scoreboard accrual remain
  outside this fixture-backed repair.
