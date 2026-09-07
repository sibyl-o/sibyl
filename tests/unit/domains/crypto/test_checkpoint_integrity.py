"""Weights-hash commit-marker integrity checks for the dl-experts checkpoint blast radius.

Parametrized over the five ORIGINAL crypto sequence models (TFT, Mamba,
iTransformer, KAN, WaveNet — PR #2101) plus five more swept onto the same
``atomic_checkpoint_save`` pattern by CKPT-FU-2 (FinCast, Diffusion,
ChronosLite, PatchTST, GNN): torch weights ``.pt`` + ``config.json`` sidecar
carrying ``weights_sha256``.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest

torch = pytest.importorskip("torch")

from sibyl.atomic_io import CheckpointIntegrityError  # noqa: E402
from sibyl.domains.crypto.chronos_lite import ChronosLiteModel  # noqa: E402
from sibyl.domains.crypto.diffusion_model import DiffusionConfig, DiffusionForecaster  # noqa: E402
from sibyl.domains.crypto.fincast_expert import FinCastConfig, FinCastExpert  # noqa: E402
from sibyl.domains.crypto.gnn_model import GNNConfig, GNNCryptoModel  # noqa: E402
from sibyl.domains.crypto.itransformer_model import ITransformerModel  # noqa: E402
from sibyl.domains.crypto.kan_model import KANModel  # noqa: E402
from sibyl.domains.crypto.mamba_model import MambaCryptoModel  # noqa: E402
from sibyl.domains.crypto.patch_tst_model import PatchTSTModel  # noqa: E402
from sibyl.domains.crypto.tft_model import TFTCryptoModel  # noqa: E402
from sibyl.domains.crypto.wavenet_model import WaveNetConfig, WaveNetCryptoModel  # noqa: E402


def _make_tft() -> tuple[Any, str]:
    model = TFTCryptoModel(input_dim=10, lookback=20, hidden_dim=32)
    model._fitted = True
    return model, "tft_model.pt"


def _make_mamba() -> tuple[Any, str]:
    model = MambaCryptoModel(
        input_dim=10, lookback=8, d_model=16, d_inner=32, d_state=4, n_layers=2
    )
    model._fitted = True
    return model, "mamba_model.pt"


def _make_itransformer() -> tuple[Any, str]:
    model = ITransformerModel(input_dim=5, lookback=4, d_model=16, n_heads=2, n_layers=1)
    model._fitted = True
    return model, "itransformer_model.pt"


def _make_kan() -> tuple[Any, str]:
    model = KANModel(input_dim=5, lookback=6, grid_size=3, hidden_dims=[16, 8])
    model._fitted = True
    return model, "kan.pt"


def _make_wavenet() -> tuple[Any, str]:
    cfg = WaveNetConfig(lookback=30, residual_channels=8, skip_channels=8, n_blocks=1, n_layers=2)
    model = WaveNetCryptoModel(input_dim=10, config=cfg)
    model._fitted = True
    return model, "wavenet.pt"


def _make_fincast() -> tuple[Any, str]:
    cfg = FinCastConfig(lookback=10, d_model=16, n_heads=2, n_layers=1, d_ff=32)
    model = FinCastExpert(input_dim=5, config=cfg)
    model._fitted = True
    return model, "fincast.pt"


def _make_diffusion() -> tuple[Any, str]:
    cfg = DiffusionConfig(
        lookback=10,
        hidden_dim=16,
        n_gru_layers=1,
        n_diffusion_steps=10,
        n_inference_steps=5,
        n_samples=3,
    )
    model = DiffusionForecaster(input_dim=5, config=cfg)
    model._fitted = True
    return model, "diffusion.pt"


def _make_chronos_lite() -> tuple[Any, str]:
    model = ChronosLiteModel(
        lookback=16, n_channels=5, d_model=32, n_heads=2, n_layers=1, dim_ff=32
    )
    model._fitted = True
    return model, "chronos_lite.pt"


def _make_patch_tst() -> tuple[Any, str]:
    model = PatchTSTModel(
        input_dim=10, lookback=6, patch_size=3, d_model=16, n_heads=2, n_layers=1, d_ff=32
    )
    model._fitted = True
    return model, "patch_tst_model.pt"


def _make_gnn_crypto() -> tuple[Any, str]:
    cfg = GNNConfig(
        lookback=10,
        n_assets=3,
        hidden_dim=8,
        n_gnn_layers=1,
        n_temporal_layers=1,
        dropout=0.0,
        learn_adjacency=True,
        node_embed_dim=4,
        asset_names=["BTC", "ETH", "SOL"],
    )
    model = GNNCryptoModel(input_dim=5, config=cfg)
    model._fitted = True
    return model, "gnn_model.pt"


# name -> (factory, model class)
_FACTORIES: dict[str, tuple[Any, Any]] = {
    "tft": (_make_tft, TFTCryptoModel),
    "mamba": (_make_mamba, MambaCryptoModel),
    "itransformer": (_make_itransformer, ITransformerModel),
    "kan": (_make_kan, KANModel),
    "wavenet": (_make_wavenet, WaveNetCryptoModel),
    "fincast": (_make_fincast, FinCastExpert),
    "diffusion": (_make_diffusion, DiffusionForecaster),
    "chronos_lite": (_make_chronos_lite, ChronosLiteModel),
    "patch_tst": (_make_patch_tst, PatchTSTModel),
    "gnn_crypto": (_make_gnn_crypto, GNNCryptoModel),
}


@pytest.mark.parametrize("name", sorted(_FACTORIES))
class TestCheckpointIntegrity:
    def test_save_load_roundtrip_records_matching_hash(self, name: str, tmp_path: Path) -> None:
        factory, model_cls = _FACTORIES[name]
        model, weights_name = factory()

        save_dir = tmp_path / name
        model.save(str(save_dir))

        config = json.loads((save_dir / "config.json").read_text())
        assert "weights_sha256" in config

        actual = hashlib.sha256((save_dir / weights_name).read_bytes()).hexdigest()
        assert config["weights_sha256"] == actual

        loaded = model_cls.load(str(save_dir))
        assert loaded.is_fitted

    def test_torn_pair_raises_checkpoint_integrity_error(self, name: str, tmp_path: Path) -> None:
        """.pt swapped for a DIFFERENT valid checkpoint, config.json left from the first save."""
        factory, model_cls = _FACTORIES[name]
        model, weights_name = factory()
        other_model, _ = factory()  # independently re-initialized weights, same architecture

        save_dir = tmp_path / name
        model.save(str(save_dir))

        other_save_dir = tmp_path / f"{name}_other"
        other_model.save(str(other_save_dir))

        # Simulate the mixed-write window: NEW (different) weights land at the final
        # path, but config.json (and the hash it recorded) is still the FIRST save's.
        (save_dir / weights_name).write_bytes((other_save_dir / weights_name).read_bytes())

        with pytest.raises(CheckpointIntegrityError):
            model_cls.load(str(save_dir))

    def test_legacy_artifact_without_hash_still_loads(self, name: str, tmp_path: Path) -> None:
        """Back-compat: an artifact saved before weights_sha256 existed loads unchanged."""
        factory, model_cls = _FACTORIES[name]
        model, _weights_name = factory()

        save_dir = tmp_path / name
        model.save(str(save_dir))

        config_path = save_dir / "config.json"
        config = json.loads(config_path.read_text())
        del config["weights_sha256"]
        config_path.write_text(json.dumps(config, indent=2))

        loaded = model_cls.load(str(save_dir))
        assert loaded.is_fitted


class TestWavenetCrashDuringSave:
    """Crash-during-save (iv): one representative model, per the brief."""

    def test_crash_mid_save_preserves_prior_good_artifact(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        model, weights_name = _make_wavenet()

        save_dir = tmp_path / "wavenet_crash"
        model.save(str(save_dir))  # existing good artifact

        original_pt = (save_dir / weights_name).read_bytes()
        original_config = (save_dir / "config.json").read_text()

        def _garbage_torch_save(_obj: object, f: object, *_a: object, **_kw: object) -> None:
            # atomic_torch_save hands torch.save the OPEN tmp file object
            f.write(b"garbage-mid-write-not-a-real-checkpoint")  # type: ignore[attr-defined]
            raise RuntimeError("simulated OOM-kill mid torch.save")

        monkeypatch.setattr(torch, "save", _garbage_torch_save)

        with pytest.raises(RuntimeError, match="simulated OOM-kill"):
            model.save(str(save_dir))

        # Per-file atomicity: the crash never reached os.replace, so the ORIGINAL
        # .pt and config.json are untouched, and no stray tmp file remains.
        assert (save_dir / weights_name).read_bytes() == original_pt
        assert (save_dir / "config.json").read_text() == original_config
        assert {p.name for p in save_dir.iterdir()} == {weights_name, "config.json"}

        loaded = WaveNetCryptoModel.load(str(save_dir))
        assert loaded.is_fitted


class TestConfigFirstOrdering:
    """The review's order-inversion guarantee: a crash BETWEEN the config
    commit and the weights rename must fail loud at load — even when the
    predecessor was a legacy hashless artifact (the config-last ordering's
    one silent window)."""

    def test_crash_between_commits_over_legacy_artifact_fails_loud(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import json as _json
        import os as _os

        from sibyl.atomic_io import CheckpointIntegrityError

        model, weights_name = _make_wavenet()
        save_dir = tmp_path / "wavenet_legacy_transition"
        model.save(str(save_dir))

        # Regress the artifact to LEGACY form: strip the hash.
        cfg_path = save_dir / "config.json"
        meta = _json.loads(cfg_path.read_text())
        meta.pop("weights_sha256")
        cfg_path.write_text(_json.dumps(meta, indent=2))
        type(model).load(str(save_dir))  # legacy loads fine

        # Second save with different weights; the WEIGHTS rename is the one
        # that fails (config's own rename passes) — the crash window between
        # the two commits.
        model2, _ = _make_wavenet()  # unseeded torch init: fresh random weights
        real_replace = _os.replace

        def _fail_weights_rename(src: str, dst: str) -> None:
            if str(dst).endswith(".pt"):
                raise OSError("simulated crash before the weights rename")
            real_replace(src, dst)

        monkeypatch.setattr(_os, "replace", _fail_weights_rename)
        with pytest.raises(OSError, match="simulated crash"):
            model2.save(str(save_dir))
        monkeypatch.undo()

        # New hash-bearing config + OLD weights: must be LOUD, never legacy.
        with pytest.raises(CheckpointIntegrityError):
            type(model).load(str(save_dir))


class TestGNNCryptoAdjInitResidual:
    """Panel HIGH follow-up: gnn_crypto's adj_init.npy RESIDUAL is a numpy
    (not torch) extra file, and it's OPTIONAL (only written when
    ``_net._adj_init`` is set) -- the parametrized ``gnn_crypto`` factory
    above never sets it, so this dedicated class covers the residual
    specifically, with a model that has one."""

    def _make_model_with_adj_init(self) -> GNNCryptoModel:
        model, _ = _make_gnn_crypto()
        model._net.set_adj_init(np.eye(3, dtype=np.float32))
        return model

    def test_save_load_records_matching_hash(self, tmp_path: Path) -> None:
        model = self._make_model_with_adj_init()
        save_dir = tmp_path / "gnn_crypto"
        model.save(str(save_dir))

        config = json.loads((save_dir / "config.json").read_text())
        assert "adj_init_sha256" in config

        actual = hashlib.sha256((save_dir / "adj_init.npy").read_bytes()).hexdigest()
        assert config["adj_init_sha256"] == actual

        loaded = GNNCryptoModel.load(str(save_dir))
        assert loaded.is_fitted

    def test_torn_residual_raises_checkpoint_integrity_error(self, tmp_path: Path) -> None:
        """A crash between the residual write and the pair commit must fail
        loud too, not just a torn PRIMARY. Corrupts the residual's bytes
        directly (flip the last byte) -- guarantees a hash mismatch with
        zero dependence on training randomness/determinism.
        """
        model = self._make_model_with_adj_init()
        save_dir = tmp_path / "gnn_crypto"
        model.save(str(save_dir))

        residual_path = save_dir / "adj_init.npy"
        original = residual_path.read_bytes()
        residual_path.write_bytes(original[:-1] + bytes([original[-1] ^ 0xFF]))

        with pytest.raises(CheckpointIntegrityError):
            GNNCryptoModel.load(str(save_dir))

    def test_legacy_residual_without_hash_still_loads(self, tmp_path: Path) -> None:
        """Back-compat: an artifact saved before adj_init_sha256 existed
        (but WITH weights_sha256 for the primary) still loads."""
        model = self._make_model_with_adj_init()
        save_dir = tmp_path / "gnn_crypto"
        model.save(str(save_dir))

        config_path = save_dir / "config.json"
        config = json.loads(config_path.read_text())
        del config["adj_init_sha256"]
        config_path.write_text(json.dumps(config, indent=2))

        loaded = GNNCryptoModel.load(str(save_dir))
        assert loaded.is_fitted
