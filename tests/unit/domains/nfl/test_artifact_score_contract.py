"""Real fits must keep calibration and served NFL ensemble scores identical."""

from __future__ import annotations

import json
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
import xgboost as xgb

from sibyl.domains.nfl.model import NFLModelLoadError, NFLPredictionModel
from sibyl.domains.nfl.parser import NFLContractParser
from sibyl.domains.nfl.trainer import NFLModelTrainer
from sibyl.learning.beta_calibration import BetaCalibrator

from ..native_training_fixture import fixture_feature_batch


@pytest.fixture
def trained(tmp_path, monkeypatch):
    rng = np.random.default_rng(163)
    n = 120
    features = pd.DataFrame(rng.normal(size=(n, 5)), columns=[f"f{i}" for i in range(5)])
    labels = ((features.f0 + rng.normal(size=n)) > 0).astype(int)
    games = pd.DataFrame(
        {
            "game_id": features.index,
            "season": [2022] * 40 + [2023] * 40 + [2024] * 40,
            "week": list(range(1, 41)) * 3,
            "home_team": "KC",
            "away_team": "DEN",
            "home_score": np.where(labels, 27, 17),
            "away_score": 21,
        }
    )
    trainer = NFLModelTrainer(db=None, output_dir=tmp_path)
    monkeypatch.setattr(trainer, "_query_completed_games", lambda _: games)
    monkeypatch.setattr(
        trainer, "_extract_features_batch", fixture_feature_batch(trainer, "nfl", features)
    )
    trainer.train(
        [2022, 2023, 2024],
        2024,
        hyperparams={"n_estimators": 12, "max_depth": 2, "n_jobs": 1, "subsample": 0.65},
    )
    members = []
    for name in ["win_prob_model.json", *[f"win_prob_seed_{s}.json" for s in range(43, 47)]]:
        classifier = xgb.XGBClassifier()
        classifier.load_model(tmp_path / name)
        members.append(classifier)
    return tmp_path, features, members


def test_calibrators_fit_the_exact_saved_five_member_score(trained):
    path, features, members = trained
    calibration_rows = features.iloc[80:96]
    expected = np.mean([m.predict_proba(calibration_rows)[:, 1] for m in members], axis=0)
    saved = json.loads((path / "venn_abers.json").read_text())
    np.testing.assert_allclose(sorted(saved["scores"]), sorted(expected), atol=1e-7)
    manifest = json.loads((path / "sports_artifact.json").read_text())
    assert manifest["win_score"]["members"] == [
        "win_prob_model.json",
        "win_prob_seed_43.json",
        "win_prob_seed_44.json",
        "win_prob_seed_45.json",
        "win_prob_seed_46.json",
    ]


def test_fit_save_load_serve_uses_the_same_calibrated_score(trained):
    path, features, members = trained
    model = NFLPredictionModel(model_dir=str(path))
    model.load()
    # This score/calibration fixture supplies precomputed synthetic features.
    # It deliberately makes no verified-native serving claim.
    model._native_profile = None
    meta = NFLContractParser().parse("KXNFLGAME-24SEP08DENKC-KC")
    assert meta is not None
    beta = BetaCalibrator.load(path / "beta_cal.json")
    for idx in [80, 83, 87, 95]:
        row = features.iloc[[idx]]
        model._feature_extractor = SimpleNamespace(extract=lambda *a, **k: row.iloc[0].to_dict())
        expected = beta.transform(float(np.mean([m.predict_proba(row)[0, 1] for m in members])))
        expected = float(np.clip(expected, 0.01, 0.99))
        result = model.predict_full("KXNFLGAME-24SEP08DENKC-KC", meta, week=1)
        assert result["confidence"] > 0
        assert result["probability"] == pytest.approx(expected, abs=1e-7)


def test_legacy_calibrated_seed_ensemble_requires_explicit_refit(trained):
    path, _, _ = trained
    (path / "sports_artifact.json").unlink(missing_ok=True)
    with pytest.raises(NFLModelLoadError, match="score|contract|legacy"):
        NFLPredictionModel(model_dir=str(path)).load()


def test_manifest_refuses_changed_member_bytes(trained):
    path, _, _ = trained
    member = path / "win_prob_seed_43.json"
    member.write_text((path / "win_prob_model.json").read_text())
    with pytest.raises(NFLModelLoadError, match="digest|contract|artifact"):
        NFLPredictionModel(model_dir=str(path)).load()


def test_retraining_cannot_overwrite_historical_artifact_bytes(trained):
    path, _, _ = trained
    before = {file.name: file.read_bytes() for file in path.iterdir() if file.is_file()}
    with pytest.raises(FileExistsError, match="new|existing|artifact"):
        NFLModelTrainer(db=None, output_dir=path).train([2022, 2023, 2024], 2024)
    assert before == {file.name: file.read_bytes() for file in path.iterdir() if file.is_file()}


def test_resealed_feature_order_must_match_the_actual_saved_boosters(trained):
    from sibyl.domains.shared.sports_artifacts import write_sports_artifact

    path, features, _ = trained
    names = list(reversed(features.columns))
    (path / "feature_names.json").write_text(json.dumps(names))
    write_sports_artifact(
        path,
        domain="nfl",
        feature_names=names,
        adopted_features=[],
        win_members=["win_prob_model.json", *[f"win_prob_seed_{s}.json" for s in range(43, 47)]],
    )
    with pytest.raises(NFLModelLoadError, match="feature.*order|schema"):
        NFLPredictionModel(model_dir=str(path)).load()


def test_evaluation_evidence_excludes_calibration_and_uses_served_transform(trained):
    path, features, members = trained
    evidence = json.loads((path / "sports_validation.json").read_text())
    assert set(evidence["game_ids"]).isdisjoint(evidence["excluded_game_ids"])
    assert evidence["game_ids"] == [str(i) for i in range(96, 120)]
    beta = BetaCalibrator.load(path / "beta_cal.json")
    raw = np.mean(
        [m.predict_proba(features.iloc[96:120])[:, 1].astype(float) for m in members], axis=0
    )
    expected = np.clip([beta.transform(float(p)) for p in raw], 0.01, 0.99)
    np.testing.assert_allclose(evidence["probabilities"], expected)
    metadata = json.loads((path / "metadata.json").read_text())
    assert metadata["n_val"] == len(evidence["game_ids"])
    from sklearn.metrics import brier_score_loss

    assert metadata["metrics"]["win_brier"] == pytest.approx(
        brier_score_loss(evidence["labels"], expected)
    )
