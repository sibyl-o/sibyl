"""Research trainer isolation; these fixtures do not certify venue targets."""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock

import numpy as np
import pytest

from sibyl.domains.weather.bias_trainer import train_bias
from sibyl.domains.weather.data.nws_fetcher import ObservationData
from sibyl.domains.weather.data.openmeteo_fetcher import ForecastData
from sibyl.domains.weather.trainer import WeatherModelTrainer


def observations(n=20):
    return [
        {
            "city": "CHI",
            "target_date": (date(2025, 1, 1) + timedelta(days=i)).isoformat(),
            "forecast_date": "2024-12-31",
            "forecast_high_f": 60.0 + i,
            "forecast_low_f": 40.0 + i,
            "observed_high_f": 61.0 + i,
            "observed_low_f": 41.0 + i,
            "precip_sum_in": 1.0,
            "observed_precip_in": 0.5 + i / 20,
        }
        for i in range(n)
    ]


@pytest.fixture
def recorded_models(monkeypatch):
    instances = []

    class RecordingModel:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def fit(self, X, y, *, eval_set=None, **kwargs):
            self.train_x = np.array(X)
            self.es_x = np.array(eval_set[0][0])
            instances.append(self)
            self.feature_importances_ = np.ones(X.shape[1]) / X.shape[1]

        def predict(self, X):
            return np.zeros(len(X), dtype=int)

        def predict_proba(self, X):
            self.last_proba_x = np.array(X)
            return np.column_stack([np.full(len(X), 0.4), np.full(len(X), 0.6)])

        def save_model(self, path):
            Path(path).write_text("{}")

    module = ModuleType("xgboost")
    module.XGBClassifier = RecordingModel
    monkeypatch.setitem(sys.modules, "xgboost", module)
    return instances


def test_validation_groups_are_whole_and_chronological(tmp_path, recorded_models):
    # Reverse input order matches the API's newest-first fetch order.
    WeatherModelTrainer(str(tmp_path)).train(list(reversed(observations())))
    feature_names = json.loads((tmp_path / "feature_names.json").read_text())
    marker = feature_names.index("forecast_high_f")
    model = recorded_models[-1]
    early = set(model.es_x[:, marker])
    calibration = set(model.last_proba_x[:, marker])
    assert early.isdisjoint(calibration), (early, calibration)
    assert max(early) < min(calibration)


def test_direct_training_saves_the_bias_used_by_features(tmp_path, recorded_models):
    trainer = WeatherModelTrainer(str(tmp_path))
    trainer.train(observations())
    assert (tmp_path / "bias_corrections.json").is_file()
    bias = json.loads((tmp_path / "bias_corrections.json").read_text())
    assert bias["CHI"]["winter"]["n_observations"] == 16
    assert bias["CHI"]["winter"]["bias_mean"] == -1.0


@pytest.mark.asyncio
async def test_api_bias_is_unchanged_by_future_labels(tmp_path, monkeypatch, recorded_models):
    async def forecast(city, target):
        return ForecastData(city, target, 60.0, 40.0, forecast_date=target)

    gfs = type(
        "GFS", (), {"fetch_historical_forecast": staticmethod(forecast), "close": AsyncMock()}
    )()
    monkeypatch.setattr("sibyl.domains.weather.trainer.OpenMeteoFetcher", lambda: gfs)
    newest = datetime.now(UTC).date() - timedelta(days=3)

    async def observed(city, target):
        # The newest four dates are validation only; exaggerate their residuals.
        high = 100.0 if date.fromisoformat(target) > newest - timedelta(days=4) else 61.0
        return ObservationData(city, target, high, 41.0, None, None, source="iem_archive")

    nws = type("NWS", (), {"fetch_observation": staticmethod(observed), "close": AsyncMock()})()
    monkeypatch.setattr("sibyl.domains.weather.trainer.NWSFetcher", lambda: nws)
    await WeatherModelTrainer(str(tmp_path)).train_from_api(n_days=20, cities=["CHI"])
    data = json.loads((tmp_path / "bias_corrections.json").read_text())
    learned = [v for v in data["CHI"].values() if v["n_observations"]]
    assert sum(v["n_observations"] for v in learned) == 16
    assert all(v["bias_mean"] == -1.0 for v in learned)
    receipt = json.loads((tmp_path / "training_receipt.json").read_text())
    rows = json.loads((tmp_path / "training_observations.json").read_text())
    assert receipt["observation_sources"] == ["iem_archive"]
    assert all(row["forecast_date"] == "" for row in rows)


def test_precip_parameters_do_not_use_validation_labels(tmp_path, recorded_models):
    rows = observations(60)
    a, b = tmp_path / "a", tmp_path / "b"
    WeatherModelTrainer(str(a)).train(rows)
    for row in rows[48:]:
        row["observed_precip_in"] = 1e8
    WeatherModelTrainer(str(b)).train(rows)
    assert (a / "precip_params.json").read_bytes() == (b / "precip_params.json").read_bytes()


@pytest.mark.parametrize(
    "old_file", ["weather_target_basis.json", "beta_cal.json", "bayesian/posterior.json"]
)
def test_classifier_refuses_existing_bundle(tmp_path, recorded_models, old_file):
    path = tmp_path / old_file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("preserve existing bytes")
    with pytest.raises(ValueError, match="empty|fresh"):
        WeatherModelTrainer(str(tmp_path)).train(observations())
    assert path.read_text() == "preserve existing bytes"
    assert not recorded_models


@pytest.mark.asyncio
async def test_bias_trainer_refuses_existing_bundle_before_fetch(tmp_path, monkeypatch):
    (tmp_path / "weather_target_basis.json").write_text("preserve existing bytes")
    gfs = AsyncMock()
    gfs.fetch_historical_forecast.side_effect = RuntimeError("offline")
    monkeypatch.setattr("sibyl.domains.weather.bias_trainer.OpenMeteoFetcher", lambda: gfs)
    with pytest.raises(ValueError, match="empty|fresh"):
        await train_bias(n_days=1, output_dir=str(tmp_path), cities=["CHI"], rate_limit_delay=0)
    gfs.fetch_historical_forecast.assert_not_called()
    assert not (tmp_path / "bias_corrections.json").exists()


def test_insufficient_distinct_validation_days_refused(tmp_path, recorded_models):
    with pytest.raises(ValueError, match="validation.*dates|distinct.*dates"):
        WeatherModelTrainer(str(tmp_path)).train(observations(5))
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf")])
def test_nonfinite_observed_temperature_is_not_a_binary_no(tmp_path, recorded_models, bad):
    rows = observations()
    rows[0]["observed_high_f"] = bad
    with pytest.raises(ValueError, match="finite"):
        WeatherModelTrainer(str(tmp_path)).train(rows)


def test_research_receipt_does_not_claim_compact_compatibility(tmp_path, recorded_models):
    WeatherModelTrainer(str(tmp_path)).train(observations())
    receipt = json.loads((tmp_path / "training_receipt.json").read_text())
    assert receipt["compact_target_eligible"] is False
    assert receipt["metric_role"] == "model_selection_uncalibrated"
    assert receipt["forecast_vintage_verified"] is False
    assert receipt["label_product_verified"] is False
    assert not (tmp_path / "weather_target_basis.json").exists()
    assert (
        receipt["input_sha256"]
        == hashlib.sha256((tmp_path / "training_observations.json").read_bytes()).hexdigest()
    )
    for path, digest in receipt["artifact_sha256"].items():
        assert hashlib.sha256((tmp_path / path).read_bytes()).hexdigest() == digest
    partitions = receipt["date_partitions"]
    assert max(partitions["train"]) < min(partitions["early_stopping"])
    assert max(partitions["early_stopping"]) < min(partitions["calibration"])
    metadata = json.loads((tmp_path / "metadata.json").read_text())
    assert metadata["training_scope"] == "research_only"


def test_failed_bundle_write_leaves_no_published_artifact(tmp_path, monkeypatch, recorded_models):
    monkeypatch.setattr(
        "sibyl.domains.weather.trainer.write_training_receipt",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("disk full")),
    )
    with pytest.raises(OSError, match="disk full"):
        WeatherModelTrainer(str(tmp_path)).train(observations())
    assert not list(tmp_path.iterdir())


def test_unverified_injected_bias_cannot_enter_training(tmp_path, recorded_models):
    from sibyl.domains.weather.data.bias_correction import BiasCorrector

    with pytest.raises(ValueError, match="injected bias"):
        WeatherModelTrainer(str(tmp_path), bias_corrector=BiasCorrector()).train(observations())


def test_concurrent_publication_cannot_replace_completed_bundle(tmp_path):
    from sibyl.domains.weather.training_contract import fresh_artifact_directory

    with pytest.raises(ValueError, match="empty|fresh"):
        with fresh_artifact_directory(tmp_path) as staged:
            (staged / "new.json").write_text("new")
            (tmp_path / "existing.json").write_text("existing")
    assert (tmp_path / "existing.json").read_text() == "existing"
    assert not (tmp_path / "new.json").exists()


def test_real_classifier_bundle_retains_research_boundary(tmp_path):
    result = WeatherModelTrainer(str(tmp_path)).train(
        observations(),
        hyperparams={"n_estimators": 3, "max_depth": 1},
        min_feature_importance=0,
    )
    import xgboost as xgb

    reloaded = xgb.XGBClassifier()
    reloaded.load_model(tmp_path / "xgb_model.json")
    features = json.loads((tmp_path / "feature_names.json").read_text())
    assert reloaded.n_features_in_ == len(features)
    assert result["compact_target_eligible"] is False
    assert not (tmp_path / "weather_target_basis.json").exists()
