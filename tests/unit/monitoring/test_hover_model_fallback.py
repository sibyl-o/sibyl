"""Hover-card model lookup: JSON fallback on registry error (split-brain fix).

``_hover_model`` routes through ``ModelRegistry`` (honours
``SIBYL_REGISTRY_BACKEND``). When that read ERRORS (e.g. PG backend down), the
``models/registry.json`` file is the EXPLICIT fallback — possibly-stale data
beats a blind 404. Only when both fail does the card degrade to "no data".
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.monitoring.portal_routes import _hover_model


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "registry.json").write_text(
        json.dumps(
            {
                "equities_v7": {
                    "domain": "equities",
                    "version": 7,
                    "path": "models/equities_v7/model.json",
                    "status": "production",
                    "trained_at": "2026-04-15T00:00:00Z",
                    "registered_at": "2026-04-15T00:00:00Z",
                    "n_features": 97,
                    "metrics": {"rank_ic": 0.139, "ic_ir": 1.056},
                }
            }
        )
    )
    return tmp_path


def test_falls_back_to_json_when_registry_get_errors(
    project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Primary registry read raises (PG down) → the JSON file serves the card."""
    from sibyl.models.registry import ModelRegistry

    calls = {"n": 0}
    real_get = ModelRegistry.get

    def _get(self, model_id):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("PG backend unreachable")
        return real_get(self, model_id)

    monkeypatch.setattr(ModelRegistry, "get", _get)

    body = _hover_model("equities_v7", project_root)
    assert body is not None
    assert body["model_id"] == "equities_v7"
    assert body["status"] == "production"
    assert body["rank_ic"] == pytest.approx(0.139)
    # The fallback actually fired (two get() calls: broken primary + JSON).
    assert calls["n"] == 2


def test_both_reads_broken_degrades_to_none(
    project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Registry AND JSON fallback broken → None (the route 404s, never 500s)."""
    from sibyl.models.registry import ModelRegistry

    def _boom(self, model_id):
        raise RuntimeError("everything is down")

    monkeypatch.setattr(ModelRegistry, "get", _boom)
    assert _hover_model("equities_v7", project_root) is None


def test_missing_model_still_returns_none_without_fallback(
    project_root: Path,
) -> None:
    """A SUCCESSFUL registry read that finds nothing is a genuine miss — no
    fallback fires and the card 404s honestly."""
    assert _hover_model("does_not_exist_v999", project_root) is None
