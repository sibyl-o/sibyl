"""Tests for the gRPC model serving scaffold."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

if TYPE_CHECKING:
    from sibyl.serving.server import ModelServingServer

from sibyl.serving.client import ModelServingClient
from sibyl.serving.manifest import (
    DeviceRequirements,
    InputSpec,
    OutputSpec,
    ServingManifest,
)
from sibyl.serving.model_loader import ModelHandle, ModelLoader

# ---------------------------------------------------------------------------
# Manifest tests
# ---------------------------------------------------------------------------


class TestServingManifest:
    """Tests for ServingManifest save/load and config generation."""

    def test_manifest_save_load_roundtrip(self, tmp_path: Path) -> None:
        """Save then load a manifest — all fields should survive."""
        manifest = ServingManifest(
            model_name="tft",
            domain="crypto",
            version="v11",
            framework="pytorch",
            artifact_files=["model.pt", "config.json"],
            input_spec=InputSpec(
                input_type="sequence",
                lookback=30,
                n_features=31,
                feature_names=["feat_a", "feat_b"],
            ),
            output_spec=OutputSpec(output_type="probability", n_outputs=1),
            device_requirements=DeviceRequirements(
                min_vram_mb=512,
                preferred_device="cuda",
                supports_fp16=True,
                supports_cpu=True,
            ),
            metadata={"trained_on": "2026-03-10"},
        )
        path = tmp_path / "serving_manifest.json"
        manifest.save(path)
        loaded = ServingManifest.load(path)

        assert loaded.model_name == "tft"
        assert loaded.domain == "crypto"
        assert loaded.version == "v11"
        assert loaded.framework == "pytorch"
        assert loaded.artifact_files == ["model.pt", "config.json"]
        assert loaded.input_spec.input_type == "sequence"
        assert loaded.input_spec.lookback == 30
        assert loaded.input_spec.n_features == 31
        assert loaded.input_spec.feature_names == ["feat_a", "feat_b"]
        assert loaded.output_spec.output_type == "probability"
        assert loaded.output_spec.n_outputs == 1
        assert loaded.device_requirements.min_vram_mb == 512
        assert loaded.metadata == {"trained_on": "2026-03-10"}

    def test_manifest_defaults(self) -> None:
        """Default manifest values are sensible."""
        m = ServingManifest()
        assert m.model_name == ""
        assert m.domain == ""
        assert m.framework == "pytorch"
        assert m.input_spec.input_type == "features"
        assert m.input_spec.lookback == 0
        assert m.output_spec.n_outputs == 1
        assert m.device_requirements.preferred_device == "cuda"
        assert m.device_requirements.supports_cpu is True

    def test_manifest_to_triton_config(self) -> None:
        """to_triton_config() returns a valid Triton config dict."""
        m = ServingManifest(
            model_name="mamba",
            domain="crypto",
            framework="pytorch",
            input_spec=InputSpec(input_type="features", n_features=31),
            output_spec=OutputSpec(n_outputs=1),
            device_requirements=DeviceRequirements(preferred_device="cuda"),
        )
        cfg = m.to_triton_config()

        assert cfg["name"] == "crypto_mamba"
        assert cfg["platform"] == "pytorch_libtorch"
        assert cfg["max_batch_size"] == 32
        assert cfg["input"][0]["data_type"] == "TYPE_FP32"
        assert cfg["input"][0]["dims"] == [31]
        assert cfg["output"][0]["dims"] == [1]
        assert cfg["instance_group"][0]["kind"] == "KIND_GPU"

    def test_manifest_sequence_input(self) -> None:
        """Sequence input spec produces 2D dims in Triton config."""
        m = ServingManifest(
            model_name="tft",
            domain="crypto",
            input_spec=InputSpec(input_type="sequence", lookback=30, n_features=31),
        )
        cfg = m.to_triton_config()
        assert cfg["input"][0]["dims"] == [30, 31]

    def test_manifest_features_input(self) -> None:
        """Feature vector input spec produces 1D dims in Triton config."""
        m = ServingManifest(
            model_name="xgb",
            domain="nfl",
            framework="xgboost",
            input_spec=InputSpec(input_type="features", n_features=418),
            device_requirements=DeviceRequirements(preferred_device="cpu"),
        )
        cfg = m.to_triton_config()
        assert cfg["input"][0]["dims"] == [418]
        assert cfg["platform"] == "custom"
        assert cfg["instance_group"][0]["kind"] == "KIND_CPU"


# ---------------------------------------------------------------------------
# ModelLoader tests
# ---------------------------------------------------------------------------


class TestModelLoader:
    """Tests for ModelLoader and ModelHandle."""

    def test_model_loader_file_not_found(self, tmp_path: Path) -> None:
        """Raises FileNotFoundError for missing model directory."""
        loader = ModelLoader(str(tmp_path / "nonexistent"))
        with pytest.raises(FileNotFoundError, match="Model not found"):
            loader.load_model("crypto", "tft", "v99")

    def test_model_handle_predict_dispatch_xgboost(self) -> None:
        """ModelHandle routes xgboost framework to _predict_xgboost."""
        mock_model = MagicMock()
        mock_model.predict_proba.return_value = np.array([[0.3, 0.7]])

        handle = ModelHandle(
            model=mock_model,
            model_name="xgb",
            domain="nfl",
            version="v3",
            framework="xgboost",
        )
        result = handle.predict(features=[1.0, 2.0, 3.0])
        assert abs(result - 0.7) < 1e-6
        mock_model.predict_proba.assert_called_once()

    def test_model_handle_predict_dispatch_pytorch_features(self) -> None:
        """ModelHandle routes pytorch features to predict_proba."""
        mock_model = MagicMock()
        mock_model.predict_proba.return_value = 0.65

        handle = ModelHandle(
            model=mock_model,
            model_name="kan",
            domain="crypto",
            version="v11",
            framework="pytorch",
        )
        result = handle.predict(features=[1.0, 2.0])
        assert abs(result - 0.65) < 1e-6

    def test_model_handle_predict_dispatch_pytorch_sequence(self) -> None:
        """ModelHandle routes pytorch sequence to predict_single."""
        mock_model = MagicMock()
        mock_model.predict_single.return_value = 0.82

        handle = ModelHandle(
            model=mock_model,
            model_name="tft",
            domain="crypto",
            version="v11",
            framework="pytorch",
        )
        flat = [float(i) for i in range(30 * 5)]  # 30 steps x 5 features
        result = handle.predict(sequence=flat, lookback=30, n_features=5)
        assert abs(result - 0.82) < 1e-6
        mock_model.predict_single.assert_called_once()

    def test_model_handle_unknown_framework(self) -> None:
        """ModelHandle raises ValueError for unknown framework."""
        handle = ModelHandle(
            model=MagicMock(),
            model_name="test",
            domain="test",
            version="v1",
            framework="tensorflow",
        )
        with pytest.raises(ValueError, match="Unknown framework"):
            handle.predict(features=[1.0])


# ---------------------------------------------------------------------------
# Server tests
# ---------------------------------------------------------------------------


class TestModelServingServer:
    """Tests for ModelServingServer."""

    def _make_server(self) -> ModelServingServer:
        """Create a server with grpc mocked."""
        with patch("sibyl.serving.server.grpc", MagicMock()):
            from sibyl.serving.server import ModelServingServer

            return ModelServingServer(model_dir="models", port=50051)

    def test_server_init(self) -> None:
        """Server creates without error when grpc is available."""
        server = self._make_server()
        assert server._port == 50051
        assert server._models == {}

    def test_server_load_unload_model(self) -> None:
        """Load and unload a model via server."""
        server = self._make_server()
        # Manually inject a model handle
        mock_model = MagicMock()
        mock_model.predict_proba.return_value = np.array([[0.4, 0.6]])
        handle = ModelHandle(
            model=mock_model,
            model_name="xgb",
            domain="nfl",
            version="v3",
            framework="xgboost",
        )
        server._models["nfl/xgb"] = handle
        assert len(server._models) == 1

        result = server.unload_model("nfl", "xgb")
        assert result is True
        assert len(server._models) == 0

    def test_server_unload_missing_model(self) -> None:
        """Unloading a model that isn't loaded returns False."""
        server = self._make_server()
        assert server.unload_model("nfl", "nonexistent") is False

    def test_server_list_models_empty(self) -> None:
        """list_models returns empty list when no models loaded."""
        server = self._make_server()
        assert server.list_models() == []

    def test_server_health_check(self) -> None:
        """health_check returns a dict with required keys."""
        server = self._make_server()
        health = server.health_check()
        assert health["healthy"] is True
        assert health["models_loaded"] == 0
        assert "device" in health
        assert "gpu_memory_used_mb" in health
        assert "gpu_memory_total_mb" in health

    def test_server_predict_missing_model(self) -> None:
        """Predicting with an unloaded model raises KeyError."""
        server = self._make_server()
        with pytest.raises(KeyError, match="Model not loaded"):
            server.predict("crypto", "tft", features=[1.0])

    def test_server_ensemble_predict(self) -> None:
        """ensemble_predict aggregates results from loaded models."""
        server = self._make_server()

        # Load two fake models
        for name, prob in [("tft", 0.73), ("mamba", 0.68)]:
            mock_model = MagicMock()
            mock_model.predict_proba.return_value = prob
            handle = ModelHandle(
                model=mock_model,
                model_name=name,
                domain="crypto",
                version="v11",
                framework="pytorch",
            )
            server._models[f"crypto/{name}"] = handle

        results = server.ensemble_predict(
            [
                {"domain": "crypto", "model_name": "tft", "features": [1.0, 2.0]},
                {"domain": "crypto", "model_name": "mamba", "features": [1.0, 2.0]},
            ]
        )
        assert "crypto/tft" in results
        assert "crypto/mamba" in results
        assert abs(results["crypto/tft"] - 0.73) < 1e-6
        assert abs(results["crypto/mamba"] - 0.68) < 1e-6

    def test_server_ensemble_predict_skips_failures(self) -> None:
        """ensemble_predict skips models that raise exceptions."""
        server = self._make_server()
        # Only one model loaded
        mock_model = MagicMock()
        mock_model.predict_proba.return_value = 0.55
        handle = ModelHandle(
            model=mock_model,
            model_name="tft",
            domain="crypto",
            version="v11",
            framework="pytorch",
        )
        server._models["crypto/tft"] = handle

        results = server.ensemble_predict(
            [
                {"domain": "crypto", "model_name": "tft", "features": [1.0]},
                {"domain": "crypto", "model_name": "nonexistent", "features": [1.0]},
            ]
        )
        assert "crypto/tft" in results
        assert "crypto/nonexistent" not in results


# ---------------------------------------------------------------------------
# Client tests
# ---------------------------------------------------------------------------


class TestModelServingClient:
    """Tests for ModelServingClient."""

    def test_client_not_connected_returns_none(self) -> None:
        """predict returns None when client is not connected."""
        client = ModelServingClient()
        assert client.connected is False
        result = client.predict("crypto", "tft", features=[1.0])
        assert result is None

    def test_client_not_connected_ensemble_returns_empty(self) -> None:
        """ensemble_predict returns empty dict when not connected."""
        client = ModelServingClient()
        result = client.ensemble_predict(
            [
                {"domain": "crypto", "model_name": "tft", "features": [1.0]},
            ]
        )
        assert result == {}

    def test_client_not_connected_health_returns_none(self) -> None:
        """health_check returns None when not connected."""
        client = ModelServingClient()
        assert client.health_check() is None

    def test_client_not_connected_list_returns_empty(self) -> None:
        """list_models returns empty list when not connected."""
        client = ModelServingClient()
        assert client.list_models() == []

    def test_client_in_process_predict(self) -> None:
        """connect_to_server() + predict works with in-process server."""
        # Build an in-process server
        with patch("sibyl.serving.server.grpc", MagicMock()):
            from sibyl.serving.server import ModelServingServer

            server = ModelServingServer()

        mock_model = MagicMock()
        mock_model.predict_proba.return_value = 0.72
        handle = ModelHandle(
            model=mock_model,
            model_name="kan",
            domain="crypto",
            version="v11",
            framework="pytorch",
        )
        server._models["crypto/kan"] = handle

        client = ModelServingClient()
        client.connect_to_server(server)
        assert client.connected is True

        result = client.predict("crypto", "kan", features=[1.0, 2.0])
        assert result is not None
        assert abs(result - 0.72) < 1e-6

    def test_client_ensemble_predict(self) -> None:
        """ensemble_predict via in-process server returns all expert probs."""
        with patch("sibyl.serving.server.grpc", MagicMock()):
            from sibyl.serving.server import ModelServingServer

            server = ModelServingServer()

        for name, prob in [("tft", 0.73), ("mamba", 0.68), ("kan", 0.55)]:
            mock_model = MagicMock()
            mock_model.predict_proba.return_value = prob
            handle = ModelHandle(
                model=mock_model,
                model_name=name,
                domain="crypto",
                version="v11",
                framework="pytorch",
            )
            server._models[f"crypto/{name}"] = handle

        client = ModelServingClient()
        client.connect_to_server(server)

        results = client.ensemble_predict(
            [
                {"domain": "crypto", "model_name": "tft", "features": [1.0]},
                {"domain": "crypto", "model_name": "mamba", "features": [1.0]},
                {"domain": "crypto", "model_name": "kan", "features": [1.0]},
            ]
        )
        assert len(results) == 3
        assert abs(results["crypto/tft"] - 0.73) < 1e-6
        assert abs(results["crypto/mamba"] - 0.68) < 1e-6
        assert abs(results["crypto/kan"] - 0.55) < 1e-6

    def test_client_health_check_in_process(self) -> None:
        """health_check via in-process server returns health dict."""
        with patch("sibyl.serving.server.grpc", MagicMock()):
            from sibyl.serving.server import ModelServingServer

            server = ModelServingServer()

        client = ModelServingClient()
        client.connect_to_server(server)

        health = client.health_check()
        assert health is not None
        assert health["healthy"] is True
        assert health["models_loaded"] == 0

    def test_client_list_models_in_process(self) -> None:
        """list_models via in-process server returns loaded model info."""
        with patch("sibyl.serving.server.grpc", MagicMock()):
            from sibyl.serving.server import ModelServingServer

            server = ModelServingServer()

        handle = ModelHandle(
            model=MagicMock(),
            model_name="tft",
            domain="crypto",
            version="v11",
            framework="pytorch",
            device="cuda:0",
            load_time_ms=42,
        )
        server._models["crypto/tft"] = handle

        client = ModelServingClient()
        client.connect_to_server(server)

        models = client.list_models()
        assert len(models) == 1
        assert models[0]["model_name"] == "tft"
        assert models[0]["domain"] == "crypto"
        assert models[0]["status"] == "loaded"
        assert models[0]["device"] == "cuda:0"


# ---------------------------------------------------------------------------
# Config integration
# ---------------------------------------------------------------------------


class TestServingConfig:
    """Tests for ServingConfig in the config schema."""

    def test_serving_config_defaults(self) -> None:
        """ServingConfig has sensible defaults."""
        from sibyl.config.schema import ServingConfig

        cfg = ServingConfig()
        assert cfg.enabled is False
        assert cfg.server_address == "localhost:50051"
        assert cfg.timeout_seconds == 5.0
        assert cfg.retry_count == 2
        assert cfg.remote_experts == []

    def test_sibyl_config_has_serving(self) -> None:
        """SibylConfig includes serving field."""
        from sibyl.config.schema import SibylConfig

        cfg = SibylConfig()
        assert hasattr(cfg, "serving")
        assert cfg.serving.enabled is False
