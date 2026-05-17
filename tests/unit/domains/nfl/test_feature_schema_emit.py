"""NFL trainer emits feature_schema.json + predictor wiring loads it.

Mirrors tests/unit/domains/equities/test_feature_schema_emit.py — see that
file for the substrate-level rationale and the soft-fail policy.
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
    """Direct test on the writer path — driving an end-to-end NFL trainer
    would need a full season of nflfastR PBP (~3GB)."""
    out_dir = tmp_path / "nfl_v_canary"
    out_dir.mkdir()
    feature_names = ["home_elo", "away_elo", "home_qb_epa_l8", "weather_temp_f"]
    schema = FeatureSchema(
        model_id=out_dir.name,
        model_version="3",
        features=[FeatureSpec(name=n, dtype="float", nullable=True) for n in feature_names],
    )
    write_feature_schema(out_dir, schema)

    loaded = read_feature_schema(out_dir)
    assert loaded is not None
    assert loaded.feature_names() == feature_names
    assert all(f.nullable for f in loaded.features)


def test_nfl_predictor_init_has_schema_attrs():
    from sibyl.domains.nfl.model import NFLPredictionModel

    m = NFLPredictionModel("")
    assert hasattr(m, "_feature_schema")
    assert m._feature_schema is None
    assert hasattr(m, "_schema_warn_seen")
    assert m._schema_warn_seen == set()
