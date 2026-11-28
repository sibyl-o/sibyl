"""`sibyl train bayesian` trains every domain's Bayesian expert (roadmap B0).

Before this, economics was the only Bayesian-only path and there was no
all-domain orchestrator. The `domain` argument doubles as the all-domains
selector; failures are aggregated (no early abort) and surfaced as exit 1.
"""

from __future__ import annotations

import pytest
import typer


def test_train_all_bayesian_iterates_every_domain(monkeypatch) -> None:
    from sibyl.cli import training as t

    called: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        t, "_train_bayesian", lambda dom, test_mode=False: called.append((dom, test_mode))
    )

    t._train_all_bayesian(test_mode=True)

    assert [d for d, _ in called] == list(t._BAYESIAN_SCRIPTS)
    assert all(tm is True for _, tm in called)


def test_train_all_bayesian_aggregates_failures(monkeypatch) -> None:
    from sibyl.cli import training as t

    attempted: list[str] = []

    def _fake(dom, test_mode=False):
        attempted.append(dom)
        if dom == "nfl":
            raise typer.Exit(1)  # one domain fails

    monkeypatch.setattr(t, "_train_bayesian", _fake)

    with pytest.raises(typer.Exit) as exc:
        t._train_all_bayesian(test_mode=False)

    assert exc.value.exit_code == 1
    # Every domain is attempted despite the nfl failure (batch does not abort early).
    assert attempted == list(t._BAYESIAN_SCRIPTS)


def test_an_out_of_season_domain_is_a_skip_not_a_failure(monkeypatch, capsys) -> None:
    """The seasonality gate exits EXIT_OUT_OF_SEASON (75) for an off-season sports domain:
    the batch skips it and still exits 0; a real failure beside it still exits 1."""
    from sibyl.autopilot.season_gate import EXIT_OUT_OF_SEASON
    from sibyl.cli import training as t

    def _fake(dom, test_mode=False):
        if dom == "mlb":
            raise typer.Exit(EXIT_OUT_OF_SEASON)

    monkeypatch.setattr(t, "_train_bayesian", _fake)
    t._train_all_bayesian(test_mode=False)  # no raise
    assert "skipped out of season: mlb" in capsys.readouterr().out

    def _fake2(dom, test_mode=False):
        if dom == "mlb":
            raise typer.Exit(EXIT_OUT_OF_SEASON)
        if dom == "nfl":
            raise typer.Exit(1)

    monkeypatch.setattr(t, "_train_bayesian", _fake2)
    with pytest.raises(typer.Exit) as exc:
        t._train_all_bayesian(test_mode=False)
    assert exc.value.exit_code == 1


def test_train_impl_bayesian_domain_dispatches_to_all(monkeypatch) -> None:
    from sibyl.cli import training as t

    seen: dict[str, object] = {}
    monkeypatch.setattr(
        t, "_train_all_bayesian", lambda test_mode=False: seen.update(test_mode=test_mode)
    )
    # Guard: the all-bayesian path must short-circuit before any per-domain trainer.
    monkeypatch.setattr(
        t,
        "_train_crypto",
        lambda **_: pytest.fail("should not reach per-domain trainer for domain='bayesian'"),
    )

    t.train_impl(
        domain="bayesian",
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
        bayesian_test=True,
        horizon=252,
        ranker="lambdarank",
        preset="",
        expanding=False,
        causal=False,
        multi_horizon=False,
    )

    assert seen.get("test_mode") is True
