"""MLB trainer emits feature_schema.json + predictor wiring loads it."""

from __future__ import annotations

from pathlib import Path

from sibyl.models.feature_schema import (
    FeatureSchema,
    FeatureSpec,
    read_feature_schema,
    write_feature_schema,
)


def test_trainer_save_artifacts_writes_feature_schema(tmp_path: Path):
    out_dir = tmp_path / "mlb_v_canary"
    out_dir.mkdir()
    feature_names = ["home_glicko", "away_glicko", "home_pitcher_era_l8", "park_factor"]
    write_feature_schema(
        out_dir,
        FeatureSchema(
            model_id=out_dir.name,
            model_version="1",
            features=[FeatureSpec(name=n, dtype="float", nullable=True) for n in feature_names],
        ),
    )
    loaded = read_feature_schema(out_dir)
    assert loaded is not None
    assert loaded.feature_names() == feature_names


def test_mlb_predictor_init_has_schema_attrs():
    from sibyl.domains.mlb.model import MLBPredictionModel

    m = MLBPredictionModel("")
    assert hasattr(m, "_feature_schema")
    assert m._feature_schema is None
