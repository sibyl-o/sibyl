"""Tests for factory._resolve_model_dir — the registry-following model_dir.

A paper sports config may set ``model_dir = "@production"`` to load whichever
model the registry marks production (so the sports_promotion gate's promotion
actually reaches the running flywheel). A plain path is passed through unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from sibyl.cli.factory import _resolve_model_dir


@dataclass
class _Entry:
    model_id: str
    path: str


class _FakeRegistry:
    def __init__(self, prod: _Entry | None) -> None:
        self._prod = prod

    def get_production(self, domain: str) -> _Entry | None:  # noqa: ARG002
        return self._prod


def _patch_registry(monkeypatch: pytest.MonkeyPatch, prod: _Entry | None) -> None:
    monkeypatch.setattr("sibyl.models.registry.ModelRegistry", lambda *a, **k: _FakeRegistry(prod))


def test_plain_path_passthrough(monkeypatch) -> None:
    # A real path must never touch the registry.
    def _boom(*a, **k):  # pragma: no cover - must not be called
        raise AssertionError("registry should not be consulted for a plain path")

    monkeypatch.setattr("sibyl.models.registry.ModelRegistry", _boom)
    assert _resolve_model_dir("mlb", "models/mlb_v7") == "models/mlb_v7"
    assert _resolve_model_dir("equities", "models/equities_v7") == "models/equities_v7"


@pytest.mark.parametrize("sentinel", ["@production", "registry", "registry:production"])
def test_sentinel_resolves_to_production_path(monkeypatch, sentinel) -> None:
    _patch_registry(monkeypatch, _Entry("mlb_v1", "models/mlb_v1"))
    assert _resolve_model_dir("mlb", sentinel) == "models/mlb_v1"


def test_sentinel_without_production_raises(monkeypatch) -> None:
    _patch_registry(monkeypatch, None)
    with pytest.raises(ValueError, match="no production model is registered"):
        _resolve_model_dir("mlb", "@production")


def test_sentinel_with_pathless_entry_raises(monkeypatch) -> None:
    _patch_registry(monkeypatch, _Entry("mlb_v1", ""))
    with pytest.raises(ValueError, match="follows the registry"):
        _resolve_model_dir("mlb", "@production")
