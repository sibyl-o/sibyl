"""Load trained models from local artifacts for serving."""

from __future__ import annotations

import gc
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class ModelHandle:
    """Wrapper around a loaded model with predict dispatch."""

    model: Any
    model_name: str
    domain: str
    version: str
    framework: str  # "pytorch", "xgboost"
    device: str = "cpu"
    load_time_ms: int = 0
    artifact_dir: str = ""

    def predict(
        self,
        features: list[float] | None = None,
        sequence: list[float] | None = None,
        lookback: int = 0,
        n_features: int = 0,
    ) -> float:
        """Dispatch prediction to the underlying model."""
        if self.framework == "xgboost":
            return self._predict_xgboost(features or [])
        elif self.framework == "pytorch":
            if sequence is not None and lookback > 0:
                return self._predict_sequence(sequence, lookback, n_features)
            return self._predict_features(features or [])
        raise ValueError(f"Unknown framework: {self.framework}")

    def _predict_xgboost(self, features: list[float]) -> float:
        """XGBoost prediction."""
        import numpy as np

        arr = np.array([features], dtype=np.float32)
        proba = self.model.predict_proba(arr)
        return float(proba[0][1]) if proba.ndim > 1 else float(proba[0])

    def _predict_features(self, features: list[float]) -> float:
        """PyTorch flat features prediction."""
        import numpy as np

        arr = np.array([features], dtype=np.float32)
        if hasattr(self.model, "predict_proba"):
            return float(self.model.predict_proba(arr))
        if hasattr(self.model, "predict_single"):
            return float(self.model.predict_single(arr))
        raise AttributeError(f"Model {self.model_name} has no predict method")

    def _predict_sequence(self, flat_values: list[float], lookback: int, n_features: int) -> float:
        """PyTorch sequence prediction."""
        import numpy as np

        arr = np.array(flat_values, dtype=np.float32).reshape(lookback, n_features)
        if hasattr(self.model, "predict_single"):
            return float(self.model.predict_single(arr))
        raise AttributeError(f"Model {self.model_name} has no predict_single method")


class ModelLoader:
    """Load models from the Sibyl model directory structure."""

    def __init__(self, model_base_dir: str = "models") -> None:
        self._base_dir = Path(model_base_dir)

    def load_model(
        self,
        domain: str,
        model_name: str,
        version: str = "",
        device: str = "cpu",
    ) -> ModelHandle:
        """Load a specific model by domain/name/version."""
        start = time.monotonic()

        # Find model directory
        model_dir = self._resolve_dir(domain, model_name, version).resolve(strict=True)

        # Check for serving manifest
        manifest_path = model_dir / "serving_manifest.json"
        framework = "pytorch"
        loaded_version = ""  # A requested label or directory name is not artifact identity.
        if manifest_path.exists():
            from sibyl.serving.manifest import ServingManifest

            manifest = ServingManifest.load(manifest_path)
            if manifest.domain != domain or manifest.model_name != model_name:
                raise ValueError(f"Serving manifest identity mismatch in {model_dir}")
            if not isinstance(manifest.version, str) or not manifest.version.strip():
                raise ValueError(f"Serving manifest version missing in {model_dir}")
            if version and manifest.version != version:
                raise ValueError(
                    f"Serving manifest version {manifest.version!r} does not match {version!r}"
                )
            framework = manifest.framework
            loaded_version = manifest.version
        elif (model_dir / "model.json").exists():
            framework = "xgboost"

        # Load the model
        model = self._load_by_framework(model_dir, framework, model_name, device)

        # Clean up transient allocation from deserialization
        gc.collect()

        # Check available memory and warn if low
        self._check_available_memory(domain, model_name)

        elapsed_ms = int((time.monotonic() - start) * 1000)
        logger.info(
            "Loaded %s/%s (%s) on %s in %dms",
            domain,
            model_name,
            framework,
            device,
            elapsed_ms,
        )

        return ModelHandle(
            model=model,
            model_name=model_name,
            domain=domain,
            version=loaded_version,
            framework=framework,
            device=device,
            load_time_ms=elapsed_ms,
            artifact_dir=str(model_dir),
        )

    @staticmethod
    def _check_available_memory(domain: str, model_name: str) -> None:
        """Log a warning if available system memory is below 500 MB."""
        try:
            with open("/proc/meminfo") as f:
                for line in f:
                    if line.startswith("MemAvailable:"):
                        # Value is in kB
                        avail_kb = int(line.split()[1])
                        avail_mb = avail_kb / 1024
                        if avail_mb < 500:
                            logger.warning(
                                "Low memory after loading %s/%s: %.0f MB available",
                                domain,
                                model_name,
                                avail_mb,
                            )
                        break
        except Exception:
            # /proc/meminfo may not exist on non-Linux; silently skip
            pass

    def _resolve_dir(self, domain: str, model_name: str, version: str) -> Path:
        """Resolve model directory path."""
        # An explicit version may never silently select an unversioned artifact.
        candidates = (
            [self._base_dir / f"{domain}_{version}" / model_name]
            if version
            else [self._base_dir / domain / model_name, self._base_dir / model_name]
        )
        for cand in candidates:
            if cand.is_dir():
                return cand
        raise FileNotFoundError(
            f"Model not found: {domain}/{model_name}/{version} in {self._base_dir}"
        )

    def _load_by_framework(
        self, model_dir: Path, framework: str, model_name: str, device: str
    ) -> Any:
        """Load model by its framework type."""
        if framework == "xgboost":
            import xgboost as xgb

            model = xgb.XGBClassifier()
            model.load_model(str(model_dir / "model.json"))
            return model

        # PyTorch — dispatch to domain-specific loaders
        config_path = model_dir / "config.json"
        if not config_path.exists():
            raise FileNotFoundError(f"No config.json in {model_dir}")

        # Dynamic import based on model name
        loader_map = {
            "tft": ("sibyl.domains.crypto.tft_model", "TFTCryptoModel"),
            "mamba": ("sibyl.domains.crypto.mamba_model", "MambaCryptoModel"),
            "wavenet": ("sibyl.domains.crypto.wavenet_model", "WaveNetCryptoModel"),
            "kan": ("sibyl.domains.crypto.kan_model", "KANModel"),
            "patch_tst": ("sibyl.domains.crypto.patch_tst_model", "PatchTSTModel"),
            "chronos_lite": ("sibyl.domains.crypto.chronos_lite", "ChronosLiteModel"),
            "itransformer": ("sibyl.domains.crypto.itransformer", "ITransformerModel"),
        }

        if model_name in loader_map:
            module_path, class_name = loader_map[model_name]
            import importlib

            mod = importlib.import_module(module_path)
            cls = getattr(mod, class_name)
            return cls.load(str(model_dir))

        raise ValueError(f"Unknown model type: {model_name}")
