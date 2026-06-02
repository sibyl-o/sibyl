"""Tests for the `sibyl model tag` CLI (ADR-011 Phase 1)."""

from __future__ import annotations

from pathlib import Path

import pytest
import typer

from sibyl.cli.models_cli import model_tag_impl
from sibyl.models.registry import ModelEntry, ModelRegistry


def _seed(models_dir: Path) -> None:
    models_dir.mkdir(parents=True, exist_ok=True)
    reg = ModelRegistry(path=models_dir / "registry.json")
    reg.register(
        ModelEntry(
            model_id="m1",
            domain="crypto",
            version=1,
            path="x",
            status="experimental",
            trained_at="",
            registered_at="",
            n_features=1,
        )
    )


def _tags(tmp_path: Path) -> list[str]:
    entry = ModelRegistry(path=tmp_path / "models" / "registry.json").get("m1")
    assert entry is not None
    return entry.tags


def test_model_tag_add_remove_idempotent(tmp_path, monkeypatch):
    monkeypatch.delenv("SIBYL_REGISTRY_BACKEND", raising=False)  # json backend
    monkeypatch.chdir(tmp_path)  # model_tag_impl uses the default models/registry.json
    _seed(tmp_path / "models")

    model_tag_impl("m1", ["dl_expert"])
    assert _tags(tmp_path) == ["dl_expert"]

    model_tag_impl("m1", ["dl_expert"])  # idempotent add
    assert _tags(tmp_path) == ["dl_expert"]

    model_tag_impl("m1", ["dl_expert"], remove=True)
    assert _tags(tmp_path) == []


def test_model_tag_missing_model_exits(tmp_path, monkeypatch):
    monkeypatch.delenv("SIBYL_REGISTRY_BACKEND", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "registry.json").write_text("{}")
    with pytest.raises(typer.Exit):
        model_tag_impl("nonexistent", ["dl_expert"])
