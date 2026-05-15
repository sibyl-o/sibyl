# 04 — Model training

Per-domain trainer + registry status. Ground truth = `models/registry.json` (98 entries) snapshot in `snapshots/registry_snapshot.json`.

## Registry summary

| Status | Count | CLAUDE.md says |
|---|---|---|
| `production` | 6 | 6 ✓ |
| `shadow_production` | 1 | 1 ✓ |
| `candidate` | 4 | 3 (off by 1) |
| `experimental` | 37 | 35 (off by 2) |
| `deprecated` | 50 | 48 (off by 2) |
| **Total** | **98** | "93 total registry" (off by 5) |

Drift is small. Worth a `scripts/sync_stats.py` to keep CLAUDE.md authoritative.

## Production models (6)

| Model | Domain | Trained | Features | Source |
|---|---|---|---|---|
| `crypto_v16b` | crypto | 2026-05-10 18:44 UTC | 53 | `domains/crypto/trainer.py:CryptoModelTrainer` |
| `equities_v7` | equities | 2026-04-12 15:51 UTC (**frozen**) | 97 | `domains/equities/trainer.py:EquitiesModelTrainer` (LightGBM LambdaRank, 252d) |
| `mlb_v1` | mlb | 2026-05-10 18:44 UTC | 53 | `domains/mlb/trainer.py:MLBModelTrainer` |
| `nfl_v3` | nfl | 2026-05-10 18:44 UTC | 418 | `domains/nfl/trainer.py:NFLModelTrainer` |
| `nhl_v1` | nhl | 2026-05-10 18:44 UTC | 54 | `domains/nhl/trainer.py:NHLModelTrainer` |
| `weather_v2` | weather | 2026-05-10 18:44 UTC | 34 | `domains/weather/trainer.py` + `bias_trainer.py` |

**🚩 Doc-vs-registry drift (BLOCK_DEPLOY).** CLAUDE.md "Production models (6)" lists `Economics Bayesian v3 (15 ft, Rhat 1.004)` as one of the 6 — but **all 3 economics_bayesian_v{1,2,3} entries are `status=deprecated` in `models/registry.json`**:

```python
>>> {k: m['status'] for k, m in registry.items() if m['domain'] == 'economics'}
{'economics_bayesian_v1': 'deprecated',
 'economics_bayesian_v2': 'deprecated',
 'economics_bayesian_v3': 'deprecated'}
```

Yet `deploy/systemd-user/sibyl-paper-economics.service` IS running (`Restart=always`, ExecStart `sibyl run --paper --config configs/paper_economics.toml --domain economics --yes`). One of three explanations:

1. **JSON registry stale; PG registry has v3 as production.** `SIBYL_REGISTRY_BACKEND=pg` on gmk overrides the JSON. Audit needs `psql sibyl -c "SELECT model_id, status FROM model_registry WHERE domain='economics'"` to confirm.
2. **Paper trader runs without a loaded model.** `EconomicsPredictionModel` is rule-based + Bayesian; if no Stan posterior loads it falls back to rule-based scoring. Functional but silently degraded.
3. **Operator manually promoted v3 in PG and didn't sync JSON.** Migration `migrate_json_to_pg.py` covers initial backfill but no live sync.

**Phase B item #11**: write a `scripts/check_registry_consistency.py` that diffs PG vs JSON when `SIBYL_REGISTRY_BACKEND=pg`. Add to `auditing/checks/models.py`.

## Shadow (1)

| Model | Domain | Trained | Features | Soak start |
|---|---|---|---|---|
| `equities_v8c` | equities | 2026-04-13 23:13 UTC | 102 | 2026-04-23 (per CLAUDE.md) |

`equities-v8c-soak.timer` + `equities-v8c-canary.timer` run the 4-week shadow validation. Per CLAUDE.md: IC=0.112 vs v7's IC=0.139. As of audit anchor (2026-05-15), the soak is 22 days in — within the 28-day requirement.

## Candidate (4)

Per registry: 4 equities candidates. CLAUDE.md says 3 (`v9_20260428`, `v9_20260430`). Operator manually marks candidate via `sibyl model promote --to candidate <id>`. The +1 drift is likely `v9_20260510_fmpfix` (auto-promoted on IC-ratio≥1.05 gate, 2026-05-10 mac sprint).

## Trainer wiring per domain

| Domain | Trainer module | Entry function | Train data source | Output |
|---|---|---|---|---|
| equities | `domains/equities/trainer.py:EquitiesModelTrainer.train` | `train(start_date, end_date)` | `data/equities/{prices,fundamentals,...}` via `EquityDataStore` | `models/equities_v{N}/` |
| crypto | `domains/crypto/trainer.py:CryptoModelTrainer.train` | `train(assets, val_year)` | `data/crypto/{asset}/{interval}.parquet` via `CryptoDataStore` | `models/crypto_v{N}/` |
| weather | `domains/weather/trainer.py:WeatherModelTrainer.train` | `train(observations)` | NWS observations parquet | `models/weather_v{N}/` (xgb_model.json + venn_abers.json + beta_cal.json + bias_corrections.json) |
| economics | R/Stan via `domains/economics/bayesian/train_economics_v3.R` + `export_posterior_v3.R` | invoked by `supervisor.retrainer._TRAIN_COMMANDS` | FRED series via `MacroDataProvider` | `models/economics_bayesian_v{N}/{indicator}/posterior.json` |
| nfl | `domains/nfl/trainer.py:NFLModelTrainer.train` | `train(seasons, val_season)` | PG `games` / `plays` / etc | `models/nfl_v{N}/` |
| mlb | `domains/mlb/trainer.py:MLBModelTrainer.train` | `train(seasons, val_season)` | PG `mlb_games` + Statcast parquet | `models/mlb_v{N}/` |
| nhl | `domains/nhl/trainer.py:NHLModelTrainer.train` | `train(seasons, val_season)` | PG `nhl_games` + `nhl_standings` | `models/nhl_v{N}/` |

## Retrain triggers

```mermaid
flowchart LR
  T[sibyl-autopilot-retrain.timer<br/>Sun 02:00 UTC] --> AC[sibyl autopilot retrain --all]
  AC --> RL[autopilot/retrain_loop.run_once<br/>per-domain]
  RL --> TC{_TRAIN_COMMANDS<br/>per domain}
  TC -->|equities| ET[sibyl train equities]
  TC -->|crypto| CT[sibyl train crypto --consensus]
  TC -->|nfl| NT[sibyl train nfl]
  TC -->|mlb| MT[sibyl train mlb]
  TC -->|nhl| HT[sibyl train nhl]
  TC -->|weather| WT[sibyl train weather]
  TC -->|economics| RT[sibyl train economics<br/>via Stan]
  RL --> WF[walk-forward backtest<br/>vs current production]
  WF --> PG[promotion_gate]
  PG -->|pass| SP[register shadow_production]
  PG -->|fail| REJ[rejected]

  CT2[sibyl-autopilot-canary.timer<br/>daily] --> CC[shadow → production<br/>if ≥ min_shadow_weeks + canary win]
```

**Source.** `src/sibyl/autopilot/retrain_loop.py:1-200`. `_TRAIN_COMMANDS` import from `supervisor.retrainer` with fallback dict (lines 38-50).

**Per-domain retrain CLI** (entry points). Each maps to a Typer command in `src/sibyl/cli/training.py`:
- `sibyl train equities` → `EquitiesModelTrainer`
- `sibyl train crypto --consensus` → `CryptoModelTrainer` (consensus = no calibration-only mode)
- `sibyl train nfl` / `mlb` / `nhl` / `weather` / `economics` → per-domain trainer

## Feature autopilot (online feature governance)

`src/sibyl/learning/feature_promotion.py` + `online_feature_selection.py` track per-feature importance via ADWIN drift on settlement events. **Informational only** — logs candidates for retirement; doesn't auto-apply (per CLAUDE.md "Online learning loop").

Companion timer: `sibyl-feature-autopilot.timer` (system) — runs daily NaN sweeps + promotion proposals. Output: `data/feature_autopilot_state.json`.

## Findings

| # | Severity | Finding | Where |
|---|---|---|---|
| T1 | BLOCK_DEPLOY | Economics: all 3 `economics_bayesian_v{1,2,3}` are `deprecated` in JSON registry; paper-economics service IS running (`Restart=always`). PG registry on gmk may have v3 as production; if not, paper-economics has no current model and silently runs rule-based fallback. | `models/registry.json`, `deploy/systemd-user/sibyl-paper-economics.service`, `domains/economics/model.py:EconomicsPredictionModel` |
| T2 | WARN | Registry stat drift: `CLAUDE.md` says 93 total / 3 candidate / 35 exp / 48 dep; actual 98 / 4 / 37 / 50. Off by ≤5. Add `scripts/sync_stats.py`. | `CLAUDE.md` "Stats" line |
| T3 | INFO | Most domains retrained on 2026-05-10 18:44 UTC — that's the autopilot's last successful Sunday run. Next run: 2026-05-17 (this Sunday). | registry `trained_at` |
| T4 | INFO | `equities_v7` is frozen since 2026-04-12 per ADR-002 §6 / CLAUDE.md "v7 = canonical production. Frozen." | `models/equities_v7/metadata.json` |
| T5 | INFO | `equities_v8c` shadow soak ends ~2026-05-21 (28d from start 2026-04-23). Operator decision point: graduate to production or extend / reject based on the 6-metric gate (IC, IR, hit, corr-vs-v7, DSR, PBO). | `deploy/systemd/sibyl-equities-v8c-soak.timer` |
| T6 | INFO | `_TRAIN_COMMANDS` lives in two places: `supervisor/retrainer.py` (primary) and a fallback dict in `autopilot/retrain_loop.py:42-50`. Keep them in sync — the autopilot comment makes the contract explicit. | `autopilot/retrain_loop.py:38-50` |
