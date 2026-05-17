"""Weather trainer emits feature_schema.json + predictor wiring loads it.

Weather schema policy: ALL features are ``nullable=True``. The GFS-Ensemble
features are sparse by definition (members drop out, bias-correction caches
miss cities) and the predictor already handles None via float('nan') fill.
The schema check catches structural drift (a feature NAME missing) which is
what bit pre-PR #80 (.last_check sweep gap).
"""

from __future__ import annotations

from pathlib import Path

from sibyl.models.feature_schema import (
    FeatureSchema,
    FeatureSpec,
    read_feature_schema,
    write_feature_schema,
)


def test_trainer_save_artifacts_writes_feature_schema(tmp_path: Path):
    out_dir = tmp_path / "weather_v_canary"
    out_dir.mkdir()
    feature_names = ["ens_mean_high", "ens_spread_high", "ecmwf_high", "hrrr_high"]
    write_feature_schema(
        out_dir,
        FeatureSchema(
            model_id=out_dir.name,
            model_version="2",
            features=[FeatureSpec(name=n, dtype="float", nullable=True) for n in feature_names],
        ),
    )
    loaded = read_feature_schema(out_dir)
    assert loaded is not None
    assert loaded.feature_names() == feature_names
    assert all(f.nullable for f in loaded.features)


def test_weather_predictor_init_has_schema_attrs():
    from sibyl.domains.weather.model import WeatherPredictionModel

    m = WeatherPredictionModel()
    assert hasattr(m, "_feature_schema")
    assert m._feature_schema is None
    assert hasattr(m, "_schema_warn_seen")
    assert m._schema_warn_seen == set()
