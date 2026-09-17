"""Actual sports trainers/loaders reproduce frozen adopted formulas per game."""

from __future__ import annotations

import importlib
import json
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from sibyl.learning.feature_store import FeatureStore, FeatureStoreConfig

from .native_training_fixture import mock_native_extractor


@pytest.mark.parametrize(
    "domain,prefix,ticker",
    [
        ("nfl", "NFL", "KXNFLGAME-24SEP08DENKC-KC"),
        ("mlb", "MLB", "KXMLBGAME-24AUG151900BOSNYY-NYY"),
        ("nhl", "NHL", "KXNHLGAME-24OCT15BOSTOR-TOR"),
    ],
)
def test_real_train_save_load_serve_pins_adopted_formulas(
    tmp_path, monkeypatch, domain, prefix, ticker
):
    trainer_module = importlib.import_module(f"sibyl.domains.{domain}.trainer")
    model_module = importlib.import_module(f"sibyl.domains.{domain}.model")
    parser_module = importlib.import_module(f"sibyl.domains.{domain}.parser")
    rng = np.random.default_rng(501)
    base = pd.DataFrame(rng.normal(size=(120, 5)), columns=[f"f{i}" for i in range(5)])
    seasons = [2022] * 40 + [2023] * 40 + [2024] * 40
    weeks = list(range(1, 41)) * 3
    labels = (base.f0 * base.f1 > 0).astype(int)
    games = pd.DataFrame(
        {
            "game_id": range(120),
            "season": seasons,
            "week": weeks,
            "game_date": pd.date_range("2022-01-01", periods=120),
            "home_team": "KC" if domain == "nfl" else "NYY" if domain == "mlb" else "TOR",
            "away_team": "DEN" if domain == "nfl" else "BOS",
            "home_score": np.where(labels, 7, 2),
            "away_score": 4,
        }
    )
    lookup = {(season, week): i for i, (season, week) in enumerate(zip(seasons, weeks))}

    class ExternalFeatures:
        def __init__(self, *args):
            pass

        def extract(self, *args, **kwargs):
            idx = lookup[(args[2], args[3])] if domain == "nfl" else args[0]["game_id"]
            return base.iloc[idx].to_dict()

    store = FeatureStore(FeatureStoreConfig(store_dir=str(tmp_path / "store")))
    store.register(
        "adopted_interaction",
        pd.DataFrame({"v": [0.0]}),
        domain=domain,
        description="offline fixture",
        tags=["adopted"],
        formula="f0 * f1",
    )
    monkeypatch.setattr("sibyl.learning.feature_store.FeatureStore", lambda: store)
    output = tmp_path / "model"
    trainer = getattr(trainer_module, f"{prefix}ModelTrainer")(None, output_dir=output)
    monkeypatch.setattr(trainer, "_query_completed_games", lambda _: games)
    if domain != "nfl":
        monkeypatch.setattr(trainer, "_query_supporting_data", lambda _: {})
    if domain == "mlb":
        monkeypatch.setattr(trainer, "_query_game_level_data", lambda _: {})
    # This regression verifies frozen adopted formulas and real fitted heads;
    # synthetic native rows enter through the explicit worker-fixture seam.
    with mock_native_extractor(domain) as extractor_factory:
        extractor_factory.side_effect = ExternalFeatures
        trainer.train(
            [2022, 2023, 2024], 2024, hyperparams={"n_estimators": 8, "max_depth": 2, "n_jobs": 1}
        )
    manifest = json.loads((output / "sports_artifact.json").read_text())
    assert manifest["adopted_features"] == [
        {"name": "adopted_interaction", "version": 1, "formula": "f0 * f1"}
    ]
    store.register(
        "adopted_interaction",
        pd.DataFrame({"v": [0.0]}),
        domain=domain,
        description="later changed formula",
        tags=["adopted"],
        formula="f0 + 900",
    )

    model = getattr(model_module, f"{prefix}PredictionModel")(model_dir=str(output))
    model.load()
    assert model._loaded
    assert model._native_profile is not None
    evidence = json.loads((output / "sports_validation.json").read_text())
    assert set(evidence["game_ids"]).isdisjoint(evidence["excluded_game_ids"])
    if domain != "nfl":
        assert len(evidence["game_ids"]) == 8
        assert set(evidence["excluded_game_ids"]) == {str(i) for i in range(112)}
    raw_row = base.iloc[90].to_dict()
    model._feature_extractor = SimpleNamespace(extract=lambda *a, **k: dict(raw_row))
    # Precomputed serve rows are deliberately outside native provenance. Keep
    # real artifact/formula/calibration scoring without claiming these rows were
    # produced by the admitted extractor (covered by native provenance tests).
    model._native_profile = None
    row = {**raw_row, "adopted_interaction": raw_row["f0"] * raw_row["f1"]}
    vector = np.array([[row[name] for name in model._feature_names]], dtype=np.float32)
    members = model._ensemble_win_prob if domain == "nfl" else [model._win_prob_model]
    raw = float(np.mean([member.predict_proba(vector)[0, 1] for member in members]))
    expected = model._beta_cal.transform(raw)
    # All game models clamp their named-team point probability to [0.01, 0.99].
    expected = max(0.01, min(0.99, expected))
    meta = getattr(parser_module, f"{prefix}ContractParser")().parse(ticker)
    assert meta is not None
    result = model.predict_full(ticker, meta, week=1, games_df=games)
    assert result["confidence"] > 0
    assert result["native_provenance"] == "unverified_legacy"
    assert result["probability"] == pytest.approx(expected, abs=1e-7)

    # A legacy bundle may not reconstruct this feature from today's catalog.
    model._sports_artifact = None
    assert model.predict_full(ticker, meta, week=1, games_df=games)["confidence"] == 0
