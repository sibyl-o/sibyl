# Equities gate-bar re-measure fixtures (PR #2559)

`vy3_metadata_20261014.json` is a key-subset of the real `metadata.json` of the
`equities_v7_vy3` challenger (the val_years=3 run of 2026-10-12, the recipe the re-measure
pre-registers). It was read on gmk (production, read-only) at 2026-10-14T20:34:17Z with
`ssh gmk 'cat /home/sibyl/sibyl/models/challengers/equities_v7_vy3/metadata.json'`.

- The source file was 1,705 bytes, sha256
  `8adf76e0272acfce50a59ad179db7c499de8673c26734b16a385db779cec85fb`.
- Kept, with values unchanged: every key `read_draw` in
  `scripts/remeasure_equities_gate_bar.py` reads (`build_sha`, `random_state`, `val_years`,
  `lgbm_deterministic`, `injected_adopted_features`, `best_iteration`, `n_features`,
  `metrics.rank_ic`, `metrics.rank_ic_ir`, `metrics.basis`), plus some context (`domain`, `mode`,
  `target`, `model_type`, `target_horizon_days`, `train_years`, `test_months`,
  `n_estimators`, `use_boruta`, `use_early_stopping`, `trained_at`, `metrics.n_periods` and
  the two `metrics.artifact_*_basis` stamps).
- Dropped: `n_features_original`, `n_features_pruned`, `sample_frequency_days`,
  `sector_neutral`, `vol_adjust`, `nan_threshold`, `xgb_params`, `regime_weight_alpha`,
  `training_time_seconds`, `meta_feature_columns`, `boruta`, and the other `metrics` fields.
- The kept file's sha256 is `078f01b1fe74fdd926dde255606eb1d138253bb3b55e3421a8a083b5dbc877c9`.

The fixture shows two things. vy3 was trained with `lgbm_deterministic: false` and
`build_sha: null`, so `read_draw` must call it INVALID as a draw. The same bytes, with only
the two run pins a re-measure draw sets changed, must read as OK with vy3's own metrics.
