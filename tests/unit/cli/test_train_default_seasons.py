"""Regression test for the rolling-window default fix in `sibyl train`.

Pre-fix, the CLI shipped hardcoded defaults `seasons="2022,2023,2024"` and
`val_season=2025`. After Jan 1 2026, daily MLB/NHL retrains were producing
byte-identical artifacts because the holdout never advanced — the same
class of bug that froze the crypto trainer for 7+ days (commit 4ea0671f).
This test pins the dispatcher's None-resolution to the current calendar
year so a future calendar bump cannot silently re-introduce stale defaults.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import patch


def test_val_season_defaults_to_current_year(monkeypatch) -> None:
    """`val_season=None` is resolved to the current calendar year before
    the trainer ever sees it."""

    captured: dict[str, object] = {}

    def _fake_train_mlb(**kwargs):
        captured["val_season"] = kwargs.get("val_season")
        captured["seasons"] = kwargs.get("seasons")

    from sibyl.cli import training as t

    monkeypatch.setattr(t, "_train_mlb", _fake_train_mlb)

    t.train_impl(
        domain="mlb",
        seasons=None,
        val_season=None,
        output=None,
        data_dir="data/crypto",
        mlflow=False,
        experiment="x",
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
        horizon=252,
        ranker="lambdarank",
        preset="v8",
        expanding=False,
        causal=False,
        multi_horizon=False,
    )

    expected_year = datetime.now(UTC).year
    assert captured["val_season"] == expected_year
    seasons_str = captured["seasons"]
    assert isinstance(seasons_str, str)
    seasons = [int(s) for s in seasons_str.split(",")]
    # Last 5 calendar years, ending in current year.
    assert seasons == list(range(expected_year - 4, expected_year + 1))
    # Defends against the "stale calendar split" bug: current year MUST
    # be in the seasons list, otherwise val_mask is empty and the trainer
    # raises before producing a model.
    assert expected_year in seasons


def test_explicit_val_season_passes_through(monkeypatch) -> None:
    """Operator override (e.g. `--val-season 2024`) is honored verbatim."""

    captured: dict[str, object] = {}

    def _fake_train_nhl(**kwargs):
        captured["val_season"] = kwargs.get("val_season")
        captured["seasons"] = kwargs.get("seasons")

    from sibyl.cli import training as t

    monkeypatch.setattr(t, "_train_nhl", _fake_train_nhl)

    t.train_impl(
        domain="nhl",
        seasons="2021,2022,2023",
        val_season=2024,
        output=None,
        data_dir="data/crypto",
        mlflow=False,
        experiment="x",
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
        horizon=252,
        ranker="lambdarank",
        preset="v8",
        expanding=False,
        causal=False,
        multi_horizon=False,
    )

    assert captured["val_season"] == 2024
    assert captured["seasons"] == "2021,2022,2023"


def test_val_season_advances_when_clock_moves(monkeypatch) -> None:
    """Simulate a year boundary: same code, different `now()`, different
    val_season. This is the bug the test guards against — pre-fix, calling
    train without args produced the same 2025 split forever."""

    from sibyl.cli import training as t

    seen: list[int | None] = []

    def _fake_train_mlb(**kwargs):
        seen.append(kwargs.get("val_season"))

    monkeypatch.setattr(t, "_train_mlb", _fake_train_mlb)

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2027, 6, 15, tzinfo=tz)

    common_kwargs = dict(
        domain="mlb",
        seasons=None,
        val_season=None,
        output=None,
        data_dir="data/crypto",
        mlflow=False,
        experiment="x",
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
        horizon=252,
        ranker="lambdarank",
        preset="v8",
        expanding=False,
        causal=False,
        multi_horizon=False,
    )

    with patch("datetime.datetime", _FrozenDatetime):
        t.train_impl(**common_kwargs)

    assert seen == [2027]
