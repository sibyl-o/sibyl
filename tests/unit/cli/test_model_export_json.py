"""Tests for the `sibyl model export-json` CLI (ADR-011 Phase 1)."""

from __future__ import annotations

import json

from sibyl.cli.models_cli import model_export_json_impl
from sibyl.models.registry import ModelEntry, ModelRegistry


def _entry(model_id: str, **kw) -> ModelEntry:
    base = dict(
        model_id=model_id,
        domain="crypto",
        version=1,
        path="x",
        status="experimental",
        trained_at="",
        registered_at="",
        n_features=1,
    )
    base.update(kw)
    return ModelEntry(**base)


def test_export_json_regenerates_from_backend(tmp_path, monkeypatch):
    monkeypatch.delenv("SIBYL_REGISTRY_BACKEND", raising=False)  # json backend
    monkeypatch.chdir(tmp_path)
    (tmp_path / "models").mkdir()
    reg = ModelRegistry(path=tmp_path / "models" / "registry.json")
    reg.register(_entry("z_model", tags=["dl_expert"]))
    reg.register(_entry("a_model", domain="nfl", version=2, status="production"))

    model_export_json_impl()

    d = json.loads((tmp_path / "models" / "registry.json").read_text())
    assert set(d) == {"z_model", "a_model"}
    assert d["z_model"]["tags"] == ["dl_expert"]
    assert list(d) == sorted(d), "keys should be sorted for stable diffs"
    assert "model_id" not in d["z_model"], "model_id is the dict key, not a field"


def test_export_json_custom_output(tmp_path, monkeypatch):
    monkeypatch.delenv("SIBYL_REGISTRY_BACKEND", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "models").mkdir()
    ModelRegistry(path=tmp_path / "models" / "registry.json").register(_entry("m1"))

    out = tmp_path / "snapshot.json"
    model_export_json_impl(str(out))
    assert json.loads(out.read_text())["m1"]["domain"] == "crypto"
