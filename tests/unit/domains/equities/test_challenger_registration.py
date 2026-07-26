"""Unit tests for P0.5 lazy challenger registration (ADR-021 PR-A).

A tournament challenger trained to ``models/<challenger>/`` was never registered,
so a ``model_performance_series`` row keyed on its model_id had no
``model_registry`` row behind it (FK/provenance gap). These tests pin the lazy
get-or-create: stable slug, idempotent on (challenger_name, config_hash), and a
monotonic version bump ONLY when the config (feature set) changes. JSON-backed
registry via tmp_path — no DB.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.domains.equities.challenger_trainer import (
    challenger_config_hash,
    challenger_model_id,
    register_challenger,
)
from sibyl.models.registry import ModelRegistry


@pytest.fixture(autouse=True)
def _hermetic_registry_backend(monkeypatch):
    """Pin the JSON backend so these tests never touch a shared DB.

    ``ModelRegistry`` reads ``SIBYL_REGISTRY_BACKEND`` at construction time and
    ignores an explicit ``path=`` when it is ``pg``. On hosts where the env sets
    ``pg`` (gmk / dispatch runners), the tmp_path registries below would write to
    the shared ``model_registry`` table instead, and the monotonic get-or-create
    version bump would accumulate across runs — so the ``ver == 1`` assertions
    flake to 3/5/7/…. Forcing ``json`` keeps every registry in this module
    tmp_path-backed and hermetic, regardless of the ambient env.
    """
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")


def _challenger_dir(tmp_path: Path, name: str, features: list[str]) -> Path:
    d = tmp_path / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "feature_allowlist.txt").write_text("\n".join(features) + "\n")
    return d


class TestSlug:
    def test_stable_deterministic_slug(self):
        assert challenger_model_id("Feat Add v2") == "equities_challenger_feat_add_v2"
        # Idempotent: same name → same id.
        assert challenger_model_id("Feat Add v2") == challenger_model_id("Feat Add v2")

    def test_empty_name_rejected(self):
        with pytest.raises(ValueError):
            challenger_model_id("  ---  ")


class TestConfigHash:
    def test_hash_from_allowlist(self, tmp_path):
        d = _challenger_dir(tmp_path, "c1", ["a", "b", "c"])
        h = challenger_config_hash(d)
        assert isinstance(h, str) and len(h) == 16

    def test_hash_changes_when_features_change(self, tmp_path):
        d1 = _challenger_dir(tmp_path, "c1", ["a", "b"])
        d2 = _challenger_dir(tmp_path, "c2", ["a", "b", "c"])
        assert challenger_config_hash(d1) != challenger_config_hash(d2)

    def test_feature_names_json_fallback(self, tmp_path):
        d = tmp_path / "c"
        d.mkdir()
        (d / "feature_names.json").write_text(json.dumps(["a", "b", "c"]))
        h = challenger_config_hash(d)
        assert isinstance(h, str) and len(h) == 16

    def test_no_artifact_raises(self, tmp_path):
        d = tmp_path / "empty"
        d.mkdir()
        with pytest.raises(FileNotFoundError):
            challenger_config_hash(d)


class TestRegisterChallenger:
    def _registry(self, tmp_path: Path) -> ModelRegistry:
        return ModelRegistry(path=tmp_path / "registry.json")

    def test_fresh_challenger_registered_v1(self, tmp_path):
        reg = self._registry(tmp_path)
        mdir = _challenger_dir(tmp_path, "feat_add_v2", ["a", "b", "c"])
        mid, ver = register_challenger(
            challenger_name="feat_add_v2",
            config_hash="cfg1",
            model_dir=mdir,
            metrics={"mean_rank_ic": 0.12},
            registry=reg,
        )
        assert mid == "equities_challenger_feat_add_v2"
        assert ver == 1
        entry = reg.get(mid)
        assert entry is not None
        assert entry.status == "experimental"
        assert entry.domain == "equities"
        assert entry.path == str(mdir)
        assert entry.metrics["config_hash"] == "cfg1"
        assert entry.metrics["mean_rank_ic"] == 0.12
        # n_features derived from the allowlist (3 lines).
        assert entry.n_features == 3

    def test_idempotent_same_config_no_dup_no_bump(self, tmp_path):
        reg = self._registry(tmp_path)
        mdir = _challenger_dir(tmp_path, "feat_add_v2", ["a", "b", "c"])
        mid1, ver1 = register_challenger(
            challenger_name="feat_add_v2", config_hash="cfg1", model_dir=mdir, registry=reg
        )
        mid2, ver2 = register_challenger(
            challenger_name="feat_add_v2",
            config_hash="cfg1",
            model_dir=mdir,
            metrics={"mean_rank_ic": 0.13},  # refreshed IC, same config
            registry=reg,
        )
        assert (mid1, ver1) == (mid2, ver2) == ("equities_challenger_feat_add_v2", 1)
        # Exactly one registry row for the challenger (no duplicate).
        rows = [e for e in reg.list_all(domain="equities") if e.model_id == mid1]
        assert len(rows) == 1
        # Metrics refreshed in place.
        assert reg.get(mid1).metrics["mean_rank_ic"] == 0.13

    def test_config_change_bumps_version(self, tmp_path):
        reg = self._registry(tmp_path)
        mdir = _challenger_dir(tmp_path, "feat_add_v2", ["a", "b", "c"])
        _mid, ver1 = register_challenger(
            challenger_name="feat_add_v2", config_hash="cfg1", model_dir=mdir, registry=reg
        )
        mid, ver2 = register_challenger(
            challenger_name="feat_add_v2", config_hash="cfg2", model_dir=mdir, registry=reg
        )
        assert ver1 == 1
        assert ver2 == 2  # config changed → monotonic bump
        assert reg.get(mid).version == 2
        assert reg.get(mid).metrics["config_hash"] == "cfg2"

    def test_same_config_preserves_promoted_lifecycle_status(self, tmp_path):
        reg = self._registry(tmp_path)
        mdir = _challenger_dir(tmp_path, "feat_add_v2", ["a", "b", "c"])
        mid, _ = register_challenger(
            challenger_name="feat_add_v2", config_hash="cfg1", model_dir=mdir, registry=reg
        )
        # Operator/autopilot advances the lifecycle experimental → candidate.
        reg.promote(mid, to_status="candidate")
        # A re-persist with the SAME config must NOT silently reset it.
        register_challenger(
            challenger_name="feat_add_v2", config_hash="cfg1", model_dir=mdir, registry=reg
        )
        assert reg.get(mid).status == "candidate"
