"""gRPC model serving server.

Loads models from the Sibyl registry and serves predictions via gRPC.

Usage:
    python -m sibyl.serving.server --model-dir models/ --port 50051

Requires: ``pip install 'sibyl[serving]'``
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from sibyl.serving.model_loader import ModelHandle, ModelLoader

logger = logging.getLogger(__name__)

try:
    import grpc
    from grpc import aio as grpc_aio
except ImportError:
    grpc = None  # type: ignore[assignment]
    grpc_aio = None  # type: ignore[assignment]


def _check_grpc() -> None:
    if grpc is None:
        raise ImportError(
            "gRPC serving requires grpcio. Install with: pip install 'sibyl[serving]'"
        )


class ModelServingServer:
    """gRPC server for model predictions.

    Manages loaded models and handles prediction requests.
    This server has no __main__ entrypoint; see ``sibyl/serving/__init__.py``
    for the scaffold status and completion requirements.
    """

    def __init__(
        self,
        model_dir: str = "models",
        port: int = 50051,
        max_workers: int = 4,
        predict_timeout_seconds: float = 10.0,
    ) -> None:
        _check_grpc()
        self._model_dir = model_dir
        self._port = port
        self._max_workers = max_workers
        self._predict_timeout = predict_timeout_seconds
        self._loader = ModelLoader(model_dir)
        self._models: dict[str, ModelHandle] = {}  # "domain/name" -> handle
        self._server: Any = None

    def load_model(
        self,
        domain: str,
        model_name: str,
        version: str = "",
        device: str = "",
    ) -> bool:
        """Load a model into serving."""
        try:
            handle = self._loader.load_model(domain, model_name, version, device or "cpu")
            key = f"{domain}/{model_name}"
            self._models[key] = handle
            return True
        except Exception:
            logger.exception("Failed to load model %s/%s", domain, model_name)
            return False

    def unload_model(self, domain: str, model_name: str) -> bool:
        """Unload a model from serving."""
        key = f"{domain}/{model_name}"
        if key in self._models:
            del self._models[key]
            logger.info("Unloaded model %s", key)
            return True
        return False

    def predict(
        self,
        domain: str,
        model_name: str,
        features: list[float] | None = None,
        sequence: list[float] | None = None,
        lookback: int = 0,
        n_features: int = 0,
    ) -> float:
        """Run prediction on a loaded model.

        Raises ``TimeoutError`` if prediction exceeds ``predict_timeout_seconds``.
        """
        key = f"{domain}/{model_name}"
        handle = self._models.get(key)
        if handle is None:
            raise KeyError(f"Model not loaded: {key}")

        start = time.monotonic()
        result = handle.predict(features, sequence, lookback, n_features)
        elapsed = time.monotonic() - start

        if elapsed > self._predict_timeout:
            logger.error(
                "Prediction for %s took %.2fs (limit %.1fs)",
                key,
                elapsed,
                self._predict_timeout,
            )
            raise TimeoutError(
                f"Prediction for {key} took {elapsed:.2f}s, "
                f"exceeding {self._predict_timeout:.1f}s limit"
            )

        return result

    async def predict_async(
        self,
        domain: str,
        model_name: str,
        features: list[float] | None = None,
        sequence: list[float] | None = None,
        lookback: int = 0,
        n_features: int = 0,
    ) -> float:
        """Async prediction with ``asyncio.wait_for`` timeout.

        Useful in the gRPC async handler context.  Wraps the synchronous
        ``predict`` call and enforces the timeout via ``asyncio.wait_for``.
        """
        loop = asyncio.get_running_loop()
        try:
            return await asyncio.wait_for(
                loop.run_in_executor(
                    None,
                    lambda: self.predict(
                        domain, model_name, features, sequence, lookback, n_features
                    ),
                ),
                timeout=self._predict_timeout,
            )
        except TimeoutError:
            key = f"{domain}/{model_name}"
            logger.error(
                "Async prediction for %s timed out after %.1fs",
                key,
                self._predict_timeout,
            )
            raise TimeoutError(f"Prediction for {key} timed out after {self._predict_timeout:.1f}s")

    def ensemble_predict(
        self,
        expert_requests: list[dict[str, Any]],
    ) -> dict[str, float]:
        """Run multiple expert predictions in one call.

        Args:
            expert_requests: List of dicts with keys:
                domain, model_name, features/sequence, lookback, n_features

        Returns:
            Dict mapping "domain/model_name" to probability.
        """
        results: dict[str, float] = {}
        for req in expert_requests:
            key = f"{req['domain']}/{req['model_name']}"
            try:
                prob = self.predict(
                    domain=req["domain"],
                    model_name=req["model_name"],
                    features=req.get("features"),
                    sequence=req.get("sequence"),
                    lookback=req.get("lookback", 0),
                    n_features=req.get("n_features", 0),
                )
                results[key] = prob
            except Exception:
                logger.debug("Expert %s failed", key, exc_info=True)
        return results

    def list_models(self) -> list[dict[str, Any]]:
        """List all loaded models."""
        return [
            {
                "domain": h.domain,
                "model_name": h.model_name,
                "version": h.version,
                "device": h.device,
                "framework": h.framework,
                "load_time_ms": h.load_time_ms,
                "artifact_dir": h.artifact_dir,
                "status": "loaded",
            }
            for h in self._models.values()
        ]

    def health_check(self) -> dict[str, Any]:
        """Server health status."""
        gpu_used_mb = 0.0
        gpu_total_mb = 0.0
        device = "cpu"
        try:
            import torch

            if torch.cuda.is_available():
                device = torch.cuda.get_device_name(0)
                free, total = torch.cuda.mem_get_info()
                gpu_total_mb = total / (1024 * 1024)
                gpu_used_mb = (total - free) / (1024 * 1024)
        except Exception:
            pass

        return {
            "healthy": True,
            "models_loaded": len(self._models),
            "device": device,
            "gpu_memory_used_mb": gpu_used_mb,
            "gpu_memory_total_mb": gpu_total_mb,
        }
