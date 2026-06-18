"""Tests for sibyl.domains.crypto.single_expert_predictor — v17 Phase 2.

Cover the load + predict contract:

* The wrapper reads ``train_meta.json`` to discover the architecture
  (the Phase-1 canonical path) and falls back to parsing ``model_id``
  when the sidecar is missing.
* Each of the five architectures dispatches to the right model class
  via ``SINGLE_EXPERT_SPEC``.
* ``predict()`` returns a probability + metadata containing
  ``model_id`` — this is the substrate that ``Signal.metadata`` needs
  for the tournament's per-challenger filter (PR #158).
* Failure modes: missing model dir, ``is_fitted=False``, unknown
  architecture, bad sequence shape.

The actual model classes are mocked so the tests never load torch
weights. The contract under test is the wrapper's wiring, not each
architecture's math.
"""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import numpy as np
import pytest

from sibyl.domains.crypto.rolling_calibration import ROLLING_SIDECAR
from sibyl.domains.crypto.single_expert_predictor import (
    SINGLE_EXPERT_SPEC,
    SUPPORTED_ARCHITECTURES,
    ModelNotTrainedError,
    SingleExpertPrediction,
    SingleExpertPredictor,
    stamp_signal_metadata,
)
from sibyl.learning.calibration import BayesianCalibrationTracker

# ── helpers ──────────────────────────────────────────────────────────


def _make_model_dir(
    *,
    models_root: Path,
    model_id: str,
    architecture: str,
    lookback: int = 30,
    write_meta: bool = True,
) -> Path:
    """Create a model_id/<subdir>/ layout under models_root.

    Mirrors what ``cohort_training.train_and_register`` lays down: an
    empty directory plus a ``config.json`` stub plus the optional
    ``train_meta.json`` sidecar at the parent.
    """
    spec = SINGLE_EXPERT_SPEC[architecture]
    model_dir = models_root / model_id / spec.subdir
    model_dir.mkdir(parents=True, exist_ok=True)
    (model_dir / "config.json").write_text(json.dumps({"lookback": lookback}))
    if write_meta:
        (models_root / model_id / "train_meta.json").write_text(
            json.dumps(
                {
                    "architecture": architecture,
                    "model_id": model_id,
                    "feature_cols": ["feat_a", "feat_b"],
                    "label_col": "label",
                    "train_kwargs": {"lookback": lookback, "n_epochs": 5},
                    "trained_at": "2026-05-17T00:00:00+00:00",
                }
            )
        )
    return model_dir


class _FakeModel:
    """Stand-in for any of the 5 architecture model classes.

    Returns a fixed probability so test assertions are deterministic.
    Exposes the same surface the wrapper depends on: ``is_fitted``,
    ``lookback`` (or ``config.lookback`` for WaveNet), ``predict_single``.
    """

    def __init__(self, *, lookback: int = 30, prob: float = 0.7, fitted: bool = True):
        self._lookback = lookback
        self._prob = prob
        self._fitted = fitted
        # WaveNet path
        self.config = type("Cfg", (), {"lookback": lookback})()

    @property
    def lookback(self) -> int:
        return self._lookback

    @property
    def is_fitted(self) -> bool:
        return self._fitted

    def predict_single(self, feature_sequence: np.ndarray) -> float:
        return self._prob


def _stub_loader_for(architecture: str, model: _FakeModel, monkeypatch) -> None:
    """Patch the relevant model module so ``Cls.load(path)`` returns ``model``."""
    spec = SINGLE_EXPERT_SPEC[architecture]
    fake_cls = MagicMock()
    fake_cls.load = MagicMock(return_value=model)

    # The wrapper does importlib.import_module(spec.module_path) +
    # getattr(mod, spec.class_name). The cleanest patch is to inject a
    # synthetic module so the import always returns a known object.
    fake_module = type(sys)("fake_module")  # bare module object
    setattr(fake_module, spec.class_name, fake_cls)

    real_import = importlib.import_module

    def fake_import(name: str, *a, **kw):
        if name == spec.module_path:
            return fake_module
        return real_import(name, *a, **kw)

    monkeypatch.setattr(importlib, "import_module", fake_import)


# ── spec sanity ──────────────────────────────────────────────────────


class TestSpec:
    def test_exactly_five_architectures(self):
        assert SUPPORTED_ARCHITECTURES == frozenset(
            {"tft", "mamba", "itransformer", "kan", "wavenet"}
        )

    def test_wavenet_uses_config_lookback(self):
        # WaveNet stores lookback on the config object; the spec must
        # mark this so the wrapper's _read_lookback dispatches correctly.
        assert SINGLE_EXPERT_SPEC["wavenet"].lookback_via_config is True

    def test_other_four_use_direct_lookback(self):
        for arch in ("tft", "mamba", "itransformer", "kan"):
            assert SINGLE_EXPERT_SPEC[arch].lookback_via_config is False


# ── construction + architecture detection ───────────────────────────


class TestArchitectureDetection:
    def test_reads_architecture_from_train_meta(self, tmp_path, monkeypatch):
        _make_model_dir(models_root=tmp_path, model_id="crypto_tft_v17", architecture="tft")
        _stub_loader_for("tft", _FakeModel(), monkeypatch)

        pred = SingleExpertPredictor(model_id="crypto_tft_v17", models_root=tmp_path)
        assert pred.architecture == "tft"

    def test_falls_back_to_model_id_parse(self, tmp_path, monkeypatch):
        # Lay out the model dir WITHOUT the train_meta sidecar; the
        # wrapper should still infer the architecture from the model_id.
        _make_model_dir(
            models_root=tmp_path,
            model_id="crypto_mamba_v17",
            architecture="mamba",
            write_meta=False,
        )
        _stub_loader_for("mamba", _FakeModel(), monkeypatch)

        pred = SingleExpertPredictor(model_id="crypto_mamba_v17", models_root=tmp_path)
        assert pred.architecture == "mamba"

    def test_explicit_architecture_overrides_detection(self, tmp_path, monkeypatch):
        # train_meta claims TFT, caller passes mamba → caller wins.
        _make_model_dir(models_root=tmp_path, model_id="crypto_tft_v17", architecture="tft")
        # Lay out a mamba subdir too so the load succeeds for the override.
        _make_model_dir(
            models_root=tmp_path,
            model_id="crypto_tft_v17",
            architecture="mamba",
            write_meta=False,
        )
        _stub_loader_for("mamba", _FakeModel(), monkeypatch)

        pred = SingleExpertPredictor(
            model_id="crypto_tft_v17",
            models_root=tmp_path,
            architecture="mamba",
        )
        assert pred.architecture == "mamba"

    def test_unknown_architecture_raises(self, tmp_path):
        with pytest.raises(KeyError, match="unknown architecture"):
            SingleExpertPredictor(
                model_id="crypto_xyz_v17",
                models_root=tmp_path,
                architecture="not_a_real_arch",
            )

    def test_unparseable_model_id_raises(self, tmp_path):
        # No train_meta, no 'crypto_X_v' convention → wrapper bails out.
        (tmp_path / "weird_model").mkdir()
        with pytest.raises(ValueError, match="cannot determine architecture"):
            SingleExpertPredictor(
                model_id="weird_model",
                models_root=tmp_path,
            )


# ── load failures ────────────────────────────────────────────────────


class TestLoadFailures:
    def test_missing_model_dir_raises(self, tmp_path, monkeypatch):
        # Only the train_meta is on disk, not the architecture subdir.
        (tmp_path / "crypto_tft_v17").mkdir()
        (tmp_path / "crypto_tft_v17" / "train_meta.json").write_text(
            json.dumps({"architecture": "tft", "model_id": "crypto_tft_v17"})
        )
        with pytest.raises(FileNotFoundError, match="model dir not found"):
            SingleExpertPredictor(model_id="crypto_tft_v17", models_root=tmp_path)

    def test_unfitted_model_raises_not_trained(self, tmp_path, monkeypatch):
        _make_model_dir(models_root=tmp_path, model_id="crypto_tft_v17", architecture="tft")
        _stub_loader_for("tft", _FakeModel(fitted=False), monkeypatch)
        with pytest.raises(ModelNotTrainedError):
            SingleExpertPredictor(model_id="crypto_tft_v17", models_root=tmp_path)


# ── predict ──────────────────────────────────────────────────────────


class TestPredict:
    def test_returns_probability_and_metadata(self, tmp_path, monkeypatch):
        _make_model_dir(
            models_root=tmp_path,
            model_id="crypto_tft_v17",
            architecture="tft",
            lookback=10,
        )
        _stub_loader_for("tft", _FakeModel(lookback=10, prob=0.72), monkeypatch)
        pred = SingleExpertPredictor(model_id="crypto_tft_v17", models_root=tmp_path)

        result = pred.predict(np.zeros((10, 3), dtype=np.float32))
        assert isinstance(result, SingleExpertPrediction)
        assert result.probability == pytest.approx(0.72)
        # The metadata that splices into Signal.metadata must include
        # model_id — this is the substrate the tournament needs.
        assert result.metadata["model_id"] == "crypto_tft_v17"
        assert result.metadata["architecture"] == "tft"
        assert result.metadata["cohort_version"] == "v17"
        assert result.lookback == 10

    def test_clamps_probability_to_unit_interval(self, tmp_path, monkeypatch):
        _make_model_dir(models_root=tmp_path, model_id="crypto_kan_v17", architecture="kan")
        # Out-of-range value should clamp.
        _stub_loader_for("kan", _FakeModel(prob=1.0001), monkeypatch)
        pred = SingleExpertPredictor(model_id="crypto_kan_v17", models_root=tmp_path)
        result = pred.predict(np.zeros((30, 3), dtype=np.float32))
        assert result.probability == 1.0

        _stub_loader_for("kan", _FakeModel(prob=-0.0001), monkeypatch)
        pred = SingleExpertPredictor(model_id="crypto_kan_v17", models_root=tmp_path)
        result = pred.predict(np.zeros((30, 3), dtype=np.float32))
        assert result.probability == 0.0

    def test_bad_sequence_shape_raises(self, tmp_path, monkeypatch):
        _make_model_dir(models_root=tmp_path, model_id="crypto_tft_v17", architecture="tft")
        _stub_loader_for("tft", _FakeModel(), monkeypatch)
        pred = SingleExpertPredictor(model_id="crypto_tft_v17", models_root=tmp_path)

        with pytest.raises(ValueError, match="must be 2D"):
            pred.predict(np.zeros((30,), dtype=np.float32))
        with pytest.raises(ValueError, match="must be 2D"):
            pred.predict(np.zeros((1, 30, 3), dtype=np.float32))

    def test_predict_batch(self, tmp_path, monkeypatch):
        _make_model_dir(models_root=tmp_path, model_id="crypto_tft_v17", architecture="tft")
        _stub_loader_for("tft", _FakeModel(prob=0.6), monkeypatch)
        pred = SingleExpertPredictor(model_id="crypto_tft_v17", models_root=tmp_path)

        batch = np.zeros((4, 30, 3), dtype=np.float32)
        out = pred.predict_batch(batch)
        assert len(out) == 4
        assert all(p.model_id == "crypto_tft_v17" for p in out)
        assert all(p.probability == pytest.approx(0.6) for p in out)

    def test_predict_batch_bad_shape_raises(self, tmp_path, monkeypatch):
        _make_model_dir(models_root=tmp_path, model_id="crypto_tft_v17", architecture="tft")
        _stub_loader_for("tft", _FakeModel(), monkeypatch)
        pred = SingleExpertPredictor(model_id="crypto_tft_v17", models_root=tmp_path)
        with pytest.raises(ValueError, match="must be 3D"):
            pred.predict_batch(np.zeros((30, 3), dtype=np.float32))


# ── wavenet lookback-via-config path ────────────────────────────────


class TestWaveNetLookback:
    def test_wavenet_reads_lookback_from_config(self, tmp_path, monkeypatch):
        _make_model_dir(
            models_root=tmp_path,
            model_id="crypto_wavenet_v17",
            architecture="wavenet",
            lookback=60,
        )
        # WaveNet model: lookback only on config.
        fake = _FakeModel(lookback=60, prob=0.55)
        _stub_loader_for("wavenet", fake, monkeypatch)

        pred = SingleExpertPredictor(model_id="crypto_wavenet_v17", models_root=tmp_path)
        assert pred.lookback == 60


# ── stamp_signal_metadata helper ─────────────────────────────────────


class TestStampSignalMetadata:
    def test_merges_into_existing_metadata(self, tmp_path, monkeypatch):
        _make_model_dir(models_root=tmp_path, model_id="crypto_mamba_v17", architecture="mamba")
        _stub_loader_for("mamba", _FakeModel(prob=0.65), monkeypatch)
        pred = SingleExpertPredictor(model_id="crypto_mamba_v17", models_root=tmp_path)
        result = pred.predict(np.zeros((30, 3), dtype=np.float32))

        signal_meta: dict[str, Any] = {"strategy_specific": "foo"}
        merged = stamp_signal_metadata(signal_meta, result)
        # Original keys preserved + prediction.metadata merged in.
        assert merged["strategy_specific"] == "foo"
        assert merged["model_id"] == "crypto_mamba_v17"
        assert merged["architecture"] == "mamba"
        # Mutates the input dict (documented behavior).
        assert merged is signal_meta

    def test_prediction_metadata_overrides_collision(self, tmp_path, monkeypatch):
        _make_model_dir(models_root=tmp_path, model_id="crypto_tft_v17", architecture="tft")
        _stub_loader_for("tft", _FakeModel(), monkeypatch)
        pred = SingleExpertPredictor(model_id="crypto_tft_v17", models_root=tmp_path)
        result = pred.predict(np.zeros((30, 3), dtype=np.float32))
        # Existing signal_metadata has a stale model_id; the splice
        # must overwrite it — that's the whole point of stamping.
        signal_meta = {"model_id": "stale_id"}
        merged = stamp_signal_metadata(signal_meta, result)
        assert merged["model_id"] == "crypto_tft_v17"


def _write_rolling_sidecar(model_dir, *, pred_prob=0.72, n=200, pos_rate=0.2):
    """Build a tracker where adjusted_prob(pred_prob) differs from pred_prob."""
    t = BayesianCalibrationTracker.from_observations(
        [pred_prob] * n, [1] * int(n * pos_rate) + [0] * (n - int(n * pos_rate))
    )
    t.save(model_dir / ROLLING_SIDECAR)
    return t


class TestRollingRecal:
    def _setup(self, tmp_path, monkeypatch, *, prob=0.72):
        md = _make_model_dir(
            models_root=tmp_path, model_id="crypto_tft_v17", architecture="tft", lookback=10
        )
        _stub_loader_for("tft", _FakeModel(lookback=10, prob=prob), monkeypatch)
        return md

    def test_shadow_by_default_records_but_does_not_emit(self, tmp_path, monkeypatch):
        md = self._setup(tmp_path, monkeypatch)
        tracker = _write_rolling_sidecar(md, pred_prob=0.72)
        monkeypatch.delenv("SIBYL_CRYPTO_ROLLING_RECAL", raising=False)
        pred = SingleExpertPredictor(model_id="crypto_tft_v17", models_root=tmp_path)
        r = pred.predict(np.zeros((10, 3), dtype=np.float32))
        # Emitted prob is UNCHANGED (static); the shadow value is recorded only.
        assert r.probability == pytest.approx(0.72)
        assert r.metadata["rolling_recal_applied"] is False
        assert r.metadata["rolling_adjusted_prob"] == pytest.approx(tracker.adjusted_prob(0.72))
        assert r.metadata["rolling_adjusted_prob"] < 0.4  # pulled toward the 0.2 empirical rate

    def test_applied_when_flag_set(self, tmp_path, monkeypatch):
        md = self._setup(tmp_path, monkeypatch)
        tracker = _write_rolling_sidecar(md, pred_prob=0.72)
        monkeypatch.setenv("SIBYL_CRYPTO_ROLLING_RECAL", "1")
        pred = SingleExpertPredictor(model_id="crypto_tft_v17", models_root=tmp_path)
        r = pred.predict(np.zeros((10, 3), dtype=np.float32))
        assert r.probability == pytest.approx(tracker.adjusted_prob(0.72))
        assert r.metadata["rolling_recal_applied"] is True
        assert r.metadata["calibrated_prob"] == pytest.approx(0.72)  # pre-rolling recorded

    def test_no_sidecar_is_noop(self, tmp_path, monkeypatch):
        self._setup(tmp_path, monkeypatch)
        monkeypatch.setenv("SIBYL_CRYPTO_ROLLING_RECAL", "1")  # on, but no sidecar → still no-op
        pred = SingleExpertPredictor(model_id="crypto_tft_v17", models_root=tmp_path)
        r = pred.predict(np.zeros((10, 3), dtype=np.float32))
        assert r.probability == pytest.approx(0.72)
        assert "rolling_adjusted_prob" not in r.metadata

    def test_corrupt_sidecar_failsoft(self, tmp_path, monkeypatch):
        md = self._setup(tmp_path, monkeypatch)
        (md / ROLLING_SIDECAR).write_text("{ not valid json")
        monkeypatch.setenv("SIBYL_CRYPTO_ROLLING_RECAL", "1")
        pred = SingleExpertPredictor(model_id="crypto_tft_v17", models_root=tmp_path)
        r = pred.predict(np.zeros((10, 3), dtype=np.float32))  # must not raise
        assert r.probability == pytest.approx(0.72)
        assert "rolling_adjusted_prob" not in r.metadata
