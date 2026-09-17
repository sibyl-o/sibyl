"""Real sports fits keep calibration strictly before final evaluation groups."""

from __future__ import annotations

import importlib
import json

import numpy as np
import pandas as pd
import pytest
import xgboost as xgb


@pytest.mark.parametrize("domain,prefix", [("nfl", "NFL"), ("mlb", "MLB"), ("nhl", "NHL")])
def test_saved_calibration_precedes_evaluation_without_splitting_game_groups(
    tmp_path, monkeypatch, domain, prefix
):
    module = importlib.import_module(f"sibyl.domains.{domain}.trainer")
    rng = np.random.default_rng(741)
    features = pd.DataFrame(rng.normal(size=(120, 5)), columns=[f"f{i}" for i in range(5)])
    labels = (np.arange(120) % 2).astype(int)
    games = pd.DataFrame(
        {
            "game_id": features.index,
            "season": [2022] * 40 + [2023] * 40 + [2024] * 40,
            "week": list(range(1, 41)) * 2 + [i // 7 + 1 for i in range(40)],
            "game_date": [
                pd.Timestamp(year=year, month=9, day=1) + pd.Timedelta(days=i // 7)
                for year in [2022, 2023, 2024]
                for i in range(40)
            ],
            "home_team": "KC" if domain == "nfl" else "NYY" if domain == "mlb" else "TOR",
            "away_team": "DEN" if domain == "nfl" else "BOS",
            "home_score": np.where(labels, 7, 2),
            "away_score": 4,
        }
    )
    if domain == "nfl":
        # The real NFL query carries season/week, not a game_date column.
        games = games.drop(columns="game_date")
    trainer = getattr(module, f"{prefix}ModelTrainer")(None, output_dir=tmp_path)
    monkeypatch.setattr(trainer, "_query_completed_games", lambda _: games)

    def fixture_features(*args, **kwargs):
        # This fixture isolates partition/calibration mechanics. Actual native
        # extraction receipt ordering is covered by test_sports_native_provenance.
        from sibyl.domains.shared.sports_native_provenance import capture_native_profile

        trainer._native_profile = capture_native_profile(domain)
        return features

    monkeypatch.setattr(trainer, "_extract_features_batch", fixture_features)
    if domain != "nfl":
        monkeypatch.setattr(trainer, "_query_supporting_data", lambda _: {})
    if domain == "mlb":
        monkeypatch.setattr(trainer, "_query_game_level_data", lambda _: {})
    trainer.train(
        [2022, 2023, 2024], 2024, hyperparams={"n_estimators": 8, "max_depth": 2, "n_jobs": 1}
    )
    evidence = json.loads((tmp_path / "sports_validation.json").read_text())
    # Nearest whole-group boundary: NFL 14 cal / 26 eval; others 21 ES / 14 cal / 5 eval.
    calibration = list(range(80, 94)) if domain == "nfl" else list(range(101, 115))
    evaluation = list(range(94, 120)) if domain == "nfl" else list(range(115, 120))
    assert evidence["game_ids"] == [str(i) for i in evaluation]
    indexed = games.set_index("game_id")
    chronology = indexed["week"] if domain == "nfl" else indexed["game_date"]
    assert chronology.loc[calibration].max() < chronology.loc[evaluation].min()
    manifest = json.loads((tmp_path / "sports_artifact.json").read_text())
    members = []
    for filename in manifest["win_score"]["members"]:
        model = xgb.XGBClassifier()
        model.load_model(tmp_path / filename)
        members.append(model)
    expected = np.mean([m.predict_proba(features.loc[calibration])[:, 1] for m in members], axis=0)
    saved = json.loads((tmp_path / "venn_abers.json").read_text())
    np.testing.assert_allclose(sorted(saved["scores"]), sorted(expected), atol=1e-7)


@pytest.mark.parametrize("problem", ["too_few_groups", "missing_date", "intraday", "aware"])
def test_validation_split_refuses_unusable_provider_date_groups(problem):
    from sibyl.domains.shared.sports_validation import validation_partitions

    games = pd.DataFrame({"game_id": range(6), "game_date": pd.date_range("2024-09-01", periods=6)})
    if problem == "too_few_groups":
        games["game_date"] = [pd.Timestamp("2024-09-01")] * 3 + [pd.Timestamp("2024-09-02")] * 3
    elif problem == "missing_date":
        games.loc[0, "game_date"] = pd.NaT
    elif problem == "intraday":
        games.loc[0, "game_date"] += pd.Timedelta(hours=12)
    else:
        games["game_date"] = games["game_date"].dt.tz_localize("UTC")
    with pytest.raises(ValueError, match="date|group|calendar"):
        validation_partitions(games, pd.Index(range(6)), domain="mlb")
