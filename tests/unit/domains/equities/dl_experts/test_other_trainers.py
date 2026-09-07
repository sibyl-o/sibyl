"""Parametrized smoke tests for the TFT/Mamba/KAN/ChronosLite equities trainers.

PatchTST has its own dedicated file (``test_patch_tst_trainer.py``); this file
covers the four remaining ports. Parametrized rather than four near-identical
files because all 5 trainers share the same train/persist/reload contract —
parametrization guarantees they stay aligned.

All tests require torch and run on CI/gmk; they skip on dev machines without
torch installed.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest

torch = pytest.importorskip("torch")

from sibyl.domains.equities.dl_experts._shared import (  # noqa: E402
    EquitiesDLExpertConfig,
    load_expert_checkpoint,
)
from sibyl.domains.equities.dl_experts.chronos_lite_trainer import (  # noqa: E402
    ChronosLiteEquitiesModel,
    ChronosLiteEquitiesTrainer,
)
from sibyl.domains.equities.dl_experts.kan_trainer import (  # noqa: E402
    KANEquitiesModel,
    KANEquitiesTrainer,
)
from sibyl.domains.equities.dl_experts.mamba_trainer import (  # noqa: E402
    MambaEquitiesModel,
    MambaEquitiesTrainer,
)
from sibyl.domains.equities.dl_experts.tft_trainer import (  # noqa: E402
    TFTEquitiesModel,
    TFTEquitiesTrainer,
)

# (expert_id, ModelClass, TrainerClass, train_kwargs)
# Per-expert architecture overrides keep the test models tiny so smoke runs in
# seconds.  Each ID maps 1-to-1 to its sibling-dir name in models/equities_v8d/.
_TRAINER_CASES: list[tuple[str, type, type, dict[str, Any]]] = [
    (
        "tft",
        TFTEquitiesModel,
        TFTEquitiesTrainer,
        {"hidden_dim": 16, "n_heads": 2, "n_layers": 1, "dropout": 0.0},
    ),
    (
        "mamba",
        MambaEquitiesModel,
        MambaEquitiesTrainer,
        # tiny d_inner/d_state to keep the SSM scan fast on CPU
        {
            "d_model": 16,
            "d_inner": 16,
            "d_state": 4,
            "n_layers": 1,
            "conv_kernel": 2,
            "dropout": 0.0,
        },
    ),
    (
        "kan",
        KANEquitiesModel,
        KANEquitiesTrainer,
        {"grid_size": 3, "spline_order": 2, "hidden_dims": [8], "dropout": 0.0},
    ),
    (
        "chronos_lite",
        ChronosLiteEquitiesModel,
        ChronosLiteEquitiesTrainer,
        {"d_model": 16, "n_heads": 2, "n_layers": 1, "dim_ff": 16, "dropout": 0.0},
    ),
]


@pytest.fixture
def cfg() -> EquitiesDLExpertConfig:
    """Tiny config so 2-epoch smoke training fits in seconds."""
    return EquitiesDLExpertConfig(
        lookback=20,
        horizon_days=5,
        n_epochs=2,
        patience=2,
        batch_size=32,
        val_frac=0.25,
    )


@pytest.mark.parametrize(
    ("expert_id", "model_cls", "trainer_cls", "train_kwargs"),
    _TRAINER_CASES,
    ids=[case[0] for case in _TRAINER_CASES],
)
class TestTrainerContract:
    """Each of the 4 ports must satisfy: predict-unfitted-raises, train+persist+reload."""

    def test_predict_unfitted_raises(
        self,
        expert_id: str,
        model_cls: type,
        trainer_cls: type,
        train_kwargs: dict[str, Any],
    ) -> None:
        # Construct the model with the test arch overrides at lookback=20.
        kwargs = {**train_kwargs, "input_dim": 4, "lookback": 20}
        model = model_cls(**kwargs)
        with pytest.raises(RuntimeError, match="has not been trained"):
            model.predict(np.zeros((3, 20, 4), dtype=np.float32))

    def test_train_persist_reload(
        self,
        expert_id: str,
        model_cls: type,
        trainer_cls: type,
        train_kwargs: dict[str, Any],
        cfg: EquitiesDLExpertConfig,
        tmp_path: Path,
        make_panel,
    ) -> None:
        panel, feature_cols = make_panel(n_tickers=5, n_days=180, n_features=4)
        trainer = trainer_cls()
        model = trainer.train(
            panel,
            feature_cols=feature_cols,
            config=cfg,
            **train_kwargs,
        )
        assert model.is_fitted

        rng = np.random.default_rng(7)
        synthetic_seq = rng.standard_normal(
            (10, cfg.lookback, len(feature_cols)),
        ).astype(np.float32)
        preds = model.predict(synthetic_seq)
        assert preds.shape == (10,)
        assert np.isfinite(preds).all()

        out_dir = tmp_path / expert_id
        trainer_cls.persist(model, out_dir, training_config=cfg)
        assert (out_dir / "model.pt").is_file()
        assert (out_dir / "config.json").is_file()
        config_loaded = json.loads((out_dir / "config.json").read_text())
        assert config_loaded["expert"] == expert_id
        assert config_loaded["fitted"] is True
        assert config_loaded["architecture"]["input_dim"] == len(feature_cols)
        assert config_loaded["architecture"]["lookback"] == cfg.lookback
        assert "training" in config_loaded
        assert config_loaded["training"]["horizon_days"] == cfg.horizon_days

        state_dict, loaded_config = load_expert_checkpoint(out_dir)
        reloaded = model_cls.from_checkpoint(state_dict, loaded_config)
        preds_reload = reloaded.predict(synthetic_seq)
        np.testing.assert_allclose(preds, preds_reload, rtol=1e-5, atol=1e-6)

    def test_persist_unfitted_raises(
        self,
        expert_id: str,
        model_cls: type,
        trainer_cls: type,
        train_kwargs: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        kwargs = {**train_kwargs, "input_dim": 4, "lookback": 20}
        model = model_cls(**kwargs)
        with pytest.raises(RuntimeError, match="unfitted"):
            trainer_cls.persist(model, tmp_path / expert_id)

    def test_too_few_sequences_raises(
        self,
        expert_id: str,
        model_cls: type,
        trainer_cls: type,
        train_kwargs: dict[str, Any],
        make_panel,
    ) -> None:
        panel, feature_cols = make_panel(n_tickers=1, n_days=20, n_features=4)
        trainer = trainer_cls()
        with pytest.raises(ValueError, match="sequences"):
            trainer.train(
                panel,
                feature_cols=feature_cols,
                config=EquitiesDLExpertConfig(
                    lookback=15,
                    horizon_days=3,
                    n_epochs=1,
                ),
                **train_kwargs,
            )


@pytest.mark.parametrize(
    ("expert_id", "model_cls", "trainer_cls", "train_kwargs"),
    _TRAINER_CASES,
    ids=[case[0] for case in _TRAINER_CASES],
)
class TestSharedCheckpointIntegrity:
    """CKPT-FU-2: weights-hash commit-marker checks on the SHARED
    ``save_expert_checkpoint``/``load_expert_checkpoint`` helper — one
    conversion in ``_shared.py`` covers all 5 equities DL-expert trainers."""

    def _train_and_persist(
        self,
        expert_id: str,
        model_cls: type,
        trainer_cls: type,
        train_kwargs: dict[str, Any],
        cfg: EquitiesDLExpertConfig,
        out_dir: Path,
        make_panel,
    ) -> None:
        panel, feature_cols = make_panel(n_tickers=5, n_days=180, n_features=4)
        trainer = trainer_cls()
        model = trainer.train(panel, feature_cols=feature_cols, config=cfg, **train_kwargs)
        assert model.is_fitted
        trainer_cls.persist(model, out_dir, training_config=cfg)

    def test_save_load_records_matching_hash(
        self,
        expert_id: str,
        model_cls: type,
        trainer_cls: type,
        train_kwargs: dict[str, Any],
        cfg: EquitiesDLExpertConfig,
        tmp_path: Path,
        make_panel,
    ) -> None:
        import hashlib

        out_dir = tmp_path / expert_id
        self._train_and_persist(
            expert_id, model_cls, trainer_cls, train_kwargs, cfg, out_dir, make_panel
        )

        config = json.loads((out_dir / "config.json").read_text())
        assert "weights_sha256" in config
        assert config["expert"] == expert_id

        actual = hashlib.sha256((out_dir / "model.pt").read_bytes()).hexdigest()
        assert config["weights_sha256"] == actual

        state_dict, loaded_config = load_expert_checkpoint(out_dir)
        assert loaded_config["expert"] == expert_id
        assert isinstance(state_dict, dict)

    def test_torn_pair_raises_checkpoint_integrity_error(
        self,
        expert_id: str,
        model_cls: type,
        trainer_cls: type,
        train_kwargs: dict[str, Any],
        cfg: EquitiesDLExpertConfig,
        tmp_path: Path,
        make_panel,
    ) -> None:
        import dataclasses

        from sibyl.atomic_io import CheckpointIntegrityError

        out_dir = tmp_path / expert_id
        self._train_and_persist(
            expert_id, model_cls, trainer_cls, train_kwargs, cfg, out_dir, make_panel
        )

        # Different random_state -> independently re-initialized weights, same
        # architecture (training is otherwise deterministic per random_state,
        # so re-running with the SAME seed would reproduce byte-identical
        # weights and defeat the tear below).
        other_cfg = dataclasses.replace(cfg, random_state=cfg.random_state + 1)
        other_dir = tmp_path / f"{expert_id}_other"
        self._train_and_persist(
            expert_id, model_cls, trainer_cls, train_kwargs, other_cfg, other_dir, make_panel
        )

        # Mixed-write window: NEW (different) weights land at the final path,
        # config.json (and the hash it recorded) is still the FIRST save's.
        (out_dir / "model.pt").write_bytes((other_dir / "model.pt").read_bytes())

        with pytest.raises(CheckpointIntegrityError):
            load_expert_checkpoint(out_dir)

    def test_legacy_artifact_without_hash_still_loads(
        self,
        expert_id: str,
        model_cls: type,
        trainer_cls: type,
        train_kwargs: dict[str, Any],
        cfg: EquitiesDLExpertConfig,
        tmp_path: Path,
        make_panel,
    ) -> None:
        out_dir = tmp_path / expert_id
        self._train_and_persist(
            expert_id, model_cls, trainer_cls, train_kwargs, cfg, out_dir, make_panel
        )

        config_path = out_dir / "config.json"
        config = json.loads(config_path.read_text())
        del config["weights_sha256"]
        config_path.write_text(json.dumps(config, indent=2))

        state_dict, loaded_config = load_expert_checkpoint(out_dir)
        assert loaded_config["expert"] == expert_id
        assert isinstance(state_dict, dict)
