"""Unit tests for the --horizons CLI flag (multi-horizon equities training).

Verifies that `sibyl train equities --horizons 21,42,63,84,175,252` parses
the comma list, propagates a tuple into `_train_equities`, and routes the
sorted unique set to `EquitiesTrainerConfig.multi_horizon_set` so the
trainer's sibling-training loop trains exactly those horizons.

We don't run the actual trainer (that would need real price data + model
fitting) — instead we monkeypatch `_train_equities` to capture the args
the CLI hands it.
"""

from __future__ import annotations

import pytest


def test_horizons_flag_parses_and_dispatches(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    def _fake_train_equities(**kwargs):
        captured.update(kwargs)

    # Patch the symbol used inside training.train_impl. The CLI flag
    # threads through to _train_equities — the name we capture.
    from sibyl.cli import training as t_mod

    monkeypatch.setattr(t_mod, "_train_equities", _fake_train_equities)

    # Drive the implementation directly — same surface the top-level
    # `sibyl train equities --horizons ...` exercises.
    t_mod.train_impl(
        domain="equities",
        seasons=None,
        val_season=None,
        output=None,
        data_dir="data/equities",
        mlflow=False,
        experiment="test",
        tune=False,
        include_fg=False,
        use_boruta=False,
        use_rfe_stability=False,
        denoise=False,
        compute_pbo=False,
        use_target_perm=False,
        use_frac_diff=False,
        regime_moe=False,
        regime_conformal=False,
        sample_uniqueness=False,
        cusum_features=False,
        tail_augment=False,
        use_tft=False,
        use_chronos=False,
        use_neural_regime=False,
        use_itransformer=False,
        use_patch_tst=False,
        use_mamba=False,
        use_kan=False,
        use_diffusion=False,
        use_transformer_xl=False,
        use_fincast=False,
        use_gnn=False,
        use_wavenet=False,
        use_neural_stacker=False,
        use_pretrain=False,
        pretrain_only=False,
        target_mode="outcome",
        nan_filter=False,
        use_consensus=False,
        v6=False,
        universe_file=None,
        feature_allowlist_file=None,
        bayesian=False,
        bayesian_test=False,
        horizon=21,
        ranker="xgboost",
        preset="",
        expanding=False,
        causal=False,
        multi_horizon=False,
        horizons="21,42,63,84,175,252",
    )

    # The CLI normalizes input to a sorted unique tuple of ints.
    assert captured["multi_horizon"] is True
    assert captured["multi_horizon_set"] == (21, 42, 63, 84, 175, 252)


def test_horizons_flag_dedupes_and_sorts(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    def _fake_train_equities(**kwargs):
        captured.update(kwargs)

    from sibyl.cli import training as t_mod

    monkeypatch.setattr(t_mod, "_train_equities", _fake_train_equities)

    t_mod.train_impl(
        domain="equities",
        seasons=None,
        val_season=None,
        output=None,
        data_dir="data/equities",
        mlflow=False,
        experiment="test",
        tune=False,
        include_fg=False,
        use_boruta=False,
        use_rfe_stability=False,
        denoise=False,
        compute_pbo=False,
        use_target_perm=False,
        use_frac_diff=False,
        regime_moe=False,
        regime_conformal=False,
        sample_uniqueness=False,
        cusum_features=False,
        tail_augment=False,
        use_tft=False,
        use_chronos=False,
        use_neural_regime=False,
        use_itransformer=False,
        use_patch_tst=False,
        use_mamba=False,
        use_kan=False,
        use_diffusion=False,
        use_transformer_xl=False,
        use_fincast=False,
        use_gnn=False,
        use_wavenet=False,
        use_neural_stacker=False,
        use_pretrain=False,
        pretrain_only=False,
        target_mode="outcome",
        nan_filter=False,
        use_consensus=False,
        v6=False,
        universe_file=None,
        feature_allowlist_file=None,
        bayesian=False,
        bayesian_test=False,
        horizon=21,
        ranker="xgboost",
        preset="",
        expanding=False,
        causal=False,
        multi_horizon=False,
        horizons="252,21,63,21",  # out of order + duplicate
    )

    assert captured["multi_horizon_set"] == (21, 63, 252)
