"""Tests for sibyl.models.feature_schema (Phase B #22, audit F3)."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from sibyl.models.feature_schema import (
    ALLOWED_DTYPES,
    SCHEMA_NAME,
    SCHEMA_VERSION,
    FeatureSchema,
    FeatureSchemaError,
    FeatureSpec,
    read_feature_schema,
    write_feature_schema,
)

# ── FeatureSpec validation ────────────────────────────────────────


def test_feature_spec_requires_name():
    with pytest.raises(ValueError, match="name must be non-empty"):
        FeatureSpec(name="", dtype="float")


def test_feature_spec_rejects_unknown_dtype():
    with pytest.raises(ValueError, match="dtype must be one of"):
        FeatureSpec(name="x", dtype="float64")


def test_feature_spec_accepts_all_allowed_dtypes():
    for dt in ALLOWED_DTYPES:
        FeatureSpec(name="x", dtype=dt)  # no raise


# ── FeatureSchema validation ──────────────────────────────────────


def _schema(*features: tuple[str, str, bool]) -> FeatureSchema:
    """Helper: build schema from (name, dtype, nullable) tuples."""
    return FeatureSchema(
        model_id="test_v1",
        model_version="1",
        features=[FeatureSpec(name=n, dtype=d, nullable=nul) for n, d, nul in features],
    )


def test_schema_requires_model_id():
    with pytest.raises(ValueError, match="model_id must be non-empty"):
        FeatureSchema(model_id="", model_version="1", features=[])


def test_schema_rejects_duplicate_feature_names():
    with pytest.raises(ValueError, match="duplicate names"):
        FeatureSchema(
            model_id="x",
            model_version="1",
            features=[
                FeatureSpec(name="a", dtype="float"),
                FeatureSpec(name="a", dtype="int"),
            ],
        )


def test_schema_feature_names_in_order():
    s = _schema(("b", "float", False), ("a", "int", True), ("c", "bool", False))
    assert s.feature_names() == ["b", "a", "c"]


# ── validate() ────────────────────────────────────────────────────


def test_validate_passes_on_exact_match():
    s = _schema(("a", "float", False), ("b", "int", True))
    s.validate({"a": 1.5, "b": 7})  # no raise


def test_validate_fails_on_missing_feature():
    s = _schema(("a", "float", False), ("b", "int", True))
    with pytest.raises(FeatureSchemaError, match="missing feature"):
        s.validate({"a": 1.0})


def test_validate_fails_on_unknown_feature():
    s = _schema(("a", "float", False))
    with pytest.raises(FeatureSchemaError, match="unknown feature"):
        s.validate({"a": 1.0, "rogue": 2.0})


def test_validate_allows_unknown_when_flagged():
    # allow_unknown suppresses ONLY the extra-feature branch — used at predict
    # time, where the extractor emits a superset of the (pruned) trained schema.
    s = _schema(("a", "float", False))
    s.validate({"a": 1.0, "rogue": 2.0}, allow_unknown=True)  # no raise


def test_validate_allow_unknown_still_catches_missing():
    # allow_unknown must NOT mask a genuinely missing required feature — it
    # only relaxes the extra-feature check, never the missing-feature check.
    s = _schema(("a", "float", False), ("b", "int", False))
    with pytest.raises(FeatureSchemaError, match="missing feature"):
        s.validate({"b": 7}, allow_unknown=True)


def test_validate_fails_on_none_for_non_nullable():
    s = _schema(("a", "float", False))
    with pytest.raises(FeatureSchemaError, match="non-nullable but got None"):
        s.validate({"a": None})


def test_validate_passes_on_none_for_nullable():
    s = _schema(("a", "float", True))
    s.validate({"a": None})  # no raise


def test_validate_fails_on_nan_for_non_nullable():
    s = _schema(("a", "float", False))
    with pytest.raises(FeatureSchemaError, match="non-nullable but got NaN"):
        s.validate({"a": math.nan})


def test_validate_passes_on_nan_for_nullable():
    s = _schema(("a", "float", True))
    s.validate({"a": math.nan})  # no raise


def test_validate_truncates_missing_list_at_5():
    feats = [(f"f_{i}", "float", False) for i in range(20)]
    s = _schema(*feats)
    with pytest.raises(FeatureSchemaError) as exc_info:
        s.validate({})
    msg = str(exc_info.value)
    assert "20 missing" in msg
    assert "…" in msg


# ── to_dict / from_dict roundtrip ─────────────────────────────────


def test_to_dict_emits_expected_keys():
    s = _schema(("a", "float", False), ("b", "int", True))
    d = s.to_dict()
    assert d["model_id"] == "test_v1"
    assert d["model_version"] == "1"
    assert d["schema_version"] == SCHEMA_VERSION
    assert "written_at" in d
    assert len(d["features"]) == 2
    assert d["features"][0]["name"] == "a"
    assert d["features"][1]["nullable"] is True


def test_from_dict_roundtrip():
    s1 = _schema(("a", "float", False), ("b", "int", True))
    s2 = FeatureSchema.from_dict(s1.to_dict())
    assert s2.model_id == s1.model_id
    assert s2.feature_names() == s1.feature_names()
    assert all(
        (a.name, a.dtype, a.nullable) == (b.name, b.dtype, b.nullable)
        for a, b in zip(s1.features, s2.features)
    )


def test_from_dict_rejects_non_dict():
    with pytest.raises(ValueError, match="expected dict"):
        FeatureSchema.from_dict([])  # type: ignore[arg-type]


def test_from_dict_rejects_future_schema_version():
    with pytest.raises(ValueError, match="claims schema_version"):
        FeatureSchema.from_dict(
            {
                "schema_version": 99,
                "model_id": "x",
                "model_version": "1",
                "features": [],
            }
        )


def test_from_dict_handles_defaults_for_optional_fields():
    s = FeatureSchema.from_dict(
        {"model_id": "x", "model_version": "1", "features": [{"name": "a", "dtype": "int"}]}
    )
    assert s.features[0].nullable is False  # default
    assert s.schema_version == SCHEMA_VERSION


# ── write + read ─────────────────────────────────────────────────


def test_write_creates_dir_and_file(tmp_path: Path):
    s = _schema(("a", "float", False))
    out = write_feature_schema(tmp_path / "nested" / "models" / "x", s)
    assert out.is_file()
    assert out.name == SCHEMA_NAME


def test_write_is_atomic_via_tmp_rename(tmp_path: Path, monkeypatch):
    s = _schema(("a", "float", False))
    write_text_calls: list[str] = []
    real_write_text = Path.write_text

    def tracking(self: Path, *args, **kwargs):
        write_text_calls.append(self.name)
        return real_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", tracking)
    write_feature_schema(tmp_path, s)
    assert any(".tmp" in n for n in write_text_calls), (
        f"expected .tmp write, got: {write_text_calls}"
    )


def test_read_returns_none_when_absent(tmp_path: Path):
    assert read_feature_schema(tmp_path) is None


def test_read_roundtrip(tmp_path: Path):
    s1 = _schema(("a", "float", False), ("b", "int", True))
    write_feature_schema(tmp_path, s1)
    s2 = read_feature_schema(tmp_path)
    assert s2 is not None
    assert s2.feature_names() == s1.feature_names()


def test_read_raises_on_corrupt_json(tmp_path: Path):
    (tmp_path / SCHEMA_NAME).write_text("{not json")
    with pytest.raises(ValueError, match="unreadable"):
        read_feature_schema(tmp_path)


def test_read_raises_on_future_schema_version(tmp_path: Path):
    (tmp_path / SCHEMA_NAME).write_text(
        json.dumps({"schema_version": 99, "model_id": "x", "model_version": "1", "features": []})
    )
    with pytest.raises(ValueError, match="claims schema_version"):
        read_feature_schema(tmp_path)


def test_validate_on_round_tripped_schema(tmp_path: Path):
    """End-to-end: write → read → validate against real input dict."""
    s = _schema(("ticker", "str", False), ("ret_5d", "float", True))
    write_feature_schema(tmp_path, s)
    loaded = read_feature_schema(tmp_path)
    assert loaded is not None
    loaded.validate({"ticker": "AAPL", "ret_5d": 0.02})
    with pytest.raises(FeatureSchemaError):
        loaded.validate({"ticker": "AAPL"})
    loaded.validate({"ticker": "AAPL", "ret_5d": None})
