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
    # In-season: the data-max lookup resolves to the current year, so the
    # default tracks the calendar (the normal production path). The offseason /
    # transient-None *degraded* fallback for seasonal domains is covered
    # separately (test_clamp_val_season_pure + the transient-None test below).
    monkeypatch.setattr(t, "_resolve_max_completed_season", lambda _domain: datetime.now(UTC).year)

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
    monkeypatch.setattr(t, "_resolve_max_completed_season", lambda _domain: None)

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
    # Data current at the frozen clock → the default tracks the calendar via the
    # data-max path (the in-season production behavior this test pins).
    monkeypatch.setattr(t, "_resolve_max_completed_season", lambda _domain: 2027)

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


# ── 2026-06-05 NFL-offseason clamp ──────────────────────────────────────────


def test_clamp_val_season_pure() -> None:
    """The pure resolver: explicit passes through; default clamps to the data
    max; the unknown-max fallback depends on whether the domain is seasonal."""
    from sibyl.cli.training import _clamp_val_season

    # Explicit operator override always wins, even past the data max.
    assert _clamp_val_season(2030, 2026, 2025) == 2030
    # Default in the NFL offseason: calendar year 2026, data only to 2025.
    assert _clamp_val_season(None, 2026, 2025) == 2025
    # Default when data is current: no clamping.
    assert _clamp_val_season(None, 2026, 2026) == 2026
    # Data max unknown for a NON-seasonal domain (non-sports / DB down): keep
    # the calendar year — its split is not anchored to a sports season.
    assert _clamp_val_season(None, 2026, None) == 2026
    assert _clamp_val_season(None, 2026, None, seasonal=False) == 2026
    # Data max unknown for a SEASONAL domain (a transient lookup failure during
    # the offseason): step back one season rather than return the empty calendar
    # year. This is the OPS_TICKET #1743/#1762 sibyl-train.service regression —
    # now_year=2026 would empty the validation split (exit 1); now_year-1=2025
    # keeps it non-empty because the prior season always has completed games.
    assert _clamp_val_season(None, 2026, None, seasonal=True) == 2025
    # A known data max still clamps normally for seasonal domains, and an
    # explicit override still wins regardless of the seasonal flag.
    assert _clamp_val_season(None, 2026, 2025, seasonal=True) == 2025
    assert _clamp_val_season(2030, 2026, None, seasonal=True) == 2030


def test_resolve_max_completed_season_unsupported_domain() -> None:
    """Non-sports domains short-circuit to None without touching the DB."""
    from sibyl.cli.training import _resolve_max_completed_season

    assert _resolve_max_completed_season("crypto") is None
    assert _resolve_max_completed_season("equities") is None


def test_sports_domains_are_seasonal_for_offseason_clamp() -> None:
    """NFL/MLB/NHL must be flagged seasonal so the offseason val_season clamp
    steps back a season for them.

    The clamp only applies the offseason step-back to domains the dispatcher
    flags seasonal — `seasonal=domain in _COMPLETED_SEASON_QUERY` in
    `train_impl`. NFL is the unit that actually recurs (OPS #1743/#1762/#1791:
    `sibyl-train.service` = `sibyl train nfl`), yet its training path is inline
    in `train_impl` (no mockable `_train_nfl`), so the other regression tests
    here exercise the shared clamp via the MLB/NHL seam and the pure resolver.
    None of them fail if a refactor drops a domain from `_COMPLETED_SEASON_QUERY`
    — which would silently revert that domain to `seasonal=False`, i.e. back to
    the empty-calendar-year fallback that emptied the validation split and
    crashed the retrain (`ValueError: Validation set is empty` → exit 1). Pin the
    membership so that regression is caught here instead of on a 04:00 Tuesday.
    """
    from sibyl.cli.training import _COMPLETED_SEASON_QUERY

    assert {"nfl", "mlb", "nhl"} <= set(_COMPLETED_SEASON_QUERY)


def test_offseason_clamps_val_season_and_window(monkeypatch) -> None:
    """The regression (driven via the MLB path since the clamp lives in shared
    train_impl code): an offseason calendar year 2026 with data only to 2025
    must clamp val_season to 2025 and anchor the rolling window to it, so the
    temporal-validation split is non-empty instead of raising. This is the
    exact mechanism behind the NFL weekly-retrain failure."""
    from sibyl.cli import training as t

    captured: dict[str, object] = {}

    def _fake_train_mlb(**kwargs):
        captured["val_season"] = kwargs.get("val_season")
        captured["seasons"] = kwargs.get("seasons")

    monkeypatch.setattr(t, "_train_mlb", _fake_train_mlb)
    # Data only complete through 2025 (the offseason gap the NFL retrain hit).
    monkeypatch.setattr(t, "_resolve_max_completed_season", lambda _domain: 2025)

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 6, 5, tzinfo=tz)

    with patch("datetime.datetime", _FrozenDatetime):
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

    assert captured["val_season"] == 2025
    seasons = [int(s) for s in str(captured["seasons"]).split(",")]
    assert seasons == [2021, 2022, 2023, 2024, 2025]
    # The holdout season must be in the training-data window, else the split
    # is empty and the trainer raises (the exact offseason failure).
    assert 2025 in seasons


def test_offseason_transient_lookup_failure_clamps_seasonal(monkeypatch) -> None:
    """OPS_TICKET #1743/#1762 regression — sibyl-train.service (NFL weekly
    retrain) failed exit-1 in the offseason because the best-effort max-season
    lookup returned ``None`` (a transient DB blip / pool contention at the 04:00
    retrain window, distinct from the trainer's own later data load which
    succeeded) and the clamp then fell back to the calendar year — which during
    the offseason has no completed games, emptying the temporal-validation split
    (``ValueError: Validation set is empty``). A *seasonal* domain must step back
    one season on that fallback so the split stays non-empty. Driven via the MLB
    path since the clamp lives in shared train_impl code; the mechanism is
    identical for the NFL retrain that actually failed.
    """
    from sibyl.cli import training as t

    captured: dict[str, object] = {}

    def _fake_train_mlb(**kwargs):
        captured["val_season"] = kwargs.get("val_season")
        captured["seasons"] = kwargs.get("seasons")

    monkeypatch.setattr(t, "_train_mlb", _fake_train_mlb)
    # The transient failure mode: the data-max lookup returns None mid-offseason
    # even though completed data through the prior season exists.
    monkeypatch.setattr(t, "_resolve_max_completed_season", lambda _domain: None)

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 6, 14, tzinfo=tz)

    with patch("datetime.datetime", _FrozenDatetime):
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

    # Must NOT be 2026 — the empty-split calendar year that crashed the retrain.
    assert captured["val_season"] == 2025
    seasons = [int(s) for s in str(captured["seasons"]).split(",")]
    assert seasons == [2021, 2022, 2023, 2024, 2025]
    # The offseason calendar year (no completed games) must stay out of the
    # window so the holdout split is non-empty.
    assert 2026 not in seasons
