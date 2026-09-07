"""Tests for sibyl.domains.crypto.cohort_training — v17 Phase 1.

The trainers themselves are exercised by their own test files. These
tests cover the *dispatch + register* layer: that train_and_register
picks the right Trainer class, writes the model under the right path,
fills the registry entry correctly, and is idempotent on re-run.

We mock the Trainer class so the test never has to actually fit a
PyTorch model — that's an integration concern. The contract under
test here is the wiring shape.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest

from sibyl.domains.crypto.cohort_training import (
    ARCH_SPEC,
    SUPPORTED_ARCHITECTURES,
    default_model_id,
    train_and_register,
)
from sibyl.models.registry import ModelRegistry


@pytest.fixture
def registry(tmp_path: Path) -> ModelRegistry:
    """Empty JSON-backed registry under tmp_path.

    Explicitly forces backend="json" so SIBYL_REGISTRY_BACKEND=pg in the
    test environment (gmk production default) doesn't route to the live PG
    db — which already contains crypto_tft_v17 etc, causing idempotency
    tests to find the entry "already registered" on the first call and skip
    all training.
    """
    return ModelRegistry(path=tmp_path / "registry.json", backend="json")


@pytest.fixture
def sample_df() -> pd.DataFrame:
    """Minimal frame the dispatcher hands to the (mocked) trainer.

    Real trainers want timestamp + label + features, but since we mock
    trainer.train(...) the only requirement is that the helper passes
    these columns through unchanged.
    """
    return pd.DataFrame(
        {
            "as_of": pd.date_range("2026-01-01", periods=10, freq="h", tz="UTC"),
            "label": [0, 1] * 5,
            "feat_a": list(range(10)),
            "feat_b": [i * 0.5 for i in range(10)],
        }
    )


def _stub_trainer_class(spec_module: str, spec_class: str, monkeypatch):
    """Patch out the lazy-loaded trainer so train() returns a mock model.

    Returns the (mock_trainer_class, mock_trainer_instance, mock_model)
    triple so the test can assert on each layer.
    """
    mock_model = MagicMock()
    mock_model.save = MagicMock(
        side_effect=lambda path: (
            Path(path).mkdir(parents=True, exist_ok=True)
            or (Path(path) / "config.json").write_text("{}")
        )
    )
    mock_trainer = MagicMock()
    mock_trainer.train = MagicMock(return_value=mock_model)
    mock_trainer_cls = MagicMock(return_value=mock_trainer)

    import importlib

    real_import = importlib.import_module

    def fake_import(name: str, *a, **kw):
        module = real_import(name, *a, **kw)
        if name == spec_module:
            # Substitute just the trainer class on the real module.
            monkeypatch.setattr(module, spec_class, mock_trainer_cls)
        return module

    monkeypatch.setattr(importlib, "import_module", fake_import)
    return mock_trainer_cls, mock_trainer, mock_model


class TestDefaultModelId:
    def test_default_convention(self):
        assert default_model_id("tft") == "crypto_tft_v17"
        assert default_model_id("mamba") == "crypto_mamba_v17"

    def test_unknown_architecture_raises(self):
        with pytest.raises(KeyError):
            default_model_id("not_a_real_arch")

    def test_cohort_version_override(self):
        assert default_model_id("tft", cohort_version="v18") == "crypto_tft_v18"


class TestSupportedArchitectures:
    def test_exactly_five(self):
        assert SUPPORTED_ARCHITECTURES == frozenset(
            {"tft", "mamba", "itransformer", "kan", "wavenet"}
        )

    def test_arch_specs_match_supported(self):
        assert set(ARCH_SPEC.keys()) == SUPPORTED_ARCHITECTURES

    def test_each_spec_has_subdir(self):
        for arch, spec in ARCH_SPEC.items():
            assert spec.subdir == arch  # convention: subdir == architecture name


class TestDispatch:
    def test_tft_calls_tft_trainer(self, sample_df, registry, tmp_path, monkeypatch):
        cls, trainer, _model = _stub_trainer_class(
            "sibyl.domains.crypto.tft_trainer", "TFTTrainer", monkeypatch
        )
        train_and_register(
            architecture="tft",
            sample_df=sample_df,
            feature_cols=["feat_a", "feat_b"],
            output_root=tmp_path / "models",
            registry=registry,
        )
        cls.assert_called_once_with()
        trainer.train.assert_called_once()
        # The dispatcher should pass feature_cols and label_col through.
        kwargs = trainer.train.call_args.kwargs
        assert kwargs["feature_cols"] == ["feat_a", "feat_b"]
        assert kwargs["label_col"] == "label"

    def test_mamba_calls_mamba_trainer(self, sample_df, registry, tmp_path, monkeypatch):
        cls, _trainer, _model = _stub_trainer_class(
            "sibyl.domains.crypto.mamba_trainer", "MambaTrainer", monkeypatch
        )
        train_and_register(
            architecture="mamba",
            sample_df=sample_df,
            feature_cols=["feat_a"],
            output_root=tmp_path / "models",
            registry=registry,
        )
        cls.assert_called_once()

    def test_unknown_arch_raises_key_error(self, sample_df, registry, tmp_path):
        with pytest.raises(KeyError, match="unknown architecture"):
            train_and_register(
                architecture="not_a_real_arch",
                sample_df=sample_df,
                feature_cols=["feat_a"],
                output_root=tmp_path / "models",
                registry=registry,
            )


class TestRegistryEntry:
    def test_writes_experimental_entry(self, sample_df, registry, tmp_path, monkeypatch):
        _stub_trainer_class("sibyl.domains.crypto.tft_trainer", "TFTTrainer", monkeypatch)
        entry = train_and_register(
            architecture="tft",
            sample_df=sample_df,
            feature_cols=["feat_a", "feat_b"],
            output_root=tmp_path / "models",
            registry=registry,
        )
        assert entry.model_id == "crypto_tft_v17"
        assert entry.domain == "crypto"
        # Crucially: status MUST stay experimental — cohort members are
        # never auto-elevated past this until the tournament's strict
        # gate fires.
        assert entry.status == "experimental"
        assert entry.n_features == 2
        assert entry.features == ["feat_a", "feat_b"]
        # The entry is persisted in the registry.
        assert registry.get("crypto_tft_v17") is not None

    def test_writes_train_meta_sidecar(self, sample_df, registry, tmp_path, monkeypatch):
        _stub_trainer_class("sibyl.domains.crypto.tft_trainer", "TFTTrainer", monkeypatch)
        train_and_register(
            architecture="tft",
            sample_df=sample_df,
            feature_cols=["feat_a"],
            output_root=tmp_path / "models",
            registry=registry,
        )
        meta_path = tmp_path / "models" / "crypto_tft_v17" / "tft" / "train_meta.json"
        assert meta_path.is_file()
        meta = json.loads(meta_path.read_text())
        assert meta["architecture"] == "tft"
        assert meta["model_id"] == "crypto_tft_v17"
        assert meta["feature_cols"] == ["feat_a"]

    def test_hyperparams_recorded(self, sample_df, registry, tmp_path, monkeypatch):
        _stub_trainer_class("sibyl.domains.crypto.mamba_trainer", "MambaTrainer", monkeypatch)
        entry = train_and_register(
            architecture="mamba",
            sample_df=sample_df,
            feature_cols=["feat_a"],
            output_root=tmp_path / "models",
            registry=registry,
            train_kwargs={"n_epochs": 7, "batch_size": 12},
        )
        # Caller overrides win over spec defaults
        assert entry.hyperparams["n_epochs"] == 7
        assert entry.hyperparams["batch_size"] == 12
        # Spec default still present where not overridden
        assert entry.hyperparams["lookback"] == ARCH_SPEC["mamba"].default_lookback

    def test_parent_version_set(self, sample_df, registry, tmp_path, monkeypatch):
        _stub_trainer_class("sibyl.domains.crypto.kan_trainer", "KANTrainer", monkeypatch)
        entry = train_and_register(
            architecture="kan",
            sample_df=sample_df,
            feature_cols=["feat_a"],
            output_root=tmp_path / "models",
            registry=registry,
        )
        assert entry.parent_version == "crypto_v16b"


class TestIdempotency:
    def test_re_register_returns_existing(self, sample_df, registry, tmp_path, monkeypatch):
        cls, trainer, _model = _stub_trainer_class(
            "sibyl.domains.crypto.tft_trainer", "TFTTrainer", monkeypatch
        )
        first = train_and_register(
            architecture="tft",
            sample_df=sample_df,
            feature_cols=["feat_a"],
            output_root=tmp_path / "models",
            registry=registry,
        )
        # Second call: same model_id → no retrain, returns cached entry.
        second = train_and_register(
            architecture="tft",
            sample_df=sample_df,
            feature_cols=["feat_a"],
            output_root=tmp_path / "models",
            registry=registry,
        )
        assert trainer.train.call_count == 1
        assert second.model_id == first.model_id
        assert second.registered_at == first.registered_at

    def test_overwrite_retrains(self, sample_df, registry, tmp_path, monkeypatch):
        _cls, trainer, _model = _stub_trainer_class(
            "sibyl.domains.crypto.tft_trainer", "TFTTrainer", monkeypatch
        )
        train_and_register(
            architecture="tft",
            sample_df=sample_df,
            feature_cols=["feat_a"],
            output_root=tmp_path / "models",
            registry=registry,
        )
        train_and_register(
            architecture="tft",
            sample_df=sample_df,
            feature_cols=["feat_a"],
            output_root=tmp_path / "models",
            registry=registry,
            overwrite=True,
        )
        assert trainer.train.call_count == 2


class TestModelId:
    def test_custom_model_id_honored(self, sample_df, registry, tmp_path, monkeypatch):
        _stub_trainer_class("sibyl.domains.crypto.tft_trainer", "TFTTrainer", monkeypatch)
        entry = train_and_register(
            architecture="tft",
            sample_df=sample_df,
            feature_cols=["feat_a"],
            model_id="crypto_tft_v17_experimental",
            output_root=tmp_path / "models",
            registry=registry,
        )
        assert entry.model_id == "crypto_tft_v17_experimental"
        # Output dir reflects the custom id.
        assert (tmp_path / "models" / "crypto_tft_v17_experimental" / "tft").is_dir()


# ── E12: per-architecture beta calibration ──────────────────────────


class TestBetaCalibration:
    """train_and_register fits + persists a beta calibrator when cal set permits."""

    @pytest.fixture
    def cal_eligible_df(self) -> pd.DataFrame:
        """Frame large enough to clear MIN_CAL_SEQUENCES + dual-class.

        - 200 rows × cal_fraction 0.2 → 40 cal rows.
        - cal sequences with lookback=2 → 38 valid seqs (>= MIN_CAL_SEQUENCES=30).
        - Alternating labels in the cal slice guarantee both classes.
        """
        n = 200
        return pd.DataFrame(
            {
                "as_of": pd.date_range("2026-01-01", periods=n, freq="h", tz="UTC"),
                "label": [i % 2 for i in range(n)],
                "feat_a": list(range(n)),
                "feat_b": [i * 0.5 for i in range(n)],
            }
        )

    def test_writes_calibrator_when_cal_set_large_enough(
        self, cal_eligible_df, registry, tmp_path, monkeypatch
    ):
        _cls, _trainer, mock_model = _stub_trainer_class(
            "sibyl.domains.crypto.tft_trainer", "TFTTrainer", monkeypatch
        )
        # Mock returns balanced probabilities so BetaCalibrator.fit
        # has a non-degenerate optimization.
        import numpy as np

        def fake_predict_proba(X):
            n = len(X)
            return np.array([0.45 + 0.05 * (i % 3) for i in range(n)])

        mock_model.predict_proba = fake_predict_proba

        train_and_register(
            architecture="tft",
            sample_df=cal_eligible_df,
            feature_cols=["feat_a", "feat_b"],
            output_root=tmp_path / "models",
            registry=registry,
            train_kwargs={"lookback": 2},  # tiny so cal set produces 38 seqs
        )
        cal_path = tmp_path / "models" / "crypto_tft_v17" / "tft" / "beta_calibrator.json"
        assert cal_path.is_file(), (
            "beta_calibrator.json should be written when cal set has "
            ">= MIN_CAL_SEQUENCES and both classes present"
        )

        # Sidecar records the calibrator filename.
        meta = json.loads((cal_path.parent / "train_meta.json").read_text())
        assert meta["calibrator_path"] == "beta_calibrator.json"

    def test_skips_calibrator_when_cal_set_too_small(
        self, sample_df, registry, tmp_path, monkeypatch
    ):
        # Default sample_df has 10 rows. With cal_fraction 0.2 → 2 cal
        # rows. lookback=30 (default) → 0 valid sequences. Skip.
        _stub_trainer_class("sibyl.domains.crypto.tft_trainer", "TFTTrainer", monkeypatch)
        train_and_register(
            architecture="tft",
            sample_df=sample_df,
            feature_cols=["feat_a"],
            output_root=tmp_path / "models",
            registry=registry,
        )
        cal_path = tmp_path / "models" / "crypto_tft_v17" / "tft" / "beta_calibrator.json"
        assert not cal_path.exists()
        meta = json.loads((cal_path.parent / "train_meta.json").read_text())
        assert meta["calibrator_path"] is None

    def test_skips_calibrator_when_cal_set_single_class(self, registry, tmp_path, monkeypatch):
        # All cal labels = 1 → BetaCalibrator.fit would fail; helper skips.
        n = 200
        df = pd.DataFrame(
            {
                "as_of": pd.date_range("2026-01-01", periods=n, freq="h", tz="UTC"),
                # train portion mixed; cal portion (last 40) all 1.
                "label": ([0, 1] * 80) + [1] * 40,
                "feat_a": list(range(n)),
            }
        )
        _stub_trainer_class("sibyl.domains.crypto.tft_trainer", "TFTTrainer", monkeypatch)
        train_and_register(
            architecture="tft",
            sample_df=df,
            feature_cols=["feat_a"],
            output_root=tmp_path / "models",
            registry=registry,
            train_kwargs={"lookback": 2},
        )
        cal_path = tmp_path / "models" / "crypto_tft_v17" / "tft" / "beta_calibrator.json"
        assert not cal_path.exists()

    def test_train_sees_only_train_split(self, cal_eligible_df, registry, tmp_path, monkeypatch):
        # E12 requires the trainer to receive ONLY the train portion;
        # the calibrator is fit on a strictly held-out cal slice.
        _cls, trainer, _model = _stub_trainer_class(
            "sibyl.domains.crypto.tft_trainer", "TFTTrainer", monkeypatch
        )
        train_and_register(
            architecture="tft",
            sample_df=cal_eligible_df,
            feature_cols=["feat_a"],
            output_root=tmp_path / "models",
            registry=registry,
        )
        train_call_kwargs = trainer.train.call_args.kwargs
        train_df_passed = train_call_kwargs["df"]
        # 200 rows × 0.8 = 160 train rows.
        assert len(train_df_passed) == 160
        # Last as_of in train < first as_of in cal (temporal split).
        assert train_df_passed["as_of"].iloc[-1] < cal_eligible_df["as_of"].iloc[160]
