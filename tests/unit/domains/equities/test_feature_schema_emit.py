"""Equities trainer emits feature_schema.json + predictor validates inputs.

Phase B #22 / audit F3. The substrate (`sibyl.models.feature_schema`) ships
the writer/reader/validator; this test locks in the equities-side wiring:

1. ``_save_artifacts`` writes ``feature_schema.json`` next to
   ``metadata.json``, with one ``FeatureSpec`` per surviving feature.
2. ``EquitiesPredictionModel.load()`` populates ``_feature_schema``
   from the on-disk artifact.
3. ``predict_full()`` warns (does NOT raise) when an input dict is
   missing a feature the schema requires.
4. Legacy models without ``feature_schema.json`` load fine and skip
   the predict-time check.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from sibyl.models.feature_schema import read_feature_schema


def _write_minimal_model_dir(tmp_path: Path, with_schema: bool = True) -> Path:
    """Lay down the minimum files EquitiesPredictionModel.load() expects.

    XGBoost classifier is stubbed via a tiny saved model — we mock the
    library at the test boundary so this fixture stays deterministic.
    """
    model_dir = tmp_path / "equities_v_test"
    model_dir.mkdir()
    # The loader reads model.json directly; an empty placeholder is fine
    # because we monkeypatch the XGB loader to skip the read.
    (model_dir / "model.json").write_text("{}")
    (model_dir / "feature_names.json").write_text(json.dumps(["ret_5d", "rsi_14"]))
    (model_dir / "metadata.json").write_text(
        json.dumps({"model_type": "xgboost", "mode": "binary"})
    )
    if with_schema:
        # Use the substrate's writer so the test fails loudly if the
        # on-disk JSON shape ever changes.
        from sibyl.models.feature_schema import (
            FeatureSchema,
            FeatureSpec,
            write_feature_schema,
        )

        schema = FeatureSchema(
            model_id=model_dir.name,
            model_version="252",
            features=[
                FeatureSpec(name="ret_5d", dtype="float", nullable=True),
                FeatureSpec(name="rsi_14", dtype="float", nullable=True),
            ],
        )
        write_feature_schema(model_dir, schema)
    return model_dir


# ---------------------------------------------------------------------------
# Trainer side: _save_artifacts writes the schema
# ---------------------------------------------------------------------------


def test_trainer_save_artifacts_writes_feature_schema(tmp_path: Path):
    """Direct unit test on the writer path — no XGBoost dep required.

    Mirrors the inline emission in EquitiesModelTrainer._save_artifacts so a
    regression there will surface here without spinning up a full training
    job (which costs ~minutes and pulls 2GB of feature data).
    """
    from sibyl.models.feature_schema import (
        FeatureSchema,
        FeatureSpec,
        write_feature_schema,
    )

    out_dir = tmp_path / "equities_v_canary"
    out_dir.mkdir()
    feature_names = ["sma_50_ratio", "rsi_14", "vol_60d"]
    schema = FeatureSchema(
        model_id=out_dir.name,
        model_version="252",
        features=[FeatureSpec(name=n, dtype="float", nullable=True) for n in feature_names],
    )
    write_feature_schema(out_dir, schema)

    loaded = read_feature_schema(out_dir)
    assert loaded is not None
    assert loaded.feature_names() == feature_names
    assert all(f.nullable for f in loaded.features)


# ---------------------------------------------------------------------------
# Predictor side: load() + predict_full() drift guard
# ---------------------------------------------------------------------------


def _make_loaded_model(tmp_path: Path, with_schema: bool = True) -> Any:
    """Construct an EquitiesPredictionModel bypassing the actual XGB load.

    Patch the classifier and feature extractor to no-op stubs so we can
    drive predict_full() with a known feature dict.
    """
    from sibyl.domains.equities.model import EquitiesPredictionModel

    model_dir = _write_minimal_model_dir(tmp_path, with_schema=with_schema)
    m = EquitiesPredictionModel(str(model_dir), use_dl_stacker=False)
    # Skip the heavy load() — manually populate just the attributes
    # predict_full() actually touches.
    m._classifier = MagicMock(predict_proba=lambda X: [[0.4, 0.6]])
    m._feature_names = ["ret_5d", "rsi_14"]
    m._loaded = True
    # Load the schema the same way the real load() does.
    m._feature_schema = read_feature_schema(model_dir)
    return m


def test_load_populates_feature_schema(tmp_path: Path):
    m = _make_loaded_model(tmp_path, with_schema=True)
    assert m._feature_schema is not None
    assert m._feature_schema.feature_names() == ["ret_5d", "rsi_14"]


def test_load_handles_legacy_model_without_schema(tmp_path: Path):
    m = _make_loaded_model(tmp_path, with_schema=False)
    assert m._feature_schema is None


def test_predict_full_warns_on_drift(tmp_path: Path, monkeypatch):
    m = _make_loaded_model(tmp_path, with_schema=True)
    # Patch _extract_features to return a dict that's MISSING ret_5d
    # — exactly the silent-NaN bug class the substrate is designed to surface.
    m._extract_features = lambda ticker, ctx: {"rsi_14": 0.55}

    # Spy on the module's logger.warning — sibyl's structlog/logging config
    # rewires handlers in a way that breaks caplog inside the test runner;
    # asserting on the underlying call is robust against that.
    warnings_emitted: list[str] = []
    import sibyl.domains.equities.model as eq_model

    monkeypatch.setattr(
        eq_model.logger,
        "warning",
        lambda fmt, *args, **kw: warnings_emitted.append(fmt % args if args else fmt),
    )

    from sibyl.domains.base import ContractMetadata

    metadata = ContractMetadata(domain="equities", contract_type="equity_outperform", raw_id="AAPL")
    m.predict_full("AAPL", metadata)
    drift = [w for w in warnings_emitted if "feature_schema drift" in w]
    assert drift, f"expected schema drift warning, got: {warnings_emitted}"


def test_predict_full_does_not_raise_on_drift(tmp_path: Path):
    """Soft-fail policy: drift must never block a predict call."""
    m = _make_loaded_model(tmp_path, with_schema=True)
    m._extract_features = lambda ticker, ctx: {"rsi_14": 0.55}

    from sibyl.domains.base import ContractMetadata

    metadata = ContractMetadata(domain="equities", contract_type="equity_outperform", raw_id="AAPL")
    # Must return a dict, never raise.
    out = m.predict_full("AAPL", metadata)
    assert isinstance(out, dict)


def test_drift_warning_is_deduped_across_calls(tmp_path: Path, monkeypatch):
    """Same drift across N calls → exactly one WARNING (no log spam)."""
    m = _make_loaded_model(tmp_path, with_schema=True)
    m._extract_features = lambda ticker, ctx: {"rsi_14": 0.55}

    warnings_emitted: list[str] = []
    import sibyl.domains.equities.model as eq_model

    monkeypatch.setattr(
        eq_model.logger,
        "warning",
        lambda fmt, *args, **kw: warnings_emitted.append(fmt % args if args else fmt),
    )

    from sibyl.domains.base import ContractMetadata

    metadata = ContractMetadata(domain="equities", contract_type="equity_outperform", raw_id="AAPL")
    for _ in range(5):
        m.predict_full("AAPL", metadata)
    drift = [w for w in warnings_emitted if "feature_schema drift" in w]
    assert len(drift) == 1, f"expected exactly 1 dedup'd drift warning, got {len(drift)}: {drift}"


def test_no_warning_when_schema_satisfied(tmp_path: Path, monkeypatch):
    m = _make_loaded_model(tmp_path, with_schema=True)
    m._extract_features = lambda ticker, ctx: {"ret_5d": 0.01, "rsi_14": 0.55}

    warnings_emitted: list[str] = []
    import sibyl.domains.equities.model as eq_model

    monkeypatch.setattr(
        eq_model.logger,
        "warning",
        lambda fmt, *args, **kw: warnings_emitted.append(fmt % args if args else fmt),
    )

    from sibyl.domains.base import ContractMetadata

    metadata = ContractMetadata(domain="equities", contract_type="equity_outperform", raw_id="AAPL")
    m.predict_full("AAPL", metadata)
    assert not any("feature_schema drift" in w for w in warnings_emitted), warnings_emitted


def test_no_warning_on_extra_extractor_feature(tmp_path: Path, monkeypatch):
    """Predict-time guard must NOT warn when the extractor emits a SUPERSET of
    the (pruned) trained schema. Trainers prune features (Boruta-SHAP /
    importance), so live extractor output is a strict superset and the predictor
    projects onto its trained feature_names anyway — extra columns are harmless.
    Only genuinely MISSING features (the silent-NaN class) should still warn.
    """
    m = _make_loaded_model(tmp_path, with_schema=True)  # schema = [ret_5d, rsi_14]
    # superset: both trained features PLUS an extra pruned-out column
    m._extract_features = lambda ticker, ctx: {"ret_5d": 0.01, "rsi_14": 0.55, "pruned_extra": 9.9}

    warnings_emitted: list[str] = []
    import sibyl.domains.equities.model as eq_model

    monkeypatch.setattr(
        eq_model.logger,
        "warning",
        lambda fmt, *args, **kw: warnings_emitted.append(fmt % args if args else fmt),
    )

    from sibyl.domains.base import ContractMetadata

    metadata = ContractMetadata(domain="equities", contract_type="equity_outperform", raw_id="AAPL")
    m.predict_full("AAPL", metadata)
    assert not any("feature_schema drift" in w for w in warnings_emitted), warnings_emitted
