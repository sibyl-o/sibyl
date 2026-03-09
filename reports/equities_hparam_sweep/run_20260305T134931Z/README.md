# Equities Hyperparameter Sweep
- Generated: 2026-03-05T13:49:31.749557+00:00
- Trials: 2
- Dry run: True
- Universe file: `configs/equities_universe_liquid_v1.txt`
- Feature allowlist: `configs/equities_feature_allowlist_v1.txt`
- sample_frequency_days: `5`
- target_winsor_pct: `0.01`
- Boruta: `disabled`

## Trials
```
[
  {
    "trial": 1,
    "max_depth": 4,
    "learning_rate": 0.03,
    "subsample": 0.7,
    "colsample_bytree": 0.7,
    "reg_alpha": 0.05,
    "reg_lambda": 1.0,
    "status": "dry_run"
  },
  {
    "trial": 2,
    "max_depth": 4,
    "learning_rate": 0.03,
    "subsample": 0.7,
    "colsample_bytree": 0.7,
    "reg_alpha": 0.05,
    "reg_lambda": 1.5,
    "status": "dry_run"
  }
]
```