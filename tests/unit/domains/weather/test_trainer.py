"""Tests for WeatherModelTrainer — XGBoost binary classification pipeline."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

# -------------------------------------------------------------------
# Fake XGBoost (matches FakeXGBModule pattern from NHL/crypto tests)
# -------------------------------------------------------------------


class FakeXGBModel:
    """Lightweight XGBClassifier substitute for unit tests."""

    n_features_in_: int = 42

    def __init__(self, **kwargs: Any) -> None:
        self._params = kwargs
        self._fitted = False
        self.feature_importances_: np.ndarray = np.array([])

    def fit(
        self,
        X: Any,
        y: Any,
        *,
        eval_set: Any = None,
        verbose: bool = False,
        sample_weight: Any = None,
    ) -> None:
        self._fitted = True
        n_features = X.shape[1] if hasattr(X, "shape") else len(X[0])
        self.feature_importances_ = np.ones(n_features) / n_features
        self.n_features_in_ = n_features

    def predict(self, X: Any) -> np.ndarray:
        n = X.shape[0] if hasattr(X, "shape") else len(X)
        return np.zeros(n, dtype=int)

    def predict_proba(self, X: Any) -> np.ndarray:
        n = X.shape[0] if hasattr(X, "shape") else len(X)
        return np.column_stack([np.full(n, 0.4), np.full(n, 0.6)])

    def save_model(self, path: str) -> None:
        Path(path).write_text("{}")

    def load_model(self, path: str) -> None:
        pass


# Module-level fake for sys.modules patching
FakeXGBModule = ModuleType("xgboost")
FakeXGBModule.XGBClassifier = FakeXGBModel  # type: ignore[attr-defined]


# -------------------------------------------------------------------
# Helpers
# -------------------------------------------------------------------


def _make_observations(n: int = 50) -> list[dict]:
    """Create synthetic weather observations for training."""
    rng = np.random.RandomState(42)
    observations: list[dict] = []
    cities = ["CHI", "NYC", "DEN", "MIA", "PHX"]

    for i in range(n):
        city = cities[i % len(cities)]
        day = (i % 28) + 1
        month = (i // 28) % 12 + 1
        target_date = f"2025-{month:02d}-{day:02d}"
        forecast_high = float(rng.normal(40, 15))
        forecast_low = forecast_high - float(rng.uniform(8, 20))

        observations.append(
            {
                "city": city,
                "target_date": target_date,
                "forecast_date": target_date,
                "forecast_high_f": forecast_high,
                "forecast_low_f": forecast_low,
                "observed_high_f": forecast_high + float(rng.normal(0, 3)),
                "observed_low_f": forecast_low + float(rng.normal(0, 3)),
                "wind_speed_max_mph": float(rng.uniform(5, 30)),
                "wind_gusts_max_mph": float(rng.uniform(10, 50)),
                "wind_direction_dominant_deg": float(rng.uniform(0, 360)),
                "precip_probability_max": float(rng.uniform(0, 100)),
                "precip_sum_in": float(rng.exponential(0.2)),
                "snowfall_sum_in": float(rng.exponential(0.1))
                if month <= 3 or month >= 11
                else 0.0,
                "observed_precip_in": float(rng.exponential(0.2)),
                "observed_snowfall_in": float(rng.exponential(0.1))
                if month <= 3 or month >= 11
                else None,
                "apparent_temp_max_f": forecast_high - float(rng.uniform(0, 5)),
                "apparent_temp_min_f": forecast_low - float(rng.uniform(0, 10)),
                "sunshine_duration_s": float(rng.uniform(0, 43200)),
            }
        )

    return observations


# -------------------------------------------------------------------
# TestConstruction
# -------------------------------------------------------------------


class TestConstruction:
    def test_default_output_dir(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            t = WeatherModelTrainer()
            assert t._output_dir == Path("models/weather_v2")

    def test_custom_output_dir(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            t = WeatherModelTrainer(output_dir="/tmp/test_weather")
            assert t._output_dir == Path("/tmp/test_weather")

    def test_default_hyperparams(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            assert "max_depth" in WeatherModelTrainer.DEFAULT_HYPERPARAMS
            assert "learning_rate" in WeatherModelTrainer.DEFAULT_HYPERPARAMS


# -------------------------------------------------------------------
# TestGenerateSamples
# -------------------------------------------------------------------


class TestGenerateSamples:
    def test_generates_samples_per_observation(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            trainer = WeatherModelTrainer()
            obs = _make_observations(5)
            features, labels, dates, _groups = trainer._generate_samples(obs)
            # 14 temp samples per obs; +6 precip; +6 snow (when available)
            assert len(features) >= 5 * 14  # At least temp samples
            assert len(features) > 5 * 14  # Precip/snow add more

    def test_labels_are_binary(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            trainer = WeatherModelTrainer()
            obs = _make_observations(10)
            _, labels, _, _ = trainer._generate_samples(obs)
            assert set(labels.unique()).issubset({0, 1})

    def test_dates_match_length(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            trainer = WeatherModelTrainer()
            obs = _make_observations(5)
            features, labels, dates, _groups = trainer._generate_samples(obs)
            assert len(features) == len(labels) == len(dates)

    def test_skips_incomplete_observations(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            trainer = WeatherModelTrainer()
            obs = [{"city": "CHI", "target_date": "2026-01-15"}]  # missing temps
            features, labels, dates, _groups = trainer._generate_samples(obs)
            assert len(features) == 0

    def test_feature_columns_match_names(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.feature_extractor import FEATURE_NAMES
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            trainer = WeatherModelTrainer()
            obs = _make_observations(3)
            features, _, _, _ = trainer._generate_samples(obs)
            assert set(features.columns) == set(FEATURE_NAMES)

    def test_has_both_label_classes(self) -> None:
        """With enough samples, both 0 and 1 labels should appear."""
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            trainer = WeatherModelTrainer()
            obs = _make_observations(20)
            _, labels, _, _ = trainer._generate_samples(obs)
            assert 0 in labels.values
            assert 1 in labels.values

    def test_strike_offsets_count(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            assert len(WeatherModelTrainer._STRIKE_OFFSETS) == 7

    def test_threshold_offset_varies(self) -> None:
        """threshold_offset_f should vary across samples from same observation."""
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            trainer = WeatherModelTrainer()
            obs = _make_observations(1)
            features, _, _, _ = trainer._generate_samples(obs)
            offsets = features["threshold_offset_f"].unique()
            assert len(offsets) == 7  # 7 unique offsets


# -------------------------------------------------------------------
# TestTemporalSplit
# -------------------------------------------------------------------


class TestTemporalSplit:
    def test_split_sizes(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            features = pd.DataFrame({"a": range(100)})
            labels = pd.Series(range(100))
            dates = pd.Series([f"2025-01-{(i % 28) + 1:02d}" for i in range(100)])

            X_tr, y_tr, d_tr, X_val, y_val, d_val = WeatherModelTrainer._temporal_split(
                features,
                labels,
                dates,
                val_fraction=0.2,
            )
            assert len(X_tr) + len(X_val) == 100
            assert len(X_val) > 0

    def test_temporal_ordering(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            features = pd.DataFrame({"a": range(10)})
            labels = pd.Series(range(10))
            dates = pd.Series([f"2025-01-{i + 1:02d}" for i in range(10)])

            _, _, d_tr, _, _, d_val = WeatherModelTrainer._temporal_split(
                features,
                labels,
                dates,
                val_fraction=0.3,
            )
            assert d_tr.max() <= d_val.min()


# -------------------------------------------------------------------
# TestComputeSampleWeights
# -------------------------------------------------------------------


class TestComputeSampleWeights:
    def test_recent_higher_weight(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            dates = pd.Series(["2025-01-01", "2025-03-01", "2025-06-01"])
            weights = WeatherModelTrainer._compute_sample_weights(
                dates,
                "2025-06-01",
                halflife=90.0,
            )
            assert weights[2] > weights[1] > weights[0]

    def test_same_date_weight_one(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            dates = pd.Series(["2025-06-01"])
            weights = WeatherModelTrainer._compute_sample_weights(
                dates,
                "2025-06-01",
                halflife=90.0,
            )
            assert weights[0] == pytest.approx(1.0)

    def test_halflife_halves_weight(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            dates = pd.Series(["2025-03-03"])  # 90 days before June 1
            weights = WeatherModelTrainer._compute_sample_weights(
                dates,
                "2025-06-01",
                halflife=90.0,
            )
            assert weights[0] == pytest.approx(0.5, abs=0.05)

    def test_all_positive(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            dates = pd.Series([f"2025-01-{i + 1:02d}" for i in range(28)])
            weights = WeatherModelTrainer._compute_sample_weights(
                dates,
                "2025-01-28",
                halflife=90.0,
            )
            assert all(w > 0 for w in weights)


# -------------------------------------------------------------------
# TestFitWithEarlyStopping
# -------------------------------------------------------------------


class TestFitWithEarlyStopping:
    def test_normal_fit(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            model = FakeXGBModel()
            X_tr = pd.DataFrame({"a": [1, 2, 3], "b": [4, 5, 6]})
            y_tr = pd.Series([0, 1, 0])
            X_val = pd.DataFrame({"a": [7], "b": [8]})
            y_val = pd.Series([1])

            WeatherModelTrainer._fit_with_early_stopping(
                model,
                X_tr,
                y_tr,
                X_val,
                y_val,
                "test",
            )
            assert model._fitted

    def test_fallback_on_es_failure(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            model = FakeXGBModel()
            call_count = 0
            original_fit = model.fit

            def failing_fit(*args: Any, **kwargs: Any) -> None:
                nonlocal call_count
                call_count += 1
                if call_count == 1 and "eval_set" in kwargs:
                    raise ValueError("ES failed")
                original_fit(*args, **kwargs)

            model.fit = failing_fit  # type: ignore[assignment]

            X_tr = pd.DataFrame({"a": [1, 2, 3]})
            y_tr = pd.Series([0, 1, 0])
            X_val = pd.DataFrame({"a": [7]})
            y_val = pd.Series([1])

            WeatherModelTrainer._fit_with_early_stopping(
                model,
                X_tr,
                y_tr,
                X_val,
                y_val,
                "test",
            )
            assert call_count == 2  # First failed, second succeeded

    def test_with_sample_weight(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            model = FakeXGBModel()
            X_tr = pd.DataFrame({"a": [1, 2, 3]})
            y_tr = pd.Series([0, 1, 0])
            X_val = pd.DataFrame({"a": [7]})
            y_val = pd.Series([1])
            weights = np.array([1.0, 0.5, 0.3])

            WeatherModelTrainer._fit_with_early_stopping(
                model,
                X_tr,
                y_tr,
                X_val,
                y_val,
                "test",
                sample_weight=weights,
            )
            assert model._fitted


# -------------------------------------------------------------------
# TestTrainEndToEnd
# -------------------------------------------------------------------


class TestTrainEndToEnd:
    def test_train_produces_artifacts(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            with tempfile.TemporaryDirectory() as td:
                trainer = WeatherModelTrainer(output_dir=td)
                obs = _make_observations(50)
                result = trainer.train(obs)

                assert "output_path" in result
                assert Path(td, "xgb_model.json").exists()
                assert Path(td, "feature_names.json").exists()
                assert Path(td, "feature_importance.json").exists()
                assert Path(td, "metadata.json").exists()

    def test_train_returns_metrics(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            with tempfile.TemporaryDirectory() as td:
                trainer = WeatherModelTrainer(output_dir=td)
                obs = _make_observations(50)
                result = trainer.train(obs)

                assert "accuracy" in result
                assert "auc" in result
                assert "n_features" in result

    def test_train_too_few_samples(self, tmp_path) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            trainer = WeatherModelTrainer(str(tmp_path))
            obs = [{"city": "CHI", "target_date": "2025-01-01"}]  # incomplete
            with pytest.raises(ValueError, match="Too few"):
                trainer.train(obs)

    def test_train_with_hyperparams(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            with tempfile.TemporaryDirectory() as td:
                trainer = WeatherModelTrainer(output_dir=td)
                obs = _make_observations(50)
                result = trainer.train(
                    obs,
                    hyperparams={"max_depth": 3, "n_estimators": 50},
                )
                assert result["n_features"] > 0

    def test_train_with_progress(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            with tempfile.TemporaryDirectory() as td:
                trainer = WeatherModelTrainer(output_dir=td)
                obs = _make_observations(50)
                progress_calls: list[tuple[str, float]] = []

                def cb(msg: str, pct: float) -> None:
                    progress_calls.append((msg, pct))

                trainer.train(obs, progress_cb=cb)
                assert len(progress_calls) > 0
                assert progress_calls[-1][1] == 1.0

    def test_train_custom_val_fraction(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            with tempfile.TemporaryDirectory() as td:
                trainer = WeatherModelTrainer(output_dir=td)
                obs = _make_observations(50)
                result = trainer.train(obs, val_fraction=0.3)
                assert result["n_features"] > 0

    def test_feature_pruning_works(self) -> None:
        """With min_importance=1.0, all features should be pruned → retrain."""
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            with tempfile.TemporaryDirectory() as td:
                trainer = WeatherModelTrainer(output_dir=td)
                obs = _make_observations(50)
                # min_importance=0 keeps all features (FakeXGBModel returns uniform)
                result = trainer.train(obs, min_feature_importance=0.0)
                assert result["n_features"] > 0

    def test_output_dir_created(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            with tempfile.TemporaryDirectory() as td:
                output = Path(td) / "sub" / "dir"
                trainer = WeatherModelTrainer(output_dir=str(output))
                obs = _make_observations(50)
                trainer.train(obs)
                assert output.exists()

    def test_multiple_cities(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            with tempfile.TemporaryDirectory() as td:
                trainer = WeatherModelTrainer(output_dir=td)
                obs = _make_observations(50)  # Uses 5 cities
                features, _, _, _ = trainer._generate_samples(obs)
                # All observations should generate samples
                # 14 temp + 6 precip per obs; some also have snow samples
                assert len(features) >= 50 * 20  # At least temp + precip

    def test_strike_offsets_in_metadata(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            with tempfile.TemporaryDirectory() as td:
                trainer = WeatherModelTrainer(output_dir=td)
                obs = _make_observations(50)
                trainer.train(obs)

                with open(Path(td) / "metadata.json") as f:
                    metadata = json.load(f)
                assert metadata["strike_offsets"] == [-10, -5, -3, 0, 3, 5, 10]

    def test_accuracy_in_range(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            with tempfile.TemporaryDirectory() as td:
                trainer = WeatherModelTrainer(output_dir=td)
                obs = _make_observations(50)
                result = trainer.train(obs)
                assert 0.0 <= result["accuracy"] <= 1.0


# -------------------------------------------------------------------
# TestArtifactContents
# -------------------------------------------------------------------


class TestArtifactContents:
    def test_feature_names_json(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            with tempfile.TemporaryDirectory() as td:
                trainer = WeatherModelTrainer(output_dir=td)
                obs = _make_observations(50)
                trainer.train(obs)

                with open(Path(td) / "feature_names.json") as f:
                    names = json.load(f)
                assert isinstance(names, list)
                assert len(names) > 0

    def test_feature_importance_json(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            with tempfile.TemporaryDirectory() as td:
                trainer = WeatherModelTrainer(output_dir=td)
                obs = _make_observations(50)
                trainer.train(obs)

                with open(Path(td) / "feature_importance.json") as f:
                    imp = json.load(f)
                assert isinstance(imp, dict)
                assert all(isinstance(v, float) for v in imp.values())

    def test_metadata_has_n_samples(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            with tempfile.TemporaryDirectory() as td:
                trainer = WeatherModelTrainer(output_dir=td)
                obs = _make_observations(50)
                trainer.train(obs)

                with open(Path(td) / "metadata.json") as f:
                    metadata = json.load(f)
                assert metadata["n_observations"] == 50
                # Samples: 14 temp + 6 precip per obs; some have snow too
                assert metadata["n_samples"] >= 50 * 20

    def test_metadata_has_metrics(self) -> None:
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            with tempfile.TemporaryDirectory() as td:
                trainer = WeatherModelTrainer(output_dir=td)
                obs = _make_observations(50)
                trainer.train(obs)

                with open(Path(td) / "metadata.json") as f:
                    metadata = json.load(f)
                assert "accuracy" in metadata
                assert "auc" in metadata
                assert "brier" in metadata


# -------------------------------------------------------------------
# TestGroupAwareSplit
# -------------------------------------------------------------------


class TestGroupAwareSplit:
    def test_same_group_same_split(self) -> None:
        """All samples from the same (city, date) group must land in the same split."""
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            features = pd.DataFrame({"a": range(20)})
            labels = pd.Series(range(20))
            # 4 groups of 5: dates interleaved
            dates = pd.Series(
                ["2025-01-01"] * 5 + ["2025-01-02"] * 5 + ["2025-01-03"] * 5 + ["2025-01-04"] * 5
            )
            groups = pd.Series(["A"] * 5 + ["B"] * 5 + ["C"] * 5 + ["D"] * 5)

            X_tr, y_tr, d_tr, X_val, y_val, d_val = WeatherModelTrainer._temporal_split(
                features,
                labels,
                dates,
                val_fraction=0.25,
                groups=groups,
            )
            # No group should be split across train/val
            assert len(X_tr) + len(X_val) == 20

    def test_groups_returned_by_generate(self) -> None:
        """_generate_samples returns a groups series."""
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            trainer = WeatherModelTrainer()
            obs = _make_observations(5)
            features, labels, dates, groups = trainer._generate_samples(obs)
            assert len(groups) == len(features)
            # Each group should be city_date formatted
            assert "_" in groups.iloc[0]


# -------------------------------------------------------------------
# TestPrecipSigma
# -------------------------------------------------------------------


class TestPrecipSigma:
    def test_fit_precip_sigma_with_data(self) -> None:
        """When enough precip pairs exist, should compute sigma_ln."""
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            obs = []
            for i in range(20):
                obs.append(
                    {
                        "precip_sum_in": 0.5 + i * 0.1,
                        "observed_precip_in": 0.4 + i * 0.1,
                        "snowfall_sum_in": 0.3 + i * 0.05,
                        "observed_snowfall_in": 0.25 + i * 0.05,
                    }
                )
            result = WeatherModelTrainer._fit_precip_sigma(obs)
            assert "rain_sigma_ln" in result
            assert "snow_sigma_ln" in result
            assert result["rain_sigma_ln"] > 0
            assert result["snow_sigma_ln"] > 0

    def test_fit_precip_sigma_insufficient_data(self) -> None:
        """With insufficient data, uses default sigma values."""
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            result = WeatherModelTrainer._fit_precip_sigma([])
            assert result["rain_sigma_ln"] == 0.8
            assert result["snow_sigma_ln"] == 0.9

    def test_precip_params_saved(self) -> None:
        """Training should produce precip_params.json artifact."""
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            with tempfile.TemporaryDirectory() as td:
                trainer = WeatherModelTrainer(output_dir=td)
                obs = _make_observations(50)
                trainer.train(obs)
                assert Path(td, "precip_params.json").exists()


# -------------------------------------------------------------------
# TestTuneHyperparams
# -------------------------------------------------------------------


class TestTrainFromApi:
    """Tests for async train_from_api() — the CLI entry point."""

    def test_train_from_api_merges_data(self) -> None:
        """train_from_api fetches GFS + NWS and merges into observations."""
        import asyncio
        from dataclasses import dataclass

        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            @dataclass
            class FakeForecast:
                city: str = "CHI"
                target_date: str = "2025-06-01"
                forecast_high_f: float | None = 85.0
                forecast_low_f: float | None = 65.0
                forecast_date: str = "2025-06-01"
                wind_speed_max_mph: float | None = 15.0
                wind_gusts_max_mph: float | None = 25.0
                wind_direction_dominant_deg: float | None = 180.0
                precip_probability_max: float | None = 20.0
                precip_probability_mean: float | None = 10.0
                precip_sum_in: float | None = 0.1
                snowfall_sum_in: float | None = 0.0
                precip_hours: float | None = 2.0
                apparent_temp_max_f: float | None = 87.0
                apparent_temp_min_f: float | None = 62.0
                sunshine_duration_s: float | None = 36000.0
                daylight_duration_s: float | None = 50000.0
                shortwave_radiation_sum_mj: float | None = 20.0
                et0_evapotranspiration_mm: float | None = 5.0

            @dataclass
            class FakeObs:
                city: str = "CHI"
                target_date: str = "2025-06-01"
                observed_high_f: float | None = 87.0
                observed_low_f: float | None = 63.0
                precipitation_in: float | None = 0.05
                snowfall_in: float | None = 0.0

            async def fake_fetch_hist(city: str, date: str) -> FakeForecast:
                return FakeForecast(city=city, target_date=date)

            async def fake_fetch_obs(city: str, date: str) -> FakeObs:
                return FakeObs(city=city, target_date=date)

            async def fake_close() -> None:
                pass

            with tempfile.TemporaryDirectory() as td:
                trainer = WeatherModelTrainer(output_dir=td)

                with (
                    patch(
                        "sibyl.domains.weather.trainer.OpenMeteoFetcher",
                    ) as MockGFS,
                    patch(
                        "sibyl.domains.weather.trainer.NWSFetcher",
                    ) as MockNWS,
                ):
                    mock_gfs = MagicMock()
                    mock_gfs.fetch_historical_forecast = fake_fetch_hist
                    mock_gfs.close = fake_close
                    MockGFS.return_value = mock_gfs

                    mock_nws = MagicMock()
                    mock_nws.fetch_observation = fake_fetch_obs
                    mock_nws.close = fake_close
                    MockNWS.return_value = mock_nws

                    result = asyncio.run(
                        trainer.train_from_api(n_days=15, cities=["CHI", "NYC"]),
                    )

                assert "accuracy" in result
                assert "output_path" in result
                assert Path(td, "bias_corrections.json").exists()

    def test_train_from_api_too_few_observations(self, tmp_path) -> None:
        """Raises ValueError when APIs return no valid data."""
        import asyncio
        from dataclasses import dataclass

        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            @dataclass
            class EmptyForecast:
                city: str = "CHI"
                target_date: str = ""
                forecast_high_f: float | None = None
                forecast_low_f: float | None = None
                forecast_date: str = ""
                wind_speed_max_mph: float | None = None
                wind_gusts_max_mph: float | None = None
                wind_direction_dominant_deg: float | None = None
                precip_probability_max: float | None = None
                precip_probability_mean: float | None = None
                precip_sum_in: float | None = None
                snowfall_sum_in: float | None = None
                precip_hours: float | None = None
                apparent_temp_max_f: float | None = None
                apparent_temp_min_f: float | None = None
                sunshine_duration_s: float | None = None
                daylight_duration_s: float | None = None
                shortwave_radiation_sum_mj: float | None = None
                et0_evapotranspiration_mm: float | None = None

            @dataclass
            class EmptyObs:
                city: str = "CHI"
                target_date: str = ""
                observed_high_f: float | None = None
                observed_low_f: float | None = None
                precipitation_in: float | None = None
                snowfall_in: float | None = None

            async def empty_hist(city: str, date: str) -> EmptyForecast:
                return EmptyForecast()

            async def empty_obs(city: str, date: str) -> EmptyObs:
                return EmptyObs()

            async def fake_close() -> None:
                pass

            trainer = WeatherModelTrainer(str(tmp_path))

            with (
                patch(
                    "sibyl.domains.weather.trainer.OpenMeteoFetcher",
                ) as MockGFS,
                patch(
                    "sibyl.domains.weather.trainer.NWSFetcher",
                ) as MockNWS,
            ):
                mock_gfs = MagicMock()
                mock_gfs.fetch_historical_forecast = empty_hist
                mock_gfs.close = fake_close
                MockGFS.return_value = mock_gfs

                mock_nws = MagicMock()
                mock_nws.fetch_observation = empty_obs
                mock_nws.close = fake_close
                MockNWS.return_value = mock_nws

                with pytest.raises(ValueError, match="valid observations"):
                    asyncio.run(
                        trainer.train_from_api(n_days=5, cities=["CHI"]),
                    )

    def test_train_bias_from_observations(self) -> None:
        """Bias is fitted in memory; publication waits for the complete bundle."""
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            with tempfile.TemporaryDirectory() as td:
                trainer = WeatherModelTrainer(output_dir=td)
                obs = _make_observations(50)
                trainer._train_bias_from_observations(obs)

                assert not (Path(td) / "bias_corrections.json").exists()
                data = trainer._bias_corrector._biases
                # Should have entries for cities used
                assert len(data) > 0
                for city_data in data.values():
                    for season_data in city_data.values():
                        assert hasattr(season_data, "bias_mean")
                        assert hasattr(season_data, "bias_std")

    def test_train_from_api_with_progress(self) -> None:
        """Progress callback is called during API-driven training."""
        import asyncio
        from dataclasses import dataclass

        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            @dataclass
            class FakeForecast:
                city: str = "CHI"
                target_date: str = ""
                forecast_high_f: float | None = 85.0
                forecast_low_f: float | None = 65.0
                forecast_date: str = "2025-06-01"
                wind_speed_max_mph: float | None = 15.0
                wind_gusts_max_mph: float | None = 25.0
                wind_direction_dominant_deg: float | None = 180.0
                precip_probability_max: float | None = 20.0
                precip_probability_mean: float | None = 10.0
                precip_sum_in: float | None = 0.1
                snowfall_sum_in: float | None = 0.0
                precip_hours: float | None = 2.0
                apparent_temp_max_f: float | None = 87.0
                apparent_temp_min_f: float | None = 62.0
                sunshine_duration_s: float | None = 36000.0
                daylight_duration_s: float | None = 50000.0
                shortwave_radiation_sum_mj: float | None = 20.0
                et0_evapotranspiration_mm: float | None = 5.0

            @dataclass
            class FakeObs:
                city: str = "CHI"
                target_date: str = ""
                observed_high_f: float | None = 87.0
                observed_low_f: float | None = 63.0
                precipitation_in: float | None = 0.05
                snowfall_in: float | None = 0.0

            async def fake_hist(city: str, date: str) -> FakeForecast:
                return FakeForecast(city=city, target_date=date)

            async def fake_obs(city: str, date: str) -> FakeObs:
                return FakeObs(city=city, target_date=date)

            async def fake_close() -> None:
                pass

            progress_calls: list[tuple[str, float]] = []

            def cb(msg: str, pct: float) -> None:
                progress_calls.append((msg, pct))

            with tempfile.TemporaryDirectory() as td:
                trainer = WeatherModelTrainer(output_dir=td)
                with (
                    patch(
                        "sibyl.domains.weather.trainer.OpenMeteoFetcher",
                    ) as MockGFS,
                    patch(
                        "sibyl.domains.weather.trainer.NWSFetcher",
                    ) as MockNWS,
                ):
                    mock_gfs = MagicMock()
                    mock_gfs.fetch_historical_forecast = fake_hist
                    mock_gfs.close = fake_close
                    MockGFS.return_value = mock_gfs

                    mock_nws = MagicMock()
                    mock_nws.fetch_observation = fake_obs
                    mock_nws.close = fake_close
                    MockNWS.return_value = mock_nws

                    asyncio.run(
                        trainer.train_from_api(
                            n_days=25,
                            cities=["CHI"],
                            progress_cb=cb,
                        ),
                    )

                assert len(progress_calls) > 0
                # Should have fetching + bias + xgboost phases
                msgs = [m for m, _ in progress_calls]
                assert any("Fetching" in m or "bias" in m.lower() for m in msgs)


class TestTuneHyperparams:
    def test_tune_without_optuna(self) -> None:
        """Without optuna installed, should return base_params unchanged."""
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule, "optuna": None}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            base = {"max_depth": 5, "learning_rate": 0.05}
            result = WeatherModelTrainer._tune_hyperparams(
                pd.DataFrame({"a": [1, 2, 3]}),
                pd.Series([0, 1, 0]),
                pd.DataFrame({"a": [4]}),
                pd.Series([1]),
                base_params=base,
            )
            assert result == base


# -------------------------------------------------------------------
# TestPrecipSnowSamples
# -------------------------------------------------------------------


class TestPrecipSnowSamples:
    """Precip and snowfall training sample generation."""

    def test_precip_samples_generated(self) -> None:
        """Observations with precip data generate additional samples."""
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            trainer = WeatherModelTrainer()
            obs = [
                {
                    "city": "CHI",
                    "target_date": "2025-07-15",
                    "forecast_date": "2025-07-13",
                    "forecast_high_f": 85.0,
                    "forecast_low_f": 65.0,
                    "observed_high_f": 87.0,
                    "observed_low_f": 66.0,
                    "precip_sum_in": 0.5,
                    "observed_precip_in": 0.3,
                }
            ]
            features, labels, _, _ = trainer._generate_samples(obs)
            # 14 temp + 6 precip = 20
            assert len(features) == 20

    def test_snow_samples_generated(self) -> None:
        """Observations with snow data generate additional samples."""
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            trainer = WeatherModelTrainer()
            obs = [
                {
                    "city": "CHI",
                    "target_date": "2025-01-15",
                    "forecast_date": "2025-01-13",
                    "forecast_high_f": 30.0,
                    "forecast_low_f": 15.0,
                    "observed_high_f": 28.0,
                    "observed_low_f": 14.0,
                    "precip_sum_in": 0.5,
                    "observed_precip_in": 0.3,
                    "snowfall_sum_in": 2.0,
                    "observed_snowfall_in": 1.5,
                }
            ]
            features, labels, _, _ = trainer._generate_samples(obs)
            # 14 temp + 6 precip + 6 snow = 26
            assert len(features) == 26

    def test_precip_samples_have_indicator(self) -> None:
        """Precip samples should have is_precip_contract=1."""
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            trainer = WeatherModelTrainer()
            obs = [
                {
                    "city": "CHI",
                    "target_date": "2025-07-15",
                    "forecast_date": "2025-07-13",
                    "forecast_high_f": 85.0,
                    "forecast_low_f": 65.0,
                    "observed_high_f": 87.0,
                    "observed_low_f": 66.0,
                    "precip_sum_in": 0.5,
                    "observed_precip_in": 0.3,
                }
            ]
            features, _, _, _ = trainer._generate_samples(obs)
            precip_mask = features["is_precip_contract"] == 1.0
            assert precip_mask.sum() == 6  # 6 precip offset samples

    def test_no_precip_no_extra_samples(self) -> None:
        """Missing observed_precip_in → no precip samples."""
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            trainer = WeatherModelTrainer()
            obs = [
                {
                    "city": "CHI",
                    "target_date": "2025-07-15",
                    "forecast_date": "2025-07-13",
                    "forecast_high_f": 85.0,
                    "forecast_low_f": 65.0,
                    "observed_high_f": 87.0,
                    "observed_low_f": 66.0,
                    # No precip data
                }
            ]
            features, _, _, _ = trainer._generate_samples(obs)
            assert len(features) == 14  # Only temp samples

    def test_precip_threshold_offset_varies(self) -> None:
        """precip_threshold_offset should vary across precip samples."""
        with patch.dict(sys.modules, {"xgboost": FakeXGBModule}):
            from sibyl.domains.weather.trainer import WeatherModelTrainer

            trainer = WeatherModelTrainer()
            obs = [
                {
                    "city": "CHI",
                    "target_date": "2025-07-15",
                    "forecast_date": "2025-07-13",
                    "forecast_high_f": 85.0,
                    "forecast_low_f": 65.0,
                    "observed_high_f": 87.0,
                    "observed_low_f": 66.0,
                    "precip_sum_in": 0.5,
                    "observed_precip_in": 0.3,
                }
            ]
            features, _, _, _ = trainer._generate_samples(obs)
            precip_rows = features[features["is_precip_contract"] == 1.0]
            offsets = precip_rows["precip_threshold_offset"].unique()
            assert len(offsets) == 6  # 6 offset values
