"""Target corrections cannot relabel learned transforms from an older basis."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from sibyl.domains.weather.contract_geometry import WeatherTarget, clear_targets, register_market
from sibyl.domains.weather.data.bias_correction import BiasCorrector
from sibyl.domains.weather.data.openmeteo_fetcher import forecast_location_basis
from sibyl.domains.weather.model import WeatherPredictionModel
from sibyl.domains.weather.parser import WeatherContractParser

CID = "KXHIGHCHI-26JUN16-B75.5"


@pytest.fixture
def market():
    clear_targets()
    market = next(
        m
        for m in json.loads(
            (
                Path(__file__).parents[3] / "fixtures/weather/kalshi_chicago_20260616.json"
            ).read_text()
        )["markets"]
        if m["ticker"] == CID
    )
    register_market(market)
    yield market
    clear_targets()


def artifact(tmp_path, market):
    BiasCorrector().save(tmp_path / "bias_corrections.json")
    target = WeatherTarget.from_market(market)
    basis = {
        "station": target.station,
        "product": target.product,
        "metric": target.metric,
        "units": target.units,
        "geometry_version": target.version,
        "forecast_location_basis": forecast_location_basis(target.city),
    }
    manifest = {
        "version": "weather_artifact_basis_v1",
        "target_bases": [basis],
        "artifact_sha256": {
            "bias_corrections.json": hashlib.sha256(
                (tmp_path / "bias_corrections.json").read_bytes()
            ).hexdigest()
        },
    }
    (tmp_path / "weather_target_basis.json").write_text(json.dumps(manifest))
    return manifest


def predict(model):
    return model.predict_full(CID, WeatherContractParser().parse(CID), forecast_high_f=75.5)


def test_real_legacy_artifact_refuses_verified_target(market):
    path = Path(__file__).parents[4] / "models/weather_v2"
    model = WeatherPredictionModel(model_dir=str(path))
    result = predict(model)
    assert result["confidence"] == 0
    assert result["skip_reason"] == "incompatible_weather_artifact_basis"
    assert not model._prediction_cache
    assert not model._ladder_memo


def test_matching_manifest_serves_real_interval(tmp_path, market):
    artifact(tmp_path, market)
    result = predict(WeatherPredictionModel(model_dir=str(tmp_path)))
    assert result["confidence"] > 0
    assert result["probability"] == pytest.approx(
        WeatherTarget.from_market(market).normal_probability(75.5, 3.5)
    )
    assert result["artifact_basis_id"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("station", "KORD"),
        ("product", "weather_company_daily"),
        ("metric", "daily_low"),
        ("forecast_location_basis", "old-city-center"),
    ],
)
def test_mismatched_artifact_basis_refuses(tmp_path, market, field, value):
    manifest = artifact(tmp_path, market)
    manifest["target_bases"][0][field] = value
    (tmp_path / "weather_target_basis.json").write_text(json.dumps(manifest))
    assert predict(WeatherPredictionModel(model_dir=str(tmp_path)))["confidence"] == 0


def test_changed_or_uncovered_component_cannot_reuse_manifest(tmp_path, market):
    artifact(tmp_path, market)
    with (tmp_path / "bias_corrections.json").open("a") as f:
        f.write("\n")
    assert predict(WeatherPredictionModel(model_dir=str(tmp_path)))["confidence"] == 0


@pytest.mark.parametrize(
    "component,payload",
    [
        ("xgb_model.json", {}),
        ("feature_names.json", ["forecast_high_f"]),
        ("venn_abers.json", {"scores": [0.1], "labels": [0]}),
        ("beta_cal.json", {"a": 1, "b": -1, "c": 0}),
        ("feature_schema.json", {}),
        ("bayesian/posterior.json", {}),
    ],
)
def test_declared_component_must_load_before_target_admission(tmp_path, market, component, payload):
    manifest = artifact(tmp_path, market)
    component_path = tmp_path / component
    component_path.parent.mkdir(parents=True, exist_ok=True)
    component_path.write_text(json.dumps(payload))
    manifest["artifact_sha256"][component] = hashlib.sha256(component_path.read_bytes()).hexdigest()
    (tmp_path / "weather_target_basis.json").write_text(json.dumps(manifest))
    model = WeatherPredictionModel(model_dir=str(tmp_path))
    result = predict(model)
    assert result["confidence"] == 0
    assert result["skip_reason"] == "incompatible_weather_artifact_basis"
    # Existing fail-soft loading remains available only to legacy thresholds.
    legacy = "KXHIGH-26JUN16-CHI-T75"
    assert (
        model.predict_full(legacy, WeatherContractParser().parse(legacy), forecast_high_f=75.5)[
            "confidence"
        ]
        > 0
    )


@pytest.mark.parametrize(
    "broken", [None, "missing_features", "feature_count", "schema", "venn_unfitted", "beta_nan"]
)
def test_loaded_xgb_bundle_requires_usable_declared_components(tmp_path, market, broken):
    import numpy as np
    import xgboost as xgb

    manifest = artifact(tmp_path, market)
    # A real tiny model exercises loading and feature compatibility; no shipped
    # artifact or registry entry is changed by this test fixture.
    classifier = xgb.XGBClassifier(n_estimators=1, max_depth=1, n_jobs=1)
    classifier.fit(np.array([[60], [70], [80], [90]]), np.array([0, 0, 1, 1]))
    classifier.save_model(tmp_path / "xgb_model.json")
    if broken != "missing_features":
        features = ["forecast_high_f"]
        if broken == "feature_count":
            features.append("forecast_low_f")
        (tmp_path / "feature_names.json").write_text(json.dumps(features))
    if broken == "schema":
        (tmp_path / "feature_schema.json").write_text("{}")
    if broken == "venn_unfitted":
        from sibyl.learning.venn_abers import VennAbersCalibrator

        VennAbersCalibrator().save(tmp_path / "venn_abers.json")
    if broken == "beta_nan":
        (tmp_path / "beta_cal.json").write_text('{"a": NaN, "b": -1, "c": 0}')
    manifest["artifact_sha256"] = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in tmp_path.glob("*.json")
        if p.name != "weather_target_basis.json"
    }
    (tmp_path / "weather_target_basis.json").write_text(json.dumps(manifest))
    result = predict(WeatherPredictionModel(model_dir=str(tmp_path)))
    if broken is None:
        assert result["confidence"] > 0
        assert result["model_type"] == "weather_gfs+xgboost"
    else:
        assert result["confidence"] == 0
        assert result["skip_reason"] == "incompatible_weather_artifact_basis"


def test_compact_bayesian_updates_wait_for_durable_observation_identity(market):
    from sibyl.domains.weather.bayesian_update_subscriber import WeatherBayesianUpdateSubscriber
    from sibyl.domains.weather.settlement import resolve_markets
    from sibyl.learning.settlement_bus import SettlementEvent

    proof = resolve_markets({CID}, lambda _: {CID: market}).provenance[CID]
    event = SettlementEvent(
        contract_id=CID,
        predicted_prob=0.2,
        outcome=False,
        realized_pnl_cents=0,
        domain="weather",
        side="yes",
        realized_value=77.0,
        settled_at=datetime.now(UTC),
        **proof,
    )
    model = MagicMock()
    model.supports_weather_target.return_value = True
    model.get_cached_features.return_value = {
        "forecast_temp": 75.5,
        "season": "summer",
        "weather_target": proof["weather_target"],
    }
    expert = model._bayesian_expert
    expert.is_fitted = True
    plugin = MagicMock()
    plugin.get_parser.return_value = WeatherContractParser()
    sub = WeatherBayesianUpdateSubscriber(plugin, model, expert, save_every=0)
    sub._fetch_observation = MagicMock(side_effect=AssertionError("wrong product"))
    sub.on_settlement(event)
    expert.on_observation.assert_not_called()
    expert.save.assert_not_called()
    sub._fetch_observation.assert_not_called()
    for changes in (
        {},
        {"contract_id": "KXHIGHCHI-26JUN16-B77.5"},
        {"realized_source": None},
        {"weather_target": None},
        {"realized_value": None},
    ):
        expert.on_observation.reset_mock()
        sub.on_settlement(replace(event, **changes))
        expert.on_observation.assert_not_called()
    sub._fetch_observation.assert_not_called()
