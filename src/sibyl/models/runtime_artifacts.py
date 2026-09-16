"""Finite artifact adapters for evidence from the real daemon deserializer.

Do not hash a mutable path after loading. Supported adapters read a bounded set
once, deserialize a private snapshot of those bytes, and retain it until unload.
Unknown files/classes/fallbacks still use their original loader, with no proof.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_NFL_REQUIRED = frozenset(
    {"spread_model.json", "total_model.json", "win_prob_model.json", "feature_names.json"}
)
_NFL_OPTIONAL = frozenset(
    {
        "metadata.json",
        "beta_cal.json",
        "venn_abers.json",
        "feature_schema.json",
        "psi_reference.npz",
        *(f"win_prob_seed_{seed}.json" for seed in (42, 43, 44, 45, 46)),
    }
)
_MAX_FILE_BYTES = 256 * 1024 * 1024
_MAX_TOTAL_BYTES = 512 * 1024 * 1024


@dataclass
class LoadedArtifacts:
    evidence: dict[str, Any]
    model: Any
    source_dir: str
    snapshot: tempfile.TemporaryDirectory[str] | None = None

    def release(self) -> None:
        """Registry unload ends ownership of the snapshot and its evidence."""
        if self.snapshot is not None:
            self.model._model_dir = self.source_dir
            self.snapshot.cleanup()
            self.snapshot = None


def load_runtime_model(domain: str, model: Any, requested: dict[str, Any]) -> LoadedArtifacts:
    """Load through the supported adapter, or preserve loading with unknown proof."""
    from sibyl.domains.nfl.model import NFLPredictionModel

    source_dir = getattr(model, "_model_dir", "")
    evidence: dict[str, Any] = {
        "artifact_complete": False,
        "reason": "unsupported_artifact_adapter",
        "requested": dict(requested),
        "adapter": "nfl-xgboost-v1" if domain == "nfl" else None,
    }
    result = LoadedArtifacts(evidence=evidence, model=model, source_dir=source_dir)
    if domain != "nfl" or type(model) is not NFLPredictionModel:
        model.load()
        return result
    if not source_dir or getattr(model, "_loaded", False):
        evidence["reason"] = "fallback_or_preloaded_model"
        model.load()
        return result
    try:
        source = Path(source_dir).resolve(strict=True)
        evidence["source_dir"] = str(source)
        names = {p.name for p in source.iterdir()}
        allowed = _NFL_REQUIRED | _NFL_OPTIONAL
        if names - allowed:
            raise ValueError("uncovered_artifact_files")
        if _NFL_REQUIRED - names:
            raise ValueError("missing_required_artifacts")
        if requested.get("source_dir") and requested["source_dir"] != str(source):
            raise ValueError("requested_artifact_path_changed")
        contents: dict[str, bytes] = {}
        size = 0
        for name in sorted(names):
            path = source / name
            if path.is_symlink() or not path.is_file():
                raise ValueError("non_regular_artifact")
            with path.open("rb") as stream:
                content = stream.read(_MAX_FILE_BYTES + 1)
            size += len(content)
            if len(content) > _MAX_FILE_BYTES or size > _MAX_TOTAL_BYTES:
                raise ValueError("artifact_size_limit")
            contents[name] = content
    except (OSError, ValueError) as exc:
        evidence["reason"] = str(exc) if isinstance(exc, ValueError) else "artifact_read_failed"
        model.load()
        return result

    snapshot = tempfile.TemporaryDirectory(prefix="sibyl-nfl-artifacts-")
    result.snapshot = snapshot
    try:
        for name, content in contents.items():
            path = Path(snapshot.name) / name
            path.write_bytes(content)
            path.chmod(0o400)
        hashes = {name: hashlib.sha256(content).hexdigest() for name, content in contents.items()}
        # Include absences: a newly added calibrator changes the complete artifact.
        manifest = {name: hashes.get(name) for name in sorted(allowed)}
        artifact_sha256 = hashlib.sha256(
            json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        model._model_dir = snapshot.name
        model.load()
        missing = [
            name
            for name, attribute in (
                ("feature_schema.json", "_feature_schema"),
                ("psi_reference.npz", "_psi_monitor"),
            )
            if name in contents and getattr(model, attribute, None) is None
        ]
        complete = bool(model._loaded) and not missing
        evidence.update(
            artifact_complete=complete,
            reason="complete_artifact_snapshot" if complete else "optional_or_primary_load_failed",
            artifact_sha256=artifact_sha256,
            files=hashes,
            absent_files=sorted(allowed - names),
            coverage="nfl_model_features_calibration_schema_psi",
        )
        return result
    except BaseException:
        result.release()
        raise
