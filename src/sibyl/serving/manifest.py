"""Serving manifest for model deployment metadata.

Each trained model can write a serving_manifest.json alongside its artifacts
describing input/output specs and device requirements.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class InputSpec:
    """Model input specification."""

    input_type: str = "features"  # "features" or "sequence"
    n_features: int = 0
    lookback: int = 0  # 0 for flat feature models
    feature_names: list[str] = field(default_factory=list)


@dataclass
class OutputSpec:
    """Model output specification."""

    output_type: str = "probability"  # "probability", "regression", "class"
    n_outputs: int = 1


@dataclass
class DeviceRequirements:
    """Device requirements for the model."""

    min_vram_mb: int = 0
    preferred_device: str = "cuda"  # "cuda", "cpu"
    supports_fp16: bool = True
    supports_cpu: bool = True


@dataclass
class ServingManifest:
    """Deployment manifest for a trained model.

    Written by trainers alongside model artifacts. Used by the serving
    server to configure model loading and input handling.

    Example::

        manifest = ServingManifest(
            model_name="tft",
            domain="crypto",
            version="v11",
            framework="pytorch",
            input_spec=InputSpec(input_type="sequence", lookback=30, n_features=31),
        )
        manifest.save(model_dir / "serving_manifest.json")
    """

    model_name: str = ""
    domain: str = ""
    version: str = ""
    framework: str = "pytorch"  # "pytorch", "xgboost", "sklearn"
    artifact_files: list[str] = field(default_factory=list)
    input_spec: InputSpec = field(default_factory=InputSpec)
    output_spec: OutputSpec = field(default_factory=OutputSpec)
    device_requirements: DeviceRequirements = field(default_factory=DeviceRequirements)
    metadata: dict[str, Any] = field(default_factory=dict)

    def save(self, path: str | Path) -> None:
        """Save manifest to JSON."""
        Path(path).write_text(json.dumps(asdict(self), indent=2))

    @classmethod
    def load(cls, path: str | Path) -> ServingManifest:
        """Load manifest from JSON."""
        data = json.loads(Path(path).read_text())
        return cls(
            model_name=data.get("model_name", ""),
            domain=data.get("domain", ""),
            version=data.get("version", ""),
            framework=data.get("framework", "pytorch"),
            artifact_files=data.get("artifact_files", []),
            input_spec=InputSpec(**data.get("input_spec", {})),
            output_spec=OutputSpec(**data.get("output_spec", {})),
            device_requirements=DeviceRequirements(**data.get("device_requirements", {})),
            metadata=data.get("metadata", {}),
        )

    def to_triton_config(self) -> dict[str, Any]:
        """Generate Triton Inference Server model config stub.

        Returns a dict that can be written as config.pbtxt for future
        Triton migration.
        """
        return {
            "name": f"{self.domain}_{self.model_name}",
            "platform": "pytorch_libtorch"
            if self.framework == "pytorch"
            else "custom",
            "max_batch_size": 32,
            "input": [
                {
                    "name": "input",
                    "data_type": "TYPE_FP32",
                    "dims": [self.input_spec.lookback, self.input_spec.n_features]
                    if self.input_spec.input_type == "sequence"
                    else [self.input_spec.n_features],
                }
            ],
            "output": [
                {
                    "name": "probability",
                    "data_type": "TYPE_FP32",
                    "dims": [self.output_spec.n_outputs],
                }
            ],
            "instance_group": [
                {
                    "count": 1,
                    "kind": "KIND_GPU"
                    if self.device_requirements.preferred_device == "cuda"
                    else "KIND_CPU",
                }
            ],
        }
