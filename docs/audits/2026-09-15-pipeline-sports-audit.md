# NFL / MLB / NHL pipeline audit — 2026-09-15

## Basis and limits

Source baseline: `4213fe4cde18738060cc66292bddfc8ff9658751` (`origin/main` at worktree creation).
Worktree: `/private/tmp/sibyl-pipeline-sports-20260915`.
Branch: `codex/pipeline-sports-audit-2026-09-15`.

This audit follows the checked-in service/configuration, discovery, parser, model,
feature context, signal/risk, settlement, measurement and training/promotion paths.
It does **not** establish the running host's configuration, loaded artifact hashes,
DB freshness, or historical profitability. The main audit owns timestamped host
probes and shared factory/identity corrections. No trading, deployment, DB writes,
registry promotion, historical backfill or calibration refit was performed here.
Local test registries and injected I/O fixtures were used for reproductions.

Serena was requested by the repository instructions but no Serena tools were
exposed to this agent. Navigation used targeted searches and Python AST outlines.
Line references below refer to this branch after the bounded fixes; references to
the removed behavior describe the baseline diff.

## Wiring matrix

| Boundary | NFL | MLB | NHL |
|---|---|---|---|
| Service → config | `deploy/systemd-user/sibyl-paper-nfl.service:18` uses `/etc/sibyl/paper_nfl.toml`; checked-in counterpart `configs/paper_nfl.toml:30` follows `@production`. | `deploy/systemd-user/sibyl-paper-mlb.service:15` uses `/etc/sibyl/paper-mlb.toml` (hyphen). `configs/paper_mlb.toml:41` is a different pathname and pins `models/mlb_20260712`; do not infer deployed bytes from it. | `deploy/systemd-user/sibyl-paper-nhl.service:11` uses `/etc/sibyl/paper_nhl.toml`; counterpart `configs/paper_nhl.toml:30` follows `@production`. |
| Discovery / refresh | `cli/factory.py:2128`, `domains/nfl/contract_generator.py:93`: real game scan; futures excluded by default; hourly config refresh. | `cli/factory.py:2112`, `domains/mlb/contract_generator.py:32`: real Kalshi scan, binary-pair dedup; hourly refresh. | `cli/factory.py:2088` and `:1871` explicitly include futures both at startup and refresh. `domains/nhl/contract_generator.py:33` accepts game moneylines and optional futures. |
| Factory → loaded artifact | `cli/factory.py:703` resolves registry path and passes it to the plugin; `domains/nfl/model.py:148` loads three heads, feature order, calibrators and seed models. Explicit missing/broken artifact raises `NFLModelLoadError`. | `cli/factory.py:742` → `domains/mlb/plugin.py:74` → `domains/mlb/model.py:130`; failed loads leave `_loaded=False`. | `cli/factory.py:752` → `domains/nhl/plugin.py:78` → `domains/nhl/model.py:130`; failed loads leave `_loaded=False`. |
| Ingest → context | `deploy/systemd-user/sibyl-ingest-nfl.service:14` invokes R ingest; plugin auto-creates `NFLDatabase` from environment (`plugin.py:111`). `model.py:298` normalizes teams and resolves date to DB season/week through `season_week.py:250`. | Ingest includes boxscores (`deploy/systemd-user/sibyl-ingest-mlb.service:15`). `plugin.py:88` caches games, rosters, standings, game pitching/batting and odds (`:137`). `model.py:315` fills starter/game metadata from the matching game row. | Dynamic season ingest (`deploy/systemd/sibyl-ingest-nhl.service:26`); `plugin.py:89`/`:113` supplies current end-year games, rosters and standings. `parser.py:162` uses end-year season labels. Game teams are normalized by the new parser fix. |
| Feature / probability | NFL extractor caches five minutes (`features/extractor.py:46`), with strict prior-week Elo (`features/elo_features.py:65`). `model.py:282` refuses unresolved schedule/futures/starved vectors. `model.py:554` projects home win to the named team. | `features/rolling.py:208` uses strict prior-date boxscores; `trainer.py:222` filters prior games. `model.py:403` builds a feature vector in artifact order; named-team probability is corrected at `:664`. | `features/offense.py:62` and other extractors filter prior dates; `trainer.py:148` also supplies only prior games. `model.py:272` routes futures separately; game moneyline projection is in `:702`. |
| Signal → risk → paper execution | All three use `trading/directional.py:1740` to merge plugin context and call `predict_full`; quality check is `:1794`, nonpositive confidence refusal `:837`, side-specific interval projection `:1129`, and sizing consumes intervals at `:2400`. `execution/live_trader.py:2439`/`:2768` invoke `RiskManager.check_signal`, whose ladder is `risk/risk_manager.py:360`. Neither strategy reprojects a model's home-team probability into its contract team. | Same shared path. | Same shared path. |
| Settlement | Factory registers settler at `cli/factory.py:3002`; `_make_nfl_settler` (`:5376`) matches Eastern kickoff day and team aliases, holds incomplete scores, handles ties as both team contracts NO, and uses a delayed authoritative fallback. | Registered at `cli/factory.py:3000`; `_make_mlb_settler` (`:5141`) uses the named team's completed-game result, holds ambiguous doubleheaders, and falls back to authoritative finalized results. | Registered at `cli/factory.py:2998`; `_make_nhl_settler` (`:4296`) settles final game scores; Cup/conference/division use finalized venue results. Parser correction restores the correct game lookup. |
| Prediction → ledger → score | `cli/factory.py:3642` supplies registry-derived model ID for sentinel configs; `live_trader.py:6543` selects ID, `:6550` resolves version/path, then mints provenance. `cli/factory.py:104` subscribes alpha ledger before scoreboard. `monitoring/scoreboard.py:283` computes binary metrics; `:2148` recomputes and `:2362` persists series. | Same path, with the filesystem-pin identity gap discussed below. | Same path. The current attribution path also needs to distinguish the separate futures predictor from the game artifact. |
| Training → registration → promotion | `scripts/retrain_sports_weekly.sh:66` chooses dates and `:135` runs training into a dated directory. `domains/nfl/trainer.py:232` splits seasons; its calibration/ensemble mismatch is below. | `domains/mlb/trainer.py:318` splits seasons and `:502` splits validation for early stopping/calibration; `:735` fits both calibrators on raw home-win scores. | `domains/nhl/trainer.py:227` and `:362` implement analogous splits; `:533` supplies raw scores to calibrators. |

All trainers register through `cli/training.py:16`. Sports gate entry is
`autopilot/sports_promotion.py:475`; a successful registry change calls
`autopilot/serving_restart.py:120`, which requests a paper-daemon try-restart.
The restart is fail-soft, and a filesystem-pinned config still serves its pin.

## Confirmed defects fixed on this branch

### S1 — MLB away contracts used the home win probability

`MLBContractParser.parse` (`domains/mlb/parser.py:174`) records `is_home`, while
the baseline win conversion ignored it. A 70% home-win model therefore assigned
70% to **both** the home and away YES contracts. Alphabetical binary dedup does
not guarantee retaining the home contract (`domains/shared/binary_event_dedup.py:75`).
The settlement path already resolved the named team, so prediction and label
described different outcomes for away tickers.

Fix: `domains/mlb/model.py:664` complements home probability for explicit
`is_home=False`; existing legacy home-target calls remain compatible. The new
parser→model→settler regression makes `BOSNYY-BOS` probability 0.30 and settles
NO when NYY wins. Baseline test output was `Obtained: 0.7 / Expected: 0.3`.

### S2 — NHL short team codes corrupted parsing and feature joins

The baseline adjacent `{2,3}` regex groups greedily parsed `TBBOS` as `TBB/OS`.
Even the correctly split home alias in `BOSTB` remained `TB`, while feature
tables use `TBL`. Equivalent faults affect `LA/LAK`, `NJ/NJD`, `SJ/SJS`.
The settler had aliases, but could not repair an already-corrupted split.
It also accepted a suffix team absent from the matchup, allowing a false loss.

Fix: `domains/nhl/parser.py:40` disambiguates game teams using the recognized
two-letter codes and emits canonical database codes for game metadata; moneyline
and puck-line suffixes must belong to the matchup. Futures keep their simulator
vocabulary. Regression tests exercise all four aliases in both orientations
through the actual feature extractor/model and final-score settler, plus totals,
puck lines and invalid-team refusal. Baseline parser evidence included
`('OS', 'TBB')` where `('BOS', 'TBL')` was required.

### S3 — MLB/NHL prediction intervals used the wrong calibration input and target

Trainers fit Venn-Abers on raw home-win scores (`mlb/trainer.py:735`,
`nhl/trainer.py:533`). Baseline serving passed the beta-calibrated, potentially
Bayesian-blended **contract probability**, including totals/spreads and stubs.
An away contract's interval also required endpoint reflection.

Fix: `mlb/model.py:583` and `nhl/model.py:437` preserve raw home score, apply
Venn-Abers only to successfully scored win/moneyline contracts, and reflect away
intervals as `[1-upper, 1-lower]`. Tests use real nonidentity beta and fitted
Venn-Abers calibrators. Example red output was `(0.0, 0.5)` versus the required
raw-score interval `(0.5, 1.0)`. This does not assert that a legacy Bayesian blend
has independently validated calibration; that broader model issue remains.

### S4 — NHL trading could price a different season using its cached bracket

The factory includes futures, and the trading model forwarded any future ticker
to a cached bracket. A dashboard-only guard was outside this call path.
`KXNHL-27-*` could receive positive-confidence probabilities from 2026 standings.

Fix: `nhl/model.py:282` refuses a known bracket/contract season mismatch after
lazy bracket initialization. Regression tests run a real bracket simulator,
refuse both older/newer contract seasons and preserve same-season scoring.
Unknown bracket season and cache refresh policy remain explicit limitations.

### S5 — Sports promotion accepted incomplete serving bundles

The baseline `_artifacts_ok` accepted **any JSON file**. A metric-winning
candidate missing any required model head or feature order could replace the
incumbent, after which NFL would fail startup and MLB/NHL would remain unloaded.
A research `multi_target_model.json` is likewise not read by the current loaders.

Fix: `autopilot/sports_promotion.py:270` requires nonempty regular files for all
three heads and `feature_names.json`. Thirteen tests first reproduced promotion
of partial/empty bundles using a real temporary JSON registry; the fixed suite
reports `47 passed`. This is a completeness gate; corrupt contents, incompatible
schemas and files concurrently overwritten after checking still need loader or
artifact-provenance verification.

## Confirmed remaining gaps and follow-up ownership

1. **All sports cohort entry scripts drop real parsed games.** They read
   `getattr(parsed, 'home_team', ...)`/`season`, but `ContractMetadata` stores
   these in `.extra` (`domains/base.py:35`). Evidence:
   `scripts/run_nfl_cohort_shadow.py:174`, `run_mlb_cohort_shadow.py:160`,
   `run_nhl_cohort_shadow.py:120`. A smoke using each real parser and each
   script's actual `_build_live_io`, with only external clients/DB replaced,
   returned `cohort_scan_rows=[]` for all three valid matchups. NFL additionally
   needs schedule-derived week. MLB/NHL extractors receive no supporting frames
   (`run_mlb_cohort_shadow.py:182`, `run_nhl_cohort_shadow.py:140`), and the shared
   runner records raw home probability as every contract's probability
   (`domains/shared/cohort_runner.py:456`). These coupled defects are assigned
   to a separate cohort fix branch; no partial scanner-only activation here.
2. **NFL serves a different score from the calibrator's training score.**
   `nfl/trainer.py:594` fits beta/VA on the primary classifier. `:635` saves only
   seeds 43–46 in addition to the primary. `nfl/model.py:209` loads seed files,
   and `:440` uses their mean whenever two or more exist, without adding the
   primary. Default newly trained bundles therefore serve a four-seed mean
   through primary-score calibrators. The model's raw-ensemble calibration
   comment is inconsistent with the trainer. Resolving this needs an explicit
   artifact/score-definition protocol and refit/migration, not a silent change
   to already-registered models in this wiring patch.
3. **Pinned artifact attribution is incomplete.** `cli/factory.py:601` returns
   no production model ID for a filesystem pin; `live_trader.py:6548` drops an
   alpha row with no ID. The checked-in MLB config is such a pin and has no
   tournament ID. The root audit owns actual deployed configuration and the
   shared served-artifact identity correction. Registry resolution is also
   repeated for path and ID rather than captured as one immutable snapshot.
4. **Adopted features enter training but have no matching sports serving
   injection.** `nfl/trainer.py:199`, `mlb/trainer.py:285`,
   `nhl/trainer.py:201` inject FeatureStore columns after batch extraction.
   Current model feature methods (`nfl/model.py:521`, `mlb/model.py:613`,
   `nhl/model.py:678`) only run domain extractors. A candidate using new injected
   columns may see NaNs at serve, even below the aggregate starvation threshold.
   No assertion is made that a running artifact currently includes such columns.

## Further limitations / risks

- Stored promotion metrics are compared across model records, not recomputed
  against one common set of current games. The scored sample can differ from
  registry `n_val` (MLB/NHL metadata records the full validation split while
  metrics use its calibration partition). Raw classifier metrics also do not
  establish the quality of post-beta/Bayesian/adaptive serving output.
- NHL's `model.py:571` bracket builder uses top four per division and a fallback
  Elo ranking, then caches its simulation. Full league playoff seeding, regular
  season division-market meaning, eliminated teams and snapshot updates need a
  dedicated venue-rule/model audit before treating futures probabilities as
  calibrated. The new guard only addresses known season mismatch.
- NHL plugin context queries only one season and does not wire odds/EDGE frames
  into this game-serving path (`plugin.py:129`). Missing startup-season history
  and feature-family availability should be measured on deployed artifact names.
- NFL/NHL native settlers skip unsupported spreads/totals. Default contract
  generators avoid them, but explicit configured contracts require an
  authoritative settlement route. NFL rescheduled games use a tolerant scoring
  lookup and a stricter direct settlement lookup, relying on delayed fallback.
- Missing model files fail loudly only for explicit NFL loads; MLB/NHL loaders
  log and return unloaded. The promotion completeness check improves one entry
  route but does not repair a manually pinned missing artifact.
- User-provided historical AGENTS prose disagrees with current source in model
  versions/status and merger claims. This audit uses source bytes and does not
  update historical prose into a claim about current deployment.

## Validation

Environment: `/Users/dro/rice/sibyl/.venv/bin/python`, with
`PYTHONPATH=/private/tmp/sibyl-pipeline-sports-20260915/src`; no dependency install.

- New probability/interval regressions: baseline `13 failed, 2 passed, 1 skipped`;
  the unused parameterized NHL settlement case was then removed. Focused
  model suites after fixes: `95 passed`.
- NHL parser/feature/settler/futures regressions: baseline `22 failed, 4 passed`;
  combined NHL regression suites after fixes: `134 passed`.
- Promotion completeness regressions: baseline `13 failed`; complete gate suite
  after fix: `47 passed`.
- Broad NFL/MLB/NHL domains, shared sports prediction tests, sports promotion,
  bootstrap floor, serving restart, factory model-dir/settlers, NFL aliases and
  retrain script tests: first run `2585 passed, 1 failed, 2 warnings`. Failure
  was R startup attempting a network renv bootstrap; the base-R-only file with
  `RENV_CONFIG_AUTOLOADER_ENABLED=false` then returned `8 passed`. The full
  broad command was rerun with that environment setting: **`2586 passed,
  2 warnings in 11.60s`**. Warnings are existing MLB deprecated-frame tests.
- Changed Python files: `ruff check` returned `All checks passed!`; formatter
  applied. `git diff --check` returned no whitespace findings.

Reproduction command for the broad run (disable the optional renv autoloader
so the base-R unit test remains offline):

```sh
RENV_CONFIG_AUTOLOADER_ENABLED=false \
PYTHONPATH=/private/tmp/sibyl-pipeline-sports-20260915/src \
/Users/dro/rice/sibyl/.venv/bin/python -m pytest \
  tests/unit/domains/nfl tests/unit/domains/mlb tests/unit/domains/nhl \
  tests/unit/domains/test_sports_prediction_contracts.py \
  tests/unit/autopilot/test_sports_promotion.py \
  tests/unit/autopilot/test_bootstrap_floor.py \
  tests/unit/autopilot/test_serving_restart.py \
  tests/unit/cli/test_factory_model_dir.py \
  tests/unit/cli/test_factory_settlers.py tests/unit/cli/test_nhl_settler.py \
  tests/unit/execution/test_nfl_team_code_alias.py \
  tests/unit/scripts/test_retrain_sports_weekly.py -o addopts= -q --tb=short
```

## Independent review follow-up — 2026-09-16

The root review of initial head `7d57960b4d35df7405ad0349d0a961a46395069a`
identified a remaining mixed-vocabulary ambiguity in `_game_teams`: `LAKTB`
was accepted as `LA` + `KTB`, then normalized to `LAK` + `KTB`. The same fault
affected `TBLNJ` and `NJDSJ`. Direct real-parser reproduction confirmed that a
short-code moneyline/puck-line suffix could be rejected while totals retained
the corrupted matchup. This finding came from the independent root review;
the initial parser tests used BOS as the opposing canonical team and did not
cover these overlapping prefixes.

The helper now validates both normalized team codes against the existing
ingestion `TEAM_MAP` in `domains/nhl/data/fetcher.py`; it no longer accepts an
arbitrary three-letter fragment. Futures retain their existing vocabulary.
Added regressions cover LAK/TB, TBL/NJ, NJD/SJ, and SJS/LA in both home/away
orders, each moneyline side, each puck-line side, and totals. The actual
feature/model/settler test also exercises the four mixed matchups, and unknown
three-letter game codes are refused.

Before correction, the expanded contract-wiring file returned **28 failed,
50 passed**. After correction, the NHL domain suite plus factory NHL settlers,
factory settlers, and sports prediction-contract tests returned **920 passed,
1 existing event-loop deprecation warning in 6.04s**. Ruff check/format and
`git diff --check` passed. The full broad command above was rerun after the
follow-up: **2,638 passed, 2 existing MLB deprecation warnings in 20.60s**.
These are source/fixture results, not evidence of deployment or new live
settlement rows.
