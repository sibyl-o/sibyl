"""Tests for `sibyl model feature-count` (audit F1 closure).

Exercises ``model_feature_count_impl`` directly against a stub
ModelRegistry. The CLI wrapper in ``cli/__init__.py`` is a thin
typer shim; smoke-testing the impl is what catches the regressions
the operator would actually hit.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
import typer

from sibyl.cli.models_cli import model_feature_count_impl
from sibyl.models.registry import ModelEntry


def _entry(
    model_id: str, features: list[str], *, n_features_original: int | None = None
) -> ModelEntry:
    return ModelEntry(
        model_id=model_id,
        domain="equities",
        version=int(model_id.rsplit("_v", 1)[-1].rstrip("c").rstrip("d"))
        if "_v" in model_id
        else 0,
        path=f"models/{model_id}",
        status="production",
        trained_at="2026-04-12T15:51:00+00:00",
        registered_at="2026-04-12T15:51:00+00:00",
        n_features=len(features),
        features=features,
        n_features_original=n_features_original,
    )


class _StubRegistry:
    def __init__(self, entries: dict[str, ModelEntry]):
        self._entries = entries

    def get(self, model_id: str) -> ModelEntry | None:
        return self._entries.get(model_id)


@pytest.fixture
def two_model_registry():
    """v7 has 97 features; v8c has 102 (overlap 90, removed 7, added 12)."""
    v7_features = [f"feat_{i:03d}" for i in range(0, 97)]
    # v8c shares feat_007..feat_096, drops 000-006, adds 097-108
    v8c_features = [f"feat_{i:03d}" for i in range(7, 97)] + [
        f"feat_{i:03d}" for i in range(97, 109)
    ]
    return {
        "equities_v7": _entry("equities_v7", v7_features),
        "equities_v8c": _entry("equities_v8c", v8c_features, n_features_original=120),
    }


def _patch_registry(monkeypatch, entries):
    """Patch ``ModelRegistry`` at its source so the function-local import
    inside ``model_feature_count_impl`` resolves to our stub.
    """
    from sibyl.models import registry as registry_mod

    def factory(*_args: Any, **_kwargs: Any) -> _StubRegistry:
        return _StubRegistry(entries)

    monkeypatch.setattr(registry_mod, "ModelRegistry", factory)


class TestSingleModel:
    def test_missing_model_exits_1(self, monkeypatch):
        _patch_registry(monkeypatch, {})
        with pytest.raises(typer.Exit) as excinfo:
            model_feature_count_impl("nope_v1")
        assert excinfo.value.exit_code == 1

    def test_single_model_default_output(self, monkeypatch, capsys, two_model_registry):
        _patch_registry(monkeypatch, two_model_registry)
        model_feature_count_impl("equities_v7")
        out = capsys.readouterr().out
        assert "equities_v7" in out
        assert "97" in out
        # First 10 features visible by default? No — default top=None means show all
        assert "feat_000" in out
        assert "feat_096" in out

    def test_single_model_top_limits_output(self, monkeypatch, capsys, two_model_registry):
        _patch_registry(monkeypatch, two_model_registry)
        model_feature_count_impl("equities_v7", top=5)
        out = capsys.readouterr().out
        assert "feat_000" in out
        assert "feat_004" in out
        # Anything past index 5 should be elided
        assert "feat_010" not in out
        assert "of 97" in out  # truncation notice

    def test_single_model_json_mode(self, monkeypatch, capsys, two_model_registry):
        _patch_registry(monkeypatch, two_model_registry)
        model_feature_count_impl("equities_v7", output_json=True)
        captured = capsys.readouterr().out
        payload = json.loads(captured)
        assert payload["model_id"] == "equities_v7"
        assert payload["n_features"] == 97
        assert payload["status"] == "production"
        assert len(payload["features"]) == 97
        assert payload["features"][0] == "feat_000"

    def test_single_model_empty_features(self, monkeypatch, capsys):
        _patch_registry(monkeypatch, {"x_v1": _entry("x_v1", [])})
        model_feature_count_impl("x_v1")
        out = capsys.readouterr().out
        assert "feature names not recorded" in out

    def test_n_features_original_shows_pruning(self, monkeypatch, capsys, two_model_registry):
        _patch_registry(monkeypatch, two_model_registry)
        # v8c has 102 features pruned from 120
        model_feature_count_impl("equities_v8c", top=0)  # 0 means show all
        out = capsys.readouterr().out
        assert "pruned from 120" in out


class TestDiff:
    def test_diff_added_removed_common(self, monkeypatch, capsys, two_model_registry):
        _patch_registry(monkeypatch, two_model_registry)
        model_feature_count_impl("equities_v7", diff_against="equities_v8c")
        out = capsys.readouterr().out
        # v7 → v8c: removed feat_000..006 (7), added feat_097..108 (12), common = 90
        assert "added" in out and "12" in out
        assert "removed" in out and "7" in out
        assert "90" in out  # common count

    def test_diff_missing_base_exits_1(self, monkeypatch, two_model_registry):
        _patch_registry(monkeypatch, two_model_registry)
        with pytest.raises(typer.Exit) as excinfo:
            model_feature_count_impl("nope_v1", diff_against="equities_v8c")
        assert excinfo.value.exit_code == 1

    def test_diff_missing_other_exits_1(self, monkeypatch, two_model_registry):
        _patch_registry(monkeypatch, two_model_registry)
        with pytest.raises(typer.Exit) as excinfo:
            model_feature_count_impl("equities_v7", diff_against="nope_v1")
        assert excinfo.value.exit_code == 1

    def test_diff_json_mode_is_machine_readable(self, monkeypatch, capsys, two_model_registry):
        _patch_registry(monkeypatch, two_model_registry)
        model_feature_count_impl("equities_v7", diff_against="equities_v8c", output_json=True)
        payload = json.loads(capsys.readouterr().out)
        assert payload["base"]["model_id"] == "equities_v7"
        assert payload["diff_against"]["model_id"] == "equities_v8c"
        assert len(payload["added"]) == 12
        assert len(payload["removed"]) == 7
        assert payload["common_count"] == 90
        # Order: added/removed sorted (predictable for operator scripting)
        assert payload["added"] == sorted(payload["added"])
        assert payload["removed"] == sorted(payload["removed"])

    def test_diff_identical_models_zero_changes(self, monkeypatch, capsys):
        _patch_registry(
            monkeypatch,
            {
                "a_v1": _entry("a_v1", ["x", "y", "z"]),
                "a_v2": _entry("a_v2", ["x", "y", "z"]),
            },
        )
        model_feature_count_impl("a_v1", diff_against="a_v2", output_json=True)
        payload = json.loads(capsys.readouterr().out)
        assert payload["added"] == []
        assert payload["removed"] == []
        assert payload["common_count"] == 3
