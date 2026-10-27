# Game Outcome v2: do not deploy

Recorded 2026-10-25. These five files are nfl-analytics' frozen Game Outcome v2, committed
here in `4fa71bef` (2026-02-13). They are byte-identical to nfl-analytics
`models/production/game_outcome_v2` (sha256 compared on 2026-10-25, 5 of 5 equal):

| File | sha256 |
|---|---|
| `feature_names.json` | `50dfdc7ca72249a85ccaccd31077e0863a6cdc335ba96fc9e24fa5d54f5e7e65` |
| `metadata.json` | `10cd2722ffd9fa262c13902b63a707a7ffb096e1538adb78dab92f992a3eb96d` |
| `spread_model.json` | `50e914edd67576bfac5dbd7345d6b951490d02dd53fc0d0faaeead61a01df4ca` |
| `total_model.json` | `42822f95b633754a54f70f58eeaae812744e48948cde170da027fbd88371ef13` |
| `win_prob_model.json` | `fd7c5ff8c5ad2975eeb29f53cc56486a446cf67acc5b930eb268e68e40b00654` |

This note describes those bytes. `sibyl train nfl` without `--output` writes its models into
this directory (`cli/training.py`), so if the hashes no longer match, the note is about a model
that is gone. Delete it then, or rewrite it for the new one.

## Why not

On the 2025 season it has no edge over the closing line. It is worse than the line on
every measure, and its winner-picking is worse than taking the favorite. The figures below
were measured on `tests/fixtures/nfl_spread_convention/v2_2025_predictions.csv`, which holds
its 285 stored 2025 predictions with nflverse lines and scores. Every row is pinned by a test
in `tests/unit/domains/nfl/test_spread_convention.py` (`TestV2Season2025`; the ATS record also
through the backtest in `test_backtest.py`), and every row matches nfl-analytics' committed
grade of the same predictions (`docs/investigations/2026-10-final-evaluation/results/game_outcome_v2_2025.md`).

| Measure (2025, all 285 games) | v2 | Closing market |
|---|---|---|
| Home-margin MAE | 11.05 | 9.67 (the line) |
| Against the spread (nflverse rule) | 139-145-1, 48.9% | breakeven at -110 is 52.4% |
| Straight-up winners, 284 games with no tie | 162, 57.0% (P(home win) > 0.5) | 187, 65.8% (the closing favorite, by line or by de-vigged moneyline) |
| Win-probability log-loss, 284 games with no tie | 0.687 | 0.607 (moneyline, proportional de-vig) |

On the regular season alone, which is the set Sibyl's backtest grades, it went 131-140-1
against the spread (48.3%). Sibyl's backtest as it was before 2026-10-25 grades the same
predictions 73.9%, because it added the nflverse line instead of subtracting it
(`spread_convention.py`). Every ATS, edge or Kelly figure it computed before then is wrong.

Known defects:

- Its largest inputs are market lines. By total gain, `lm_consensus_spread` and
  `lm_opening_consensus` rank first and second in the spread booster (8.0% and 3.4%) and in
  the win booster (4.8% each). nfl-analytics found those snapshots mistimed and absent for
  2025 and 2026; that finding was not re-checked here. Sibyl's own market extractor dropped
  closing-derived consensus as leakage (`features/market_features.py`).
- 38 of its 382 inputs are `sem_*` news features. Sibyl computes them as of the wall clock,
  not as of the game's kickoff (`features/semantic_features.py` filters `published_at < NOW()`
  and decays from now). The news table they read was also stamped with present-day articles
  under past weeks; since 2026-10-25 `ingestion/ingest_news.py` files no article under a week
  it postdates, but an article can still postdate a team's own earlier kickoff in that week
  (TODOS NFL-NEWS-2).
- It was early-stopped on its validation season. `metadata.json` lists `training_seasons`
  2022-2024, but 2024 was the early-stopping set. Each booster holds best_iteration + 51 trees
  (88, 108 and 89 at 37, 57 and 38), and the "validation" `spread_mae` 10.4499 is the spread
  booster's own early-stopping `best_score`. The validation metrics in `metadata.json` are
  therefore not out-of-sample.

## Where this is enforced, and where it is not

- `deploy/config.prod.toml` keeps `[domains.nfl] enabled = false`, with this reason. Its
  `model_dir`, `/opt/sibyl/shared/models/game_outcome_v2`, is a third directory:
  `deploy/bootstrap.sh` only creates it, and what gmk holds there is unverified.
- **On gmk, the weekly retrain is written under this model's name.**
  `deploy/systemd/sibyl-train.service` runs
  `sibyl train nfl --output /home/sibyl/sibyl/models/game_outcome_v2` every Tuesday at 04:00
  ET (`sibyl-train.timer`, enabled by `deploy/bootstrap.sh:214`), and
  `cli/training.py::_auto_register_model` registers the result as model_id `game_outcome_v2`,
  keeping any status the row already has and repointing its path. So that gitignored
  directory (`.gitignore`, "the game_outcome_v2 strategy-fallback model dir") is meant to
  hold a weekly retrain, not these frozen bytes. What it holds now, whether the timer is
  enabled and what the registry row says are [UNVERIFIED]: gmk was not read, and the
  2026-06-09 audits found that the unit failed every offseason week and had never written
  the directory (`docs/audits/flywheel_audit_2026-06-09.txt`; the fixes are in
  `deploy/SYSTEM_UNITS_TRIAGE.md`). Comparing that directory's sha256 with the table above
  tells whether it holds these bytes (TODOS NFL-TRAIN-1).
- Nothing in code refuses these files. `NFLPredictionModel` loads them as its default
  `model_dir` (`model.py::_default_model_dir`), and the registry scanner would register a copy
  if it found one. This note, `docs/MODULE_NOTES.md` (NFL row) and `models/README.md` are the
  record.
- Do not enable NFL on this model. Do not promote or deploy a copy of it before a
  re-evaluation against the closing line, graded with `spread_convention.py`, on games it
  never saw.
