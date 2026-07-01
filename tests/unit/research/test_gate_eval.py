"""Fold orchestration for the equities backtest gate (ADR-021 flywheel).

Pins the load-bearing wiring — fold-embargoed train (E0), challenger AND frozen
incumbent scored on the SAME fold (LEAK #2), Δ-IC = challenger − incumbent, fail-closed
folds dropped — with the slow train/score seams mocked. The stats verdict itself is
tested in test_backtest_gate.py; the real-data path is an integration test.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from sibyl.research import gate_eval


def test_evaluate_fold_embargoes_and_scores_both(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    spec = SimpleNamespace(name="gcand", feature_additions=["altman_z_score"])
    trained: dict = {}

    def _train(*, spec, parent_model_dir, output_dir, data_dir, data_end_date, **k):
        trained["data_end_date"] = data_end_date
        trained["parent"] = parent_model_dir
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        (Path(output_dir) / "feature_names.json").write_text("[]")

    scored: list = []

    def _score(*, challenger_name, model_dir, as_of, horizon_days, data_dir):
        scored.append((challenger_name, model_dir))
        ic = 0.12 if challenger_name == "gcand" else 0.08  # challenger beats incumbent
        return SimpleNamespace(ic=ic, n_observations=400)

    out = gate_eval.evaluate_fold(spec, fold_as_of="2024-06-03", _train_fn=_train, _score_fn=_score)
    # E0 embargo: the fold variant is trained ONLY on data up to the fold date
    assert trained["data_end_date"] == "2024-06-03"
    assert trained["parent"] == "models/equities_v7"  # parent = the frozen incumbent
    # LEAK #2: BOTH the challenger variant AND the frozen incumbent scored on this fold
    assert ("gcand", "models/_gate/gcand@2024-06-03") in scored
    assert ("equities_v7", "models/equities_v7") in scored
    assert out.delta_ic == pytest.approx(0.04)  # 0.12 - 0.08


def test_evaluate_fold_uses_cache_when_variant_exists(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    variant = tmp_path / "models/_gate/gcand@2024-06-03"
    variant.mkdir(parents=True)
    (variant / "feature_names.json").write_text("[]")  # pre-existing @fold variant
    spec = SimpleNamespace(name="gcand", feature_additions=["x"])

    def _boom_train(**k):
        raise AssertionError("must not retrain a cached @fold variant")

    def _score(*, challenger_name, model_dir, as_of, horizon_days, data_dir):
        return SimpleNamespace(ic=0.1 if challenger_name == "gcand" else 0.05, n_observations=300)

    out = gate_eval.evaluate_fold(
        spec, fold_as_of="2024-06-03", _train_fn=_boom_train, _score_fn=_score
    )
    assert out.delta_ic == pytest.approx(0.05)


def test_evaluate_fold_failclosed_on_train_error(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    spec = SimpleNamespace(name="boom", feature_additions=["x"])

    def _train(**k):
        raise RuntimeError("train boom")

    def _score(**k):
        raise AssertionError("scoring should not be reached after a train error")

    out = gate_eval.evaluate_fold(spec, fold_as_of="2024-06-03", _train_fn=_train, _score_fn=_score)
    assert out.delta_ic is None  # fold DROPPED, never scored as the parent baseline
    assert "fold_error" in out.note


def test_gate_promotes_a_strong_consistent_challenger():
    spec = SimpleNamespace(name="strong", feature_additions=["x"])

    def _fold(spec, *, fold_as_of, **k):  # every fold beats the incumbent by ~0.05
        return gate_eval.FoldOutcome(fold_as_of, 0.13, 0.08, 0.05, 400)

    report = gate_eval.evaluate_challenger_gate(
        spec, as_of_end="2026-07-01", n_folds=6, step_days=63, _fold_fn=_fold
    )
    assert report.verdict.n_folds == 6
    assert report.promote_to_shadow is True
    assert report.to_dict()["ci_low"] > 0.02


def test_gate_holds_a_challenger_that_only_ties():
    spec = SimpleNamespace(name="null", feature_additions=["x"])

    def _fold(spec, *, fold_as_of, **k):  # ties the incumbent (Δ ≈ 0)
        return gate_eval.FoldOutcome(fold_as_of, 0.08, 0.08, 0.0, 400)

    report = gate_eval.evaluate_challenger_gate(
        spec, as_of_end="2026-07-01", n_folds=6, step_days=63, _fold_fn=_fold
    )
    assert report.promote_to_shadow is False


def test_gate_fails_closed_when_most_folds_error():
    spec = SimpleNamespace(name="sparse", feature_additions=["x"])

    def _fold(spec, *, fold_as_of, **k):  # only the newest folds have data (short history)
        good = fold_as_of >= "2025-05-01"  # leaves < min_folds(4) valid folds
        return gate_eval.FoldOutcome(
            fold_as_of,
            0.1 if good else None,
            0.05 if good else None,
            0.05 if good else None,
            400 if good else 0,
        )

    report = gate_eval.evaluate_challenger_gate(
        spec, as_of_end="2026-07-01", n_folds=6, step_days=63, min_folds=4, _fold_fn=_fold
    )
    assert report.promote_to_shadow is False  # < min_folds valid → fail-closed
    assert "insufficient_folds" in report.verdict.reason
