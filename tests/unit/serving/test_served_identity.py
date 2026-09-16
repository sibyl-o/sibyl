"""Loaded identity comes from the artifact, not from the requested label."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from sibyl.serving.client import ModelServingClient
from sibyl.serving.manifest import ServingManifest
from sibyl.serving.model_loader import ModelLoader
from sibyl.serving.server import ModelServingServer


class _FileModel:
    """Small deserializer port: no training, GPU, RPC, or live model artifacts."""

    def __init__(self, model_dir: Path) -> None:
        self.probability = json.loads((model_dir / "model.json").read_text())["probability"]

    def predict_proba(self, features: np.ndarray) -> np.ndarray:
        return np.array([[1 - self.probability, self.probability]])


@pytest.fixture
def serving(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Only replace optional-package detection and expensive framework loading.
    # Resolution, manifests, handle replacement, server and client are real.
    monkeypatch.setattr("sibyl.serving.server._check_grpc", lambda: None)
    monkeypatch.setattr(
        ModelLoader,
        "_load_by_framework",
        lambda self, model_dir, framework, model_name, device: _FileModel(model_dir),
    )
    server = ModelServingServer(model_dir=str(tmp_path))
    client = ModelServingClient()
    client.connect_to_server(server)
    return server, client


def _artifact(path: Path, *, version: str | None, probability: float = 0.7) -> Path:
    path.mkdir(parents=True)
    (path / "model.json").write_text(json.dumps({"probability": probability}))
    if version is not None:
        ServingManifest(
            domain="crypto", model_name="xgb", version=version, framework="xgboost"
        ).save(path / "serving_manifest.json")
    return path


@pytest.mark.parametrize("unversioned", ["crypto/xgb", "xgb"])
def test_explicit_missing_version_never_loads_unversioned_fallback(
    tmp_path: Path, serving, unversioned: str
) -> None:
    server, client = serving
    _artifact(tmp_path / unversioned, version="v1")

    assert server.load_model("crypto", "xgb", "v99") is False
    assert client.list_models() == []
    assert client.predict("crypto", "xgb", features=[1.0]) is None


def test_unversioned_request_reports_manifest_version_and_loaded_directory(
    tmp_path: Path, serving
) -> None:
    server, client = serving
    artifact = _artifact(tmp_path / "crypto" / "xgb", version="v2")

    assert server.load_model("crypto", "xgb") is True
    row = client.list_models()[0]
    assert row["version"] == "v2"
    assert row["artifact_dir"] == str(artifact.resolve())
    assert client.predict("crypto", "xgb", features=[1.0]) == 0.7


@pytest.mark.parametrize("version", ["", "v2"])
def test_no_manifest_keeps_version_unknown_even_in_versioned_directory(
    tmp_path: Path, serving, version: str
) -> None:
    server, client = serving
    artifact = _artifact(
        tmp_path / (f"crypto_{version}" if version else "crypto") / "xgb", version=None
    )

    assert server.load_model("crypto", "xgb", version) is True
    row = client.list_models()[0]
    assert row["version"] == ""
    assert row["artifact_dir"] == str(artifact.resolve())


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [("domain", "nfl"), ("model_name", "tft"), ("version", "v1"), ("version", "")],
)
def test_manifest_mismatch_cannot_replace_loaded_handle(
    tmp_path: Path, serving, field: str, bad_value: str
) -> None:
    server, client = serving
    old_artifact = _artifact(tmp_path / "crypto_v1" / "xgb", version="v1", probability=0.2)
    _artifact(tmp_path / "crypto_v2" / "xgb", version="v2", probability=0.9)
    manifest_path = tmp_path / "crypto_v2" / "xgb" / "serving_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest[field] = bad_value
    manifest_path.write_text(json.dumps(manifest))

    assert server.load_model("crypto", "xgb", "v1") is True
    assert server.load_model("crypto", "xgb", "v2") is False
    row = client.list_models()[0]
    assert row["version"] == "v1"
    assert row["artifact_dir"] == str(old_artifact.resolve())
    assert client.predict("crypto", "xgb", features=[1.0]) == 0.2


def test_load_failure_and_disk_replacement_do_not_relabel_loaded_process(
    tmp_path: Path, serving
) -> None:
    server, client = serving
    artifact = _artifact(tmp_path / "crypto" / "xgb", version="v1", probability=0.2)
    assert server.load_model("crypto", "xgb") is True

    # The disk now advertises v2, but the process still holds v1's model.
    ServingManifest(domain="crypto", model_name="xgb", version="v2", framework="xgboost").save(
        artifact / "serving_manifest.json"
    )
    (artifact / "model.json").write_text("unloadable")
    assert server.load_model("crypto", "xgb") is False
    row = client.list_models()[0]
    assert row["version"] == "v1"
    assert row["artifact_dir"] == str(artifact.resolve())
    assert client.predict("crypto", "xgb", features=[1.0]) == 0.2


def test_symlink_retarget_does_not_change_loaded_directory(tmp_path: Path, serving) -> None:
    server, client = serving
    old_artifact = _artifact(tmp_path / "first", version="v1", probability=0.2)
    new_artifact = _artifact(tmp_path / "second", version="v2", probability=0.9)
    alias = tmp_path / "crypto" / "xgb"
    alias.parent.mkdir()
    alias.symlink_to(old_artifact, target_is_directory=True)
    assert server.load_model("crypto", "xgb") is True

    alias.unlink()
    alias.symlink_to(new_artifact, target_is_directory=True)
    row = client.list_models()[0]
    assert row["version"] == "v1"
    assert row["artifact_dir"] == str(old_artifact.resolve())
    assert client.predict("crypto", "xgb", features=[1.0]) == 0.2
