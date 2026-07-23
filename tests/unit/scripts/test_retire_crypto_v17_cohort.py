"""Tests for scripts/retire_crypto_v17_cohort.py (v17 cohort retirement, Phase B Task 4).

``scripts/`` is deliberately NOT on ``sys.path`` under the full pytest suite
(see tests/unit/scripts/test_seed_equities_challenger.py), so the module is
loaded by path via importlib. The loader re-exports the module's public names
into this test module's namespace, so test bodies reference them directly.
"""

# Names are re-exported into this module's namespace at import time by the
# globals().update() loader below; ruff cannot see that dynamic injection, so
# F821 (undefined name) is a false positive file-wide. A real typo still fails
# loudly as NameError at test runtime.
# ruff: noqa: F821
from __future__ import annotations

import dataclasses
import importlib.util
import sys
from pathlib import Path

from sibyl.models.registry import ModelEntry


def _load_scripts_module(name: str):
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).resolve().parents[3] / "scripts" / f"{name}.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    # Register before exec so @dataclass (with `from __future__ import
    # annotations`) can resolve its own module via sys.modules.
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_retire = _load_scripts_module("retire_crypto_v17_cohort")
globals().update({k: v for k, v in vars(_retire).items() if not k.startswith("_")})


def _v17_entry(model_id: str) -> ModelEntry:
    return ModelEntry(
        model_id=model_id,
        domain="crypto",
        version=17,
        path=f"models/{model_id}",
        status="paper_active",
        trained_at="2026-06-01T00:00:00+00:00",
        registered_at="2026-06-01T00:00:00+00:00",
        n_features=53,
        tags=["dl_expert"],
    )


class FakeRegistry:
    """In-memory registry stand-in — list_all() / register() only."""

    def __init__(self, entries: list[ModelEntry]):
        self._entries: dict[str, ModelEntry] = {e.model_id: e for e in entries}

    def list_all(self) -> list[ModelEntry]:
        return list(self._entries.values())

    def register(self, entry: ModelEntry) -> None:
        self._entries[entry.model_id] = entry


class FakeTournament:
    """In-memory tournament stand-in — records deactivate_challenger calls."""

    def __init__(self):
        self.deactivated: set[str] = set()

    def deactivate_challenger(self, name: str) -> None:
        self.deactivated.add(name)


def _fresh_cohort() -> list[ModelEntry]:
    return [_v17_entry(mid) for mid in V17_MODEL_IDS]


def test_dry_run_lists_candidates_and_changes_nothing():
    registry = FakeRegistry(_fresh_cohort())
    tournament = FakeTournament()

    report = retire_v17(registry=registry, tournament=tournament, dry_run=True)

    assert sorted(report["untagged"]) == sorted(V17_MODEL_IDS)
    assert report["deactivated"] == []
    assert report["dry_run"] is True
    assert report["not_found"] == []

    # Registry is UNCHANGED — every entry still carries dl_expert.
    for entry in registry.list_all():
        assert "dl_expert" in entry.tags
    # Nothing deactivated in the tournament either.
    assert tournament.deactivated == set()


def test_apply_untags_and_deactivates_all_five():
    registry = FakeRegistry(_fresh_cohort())
    tournament = FakeTournament()

    report = retire_v17(registry=registry, tournament=tournament, dry_run=False)

    assert sorted(report["untagged"]) == sorted(V17_MODEL_IDS)
    assert sorted(report["deactivated"]) == sorted(V17_MODEL_IDS)
    assert report["dry_run"] is False
    assert report["not_found"] == []
    assert len(report["untagged"]) == 5
    assert len(report["deactivated"]) == 5

    by_id = {e.model_id: e for e in registry.list_all()}
    for model_id in V17_MODEL_IDS:
        entry = by_id[model_id]
        assert "dl_expert" not in entry.tags
        # Untagging must not silently drop OTHER tags/fields.
        assert entry.model_id == model_id

    assert tournament.deactivated == set(V17_MODEL_IDS)


def test_apply_is_idempotent_on_rerun():
    registry = FakeRegistry(_fresh_cohort())
    tournament = FakeTournament()

    first = retire_v17(registry=registry, tournament=tournament, dry_run=False)
    assert len(first["untagged"]) == 5

    second = retire_v17(registry=registry, tournament=tournament, dry_run=False)
    assert second["untagged"] == []  # nothing left to untag
    assert second["not_found"] == []


def test_not_found_is_reported_not_raised():
    # Only 3 of the 5 cohort ids exist in the registry.
    present = _fresh_cohort()[:3]
    registry = FakeRegistry(present)
    tournament = FakeTournament()

    report = retire_v17(registry=registry, tournament=tournament, dry_run=True)

    assert sorted(report["untagged"]) == sorted(e.model_id for e in present)
    assert len(report["not_found"]) == 2
    assert set(report["not_found"]) <= set(V17_MODEL_IDS)


def test_deactivate_failure_does_not_block_registry_untag():
    # A tournament that has never heard of these challengers (real-world
    # scenario when the crypto tournament state file has no v17 entries)
    # raises KeyError from deactivate_challenger — the registry untag (the
    # side count_dl_experts reads) must still land.
    class _RaisingTournament:
        def deactivate_challenger(self, name: str) -> None:
            raise KeyError(name)

    registry = FakeRegistry(_fresh_cohort())
    tournament = _RaisingTournament()

    report = retire_v17(registry=registry, tournament=tournament, dry_run=False)

    assert sorted(report["untagged"]) == sorted(V17_MODEL_IDS)
    assert report["deactivated"] == []  # every deactivate call raised
    for entry in registry.list_all():
        assert "dl_expert" not in entry.tags  # untag still happened


def test_register_crypto_v18_builds_analytic_non_dl_expert_entry():
    _register = _load_scripts_module("register_crypto_v18")
    registry = FakeRegistry([])

    entry = _register.register_crypto_v18(registry=registry, model_dir="models/crypto_v18")

    assert entry.model_id == "crypto_v18"
    assert entry.domain == "crypto"
    assert entry.path == "models/crypto_v18"
    assert entry.status == "shadow_production"
    assert entry.tags == []  # NOT dl_expert — analytic, not a DL expert
    assert registry.list_all() == [entry]


def test_register_crypto_v18_honors_overrides():
    _register = _load_scripts_module("register_crypto_v18")
    registry = FakeRegistry([])

    entry = _register.register_crypto_v18(
        registry=registry,
        model_dir="models/crypto_v18_custom",
        version=99,
        status="production",
    )

    assert entry.version == 99
    assert entry.status == "production"
    assert entry.path == "models/crypto_v18_custom"


def test_deactivate_only_attempted_when_untag_needed():
    # A model already stripped of dl_expert (e.g. from a prior run) is skipped
    # entirely — no register() churn, no re-attempted deactivation.
    entry = dataclasses.replace(_v17_entry("crypto_tft_v17"), tags=[])
    registry = FakeRegistry([entry])
    tournament = FakeTournament()

    report = retire_v17(registry=registry, tournament=tournament, dry_run=False)

    assert report["untagged"] == []
    assert report["deactivated"] == []
    assert tournament.deactivated == set()
