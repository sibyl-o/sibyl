"""Tests for the research registry module."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.research.registry import (
    VALID_CATEGORIES,
    VALID_STATUSES,
    ResearchEntry,
    ResearchRegistry,
    _dict_to_entry,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_entry(**overrides) -> ResearchEntry:
    """Create a ResearchEntry with sensible defaults."""
    defaults = {
        "item_id": "test-item",
        "title": "Test Research Item",
        "category": "calibration",
        "status": "proposed",
        "priority": 1,
        "effort": "low",
        "ev_impact": "moderate",
        "papers": [],
        "code_targets": [],
        "depends_on": [],
        "blocks": [],
        "new_deps": [],
        "domains": ["crypto"],
        "notes_file": "research/papers/test.md",
        "proposed_at": "2026-02-20T00:00:00+00:00",
    }
    defaults.update(overrides)
    return ResearchEntry(**defaults)


@pytest.fixture()
def registry_path(tmp_path: Path) -> Path:
    return tmp_path / "registry.json"


@pytest.fixture()
def registry(registry_path: Path) -> ResearchRegistry:
    return ResearchRegistry(path=registry_path)


@pytest.fixture()
def populated_registry(registry_path: Path) -> ResearchRegistry:
    """Registry with 4 items across different categories/priorities."""
    reg = ResearchRegistry(path=registry_path)
    reg.register(
        _make_entry(
            item_id="deep-ensemble",
            title="Deep Ensemble",
            category="ensemble",
            priority=1,
            effort="low",
            ev_impact="moderate",
            domains=["crypto", "nfl"],
        )
    )
    reg.register(
        _make_entry(
            item_id="venn-abers",
            title="Venn-ABERS Calibration",
            category="calibration",
            priority=2,
            effort="low",
            ev_impact="moderate",
            blocks=["conformal-prediction"],
            new_deps=["venn-abers"],
            domains=["crypto", "nfl"],
        )
    )
    reg.register(
        _make_entry(
            item_id="conformal-prediction",
            title="Conformal Prediction Sets",
            category="calibration",
            priority=2,
            effort="medium",
            ev_impact="significant",
            depends_on=["venn-abers"],
            domains=["crypto", "nfl"],
        )
    )
    reg.register(
        _make_entry(
            item_id="drift-detection",
            title="ADWIN Drift Detection",
            category="drift",
            priority=3,
            effort="medium",
            ev_impact="significant",
            domains=["crypto"],
        )
    )
    return reg


# ---------------------------------------------------------------------------
# ResearchEntry tests
# ---------------------------------------------------------------------------


class TestResearchEntry:
    def test_create_entry(self):
        entry = _make_entry()
        assert entry.item_id == "test-item"
        assert entry.title == "Test Research Item"
        assert entry.category == "calibration"
        assert entry.status == "proposed"
        assert entry.priority == 1
        assert entry.benchmark is None

    def test_entry_defaults(self):
        entry = _make_entry()
        assert entry.papers == []
        assert entry.code_targets == []
        assert entry.depends_on == []
        assert entry.evaluated_at is None
        assert entry.implemented_at is None
        assert entry.implemented_in_session is None

    def test_entry_with_papers(self):
        papers = [
            {
                "title": "Test Paper",
                "authors": "Smith",
                "year": "2024",
                "url": "https://example.com",
            }
        ]
        entry = _make_entry(papers=papers)
        assert len(entry.papers) == 1
        assert entry.papers[0]["title"] == "Test Paper"

    def test_entry_with_code_targets(self):
        targets = [
            {"file": "foo.py", "symbol": "Foo.bar", "action": "replace", "notes": "do stuff"},
        ]
        entry = _make_entry(code_targets=targets)
        assert len(entry.code_targets) == 1
        assert entry.code_targets[0]["action"] == "replace"


# ---------------------------------------------------------------------------
# ResearchRegistry CRUD tests
# ---------------------------------------------------------------------------


class TestRegistryRegister:
    def test_register_new_entry(self, registry: ResearchRegistry):
        entry = _make_entry()
        registry.register(entry)
        assert registry.get("test-item") is not None

    def test_register_invalid_status_raises(self, registry: ResearchRegistry):
        entry = _make_entry(status="invalid")
        with pytest.raises(ValueError, match="Invalid status"):
            registry.register(entry)

    def test_register_invalid_category_raises(self, registry: ResearchRegistry):
        entry = _make_entry(category="invalid")
        with pytest.raises(ValueError, match="Invalid category"):
            registry.register(entry)

    def test_register_overwrites_existing(self, registry: ResearchRegistry):
        registry.register(_make_entry(title="Original"))
        registry.register(_make_entry(title="Updated"))
        assert registry.get("test-item").title == "Updated"

    def test_register_creates_json_file(self, registry: ResearchRegistry, registry_path: Path):
        registry.register(_make_entry())
        assert registry_path.exists()
        data = json.loads(registry_path.read_text())
        assert "test-item" in data


class TestRegistryGet:
    def test_get_existing(self, populated_registry: ResearchRegistry):
        entry = populated_registry.get("deep-ensemble")
        assert entry is not None
        assert entry.title == "Deep Ensemble"

    def test_get_missing_returns_none(self, populated_registry: ResearchRegistry):
        assert populated_registry.get("nonexistent") is None


class TestRegistryListItems:
    def test_list_all(self, populated_registry: ResearchRegistry):
        items = populated_registry.list_items()
        assert len(items) == 4

    def test_list_sorted_by_priority_then_id(self, populated_registry: ResearchRegistry):
        items = populated_registry.list_items()
        assert items[0].item_id == "deep-ensemble"  # priority 1
        assert items[1].item_id == "conformal-prediction"  # priority 2, alphabetically first
        assert items[2].item_id == "venn-abers"  # priority 2
        assert items[3].item_id == "drift-detection"  # priority 3

    def test_filter_by_status(self, populated_registry: ResearchRegistry):
        items = populated_registry.list_items(status="proposed")
        assert len(items) == 4  # All are proposed

    def test_filter_by_category(self, populated_registry: ResearchRegistry):
        items = populated_registry.list_items(category="calibration")
        assert len(items) == 2
        ids = {e.item_id for e in items}
        assert ids == {"venn-abers", "conformal-prediction"}

    def test_filter_by_domain(self, populated_registry: ResearchRegistry):
        items = populated_registry.list_items(domain="nfl")
        assert len(items) == 3  # drift-detection is crypto-only
        assert all("nfl" in e.domains for e in items)

    def test_filter_by_priority(self, populated_registry: ResearchRegistry):
        items = populated_registry.list_items(priority=2)
        assert len(items) == 2

    def test_filter_returns_empty(self, populated_registry: ResearchRegistry):
        items = populated_registry.list_items(status="implemented")
        assert items == []

    def test_combined_filters(self, populated_registry: ResearchRegistry):
        items = populated_registry.list_items(category="calibration", domain="crypto")
        assert len(items) == 2


class TestRegistryUpdateStatus:
    def test_update_to_evaluating(self, populated_registry: ResearchRegistry):
        populated_registry.update_status("deep-ensemble", "evaluating")
        entry = populated_registry.get("deep-ensemble")
        assert entry.status == "evaluating"
        assert entry.evaluated_at is not None

    def test_update_to_implemented_with_session(self, populated_registry: ResearchRegistry):
        populated_registry.update_status("deep-ensemble", "implemented", session=32)
        entry = populated_registry.get("deep-ensemble")
        assert entry.status == "implemented"
        assert entry.implemented_at is not None
        assert entry.implemented_in_session == 32

    def test_update_missing_item_raises(self, populated_registry: ResearchRegistry):
        with pytest.raises(KeyError, match="not found"):
            populated_registry.update_status("nonexistent", "evaluating")

    def test_update_invalid_status_raises(self, populated_registry: ResearchRegistry):
        with pytest.raises(ValueError, match="Invalid status"):
            populated_registry.update_status("deep-ensemble", "bogus")

    def test_update_persists(self, populated_registry: ResearchRegistry, registry_path: Path):
        populated_registry.update_status("deep-ensemble", "evaluating")
        # Reload from disk
        fresh = ResearchRegistry(path=registry_path)
        assert fresh.get("deep-ensemble").status == "evaluating"


class TestRegistryBenchmark:
    def test_add_benchmark(self, populated_registry: ResearchRegistry):
        bm = {"baseline_auc": 0.893, "new_auc": 0.901, "delta": 0.008}
        populated_registry.add_benchmark("deep-ensemble", bm)
        entry = populated_registry.get("deep-ensemble")
        assert entry.benchmark == bm

    def test_add_benchmark_missing_raises(self, populated_registry: ResearchRegistry):
        with pytest.raises(KeyError, match="not found"):
            populated_registry.add_benchmark("nonexistent", {"auc": 0.9})

    def test_benchmark_persists(self, populated_registry: ResearchRegistry, registry_path: Path):
        bm = {"auc": 0.9}
        populated_registry.add_benchmark("deep-ensemble", bm)
        fresh = ResearchRegistry(path=registry_path)
        assert fresh.get("deep-ensemble").benchmark == bm


class TestRegistryRoadmap:
    def test_roadmap_groups_by_priority(self, populated_registry: ResearchRegistry):
        roadmap = populated_registry.get_roadmap()
        assert 1 in roadmap
        assert 2 in roadmap
        assert 3 in roadmap
        assert len(roadmap[1]) == 1  # deep-ensemble
        assert len(roadmap[2]) == 2  # venn-abers, conformal-prediction
        assert len(roadmap[3]) == 1  # drift-detection

    def test_roadmap_excludes_rejected(self, populated_registry: ResearchRegistry):
        populated_registry.update_status("drift-detection", "rejected")
        roadmap = populated_registry.get_roadmap()
        assert 3 not in roadmap

    def test_roadmap_excludes_deferred(self, populated_registry: ResearchRegistry):
        populated_registry.update_status("drift-detection", "deferred")
        roadmap = populated_registry.get_roadmap()
        assert 3 not in roadmap


class TestRegistryDependencies:
    def test_get_dependencies(self, populated_registry: ResearchRegistry):
        deps = populated_registry.get_dependencies("conformal-prediction")
        assert len(deps) == 1
        assert deps[0].item_id == "venn-abers"

    def test_get_dependencies_empty(self, populated_registry: ResearchRegistry):
        deps = populated_registry.get_dependencies("deep-ensemble")
        assert deps == []

    def test_get_dependencies_missing_item(self, populated_registry: ResearchRegistry):
        deps = populated_registry.get_dependencies("nonexistent")
        assert deps == []

    def test_get_blocked_by(self, populated_registry: ResearchRegistry):
        blocked = populated_registry.get_blocked_by("venn-abers")
        assert len(blocked) == 1
        assert blocked[0].item_id == "conformal-prediction"


# ---------------------------------------------------------------------------
# Persistence / roundtrip tests
# ---------------------------------------------------------------------------


class TestPersistence:
    def test_save_load_roundtrip(self, registry: ResearchRegistry, registry_path: Path):
        entry = _make_entry(
            papers=[
                {"title": "Paper", "authors": "Author", "year": "2024", "url": "https://x.com"}
            ],
            code_targets=[{"file": "a.py", "symbol": "Foo", "action": "replace", "notes": "test"}],
            benchmark={"auc": 0.95},
        )
        registry.register(entry)

        # Reload
        fresh = ResearchRegistry(path=registry_path)
        loaded = fresh.get("test-item")
        assert loaded is not None
        assert loaded.title == "Test Research Item"
        assert loaded.papers[0]["title"] == "Paper"
        assert loaded.code_targets[0]["file"] == "a.py"
        assert loaded.benchmark == {"auc": 0.95}

    def test_atomic_write(self, registry: ResearchRegistry, registry_path: Path):
        """No .tmp file left behind after save."""
        registry.register(_make_entry())
        assert not (registry_path.with_suffix(".tmp")).exists()

    def test_load_empty_registry(self, tmp_path: Path):
        """Registry with no file starts empty."""
        reg = ResearchRegistry(path=tmp_path / "empty.json")
        assert reg.list_items() == []

    def test_path_property(self, registry: ResearchRegistry, registry_path: Path):
        assert registry.path == registry_path


# ---------------------------------------------------------------------------
# dict_to_entry helper tests
# ---------------------------------------------------------------------------


class TestDictToEntry:
    def test_minimal_dict(self):
        entry = _dict_to_entry({"item_id": "foo"})
        assert entry.item_id == "foo"
        assert entry.title == ""
        assert entry.status == "proposed"
        assert entry.priority == 4
        assert entry.papers == []

    def test_full_dict(self):
        d = {
            "item_id": "bar",
            "title": "Bar",
            "category": "sizing",
            "status": "evaluating",
            "priority": 2,
            "effort": "high",
            "ev_impact": "significant",
            "papers": [{"title": "P"}],
            "code_targets": [{"file": "x.py"}],
            "depends_on": ["a"],
            "blocks": ["b"],
            "new_deps": ["numpy"],
            "domains": ["crypto"],
            "notes_file": "research/papers/bar.md",
            "proposed_at": "2026-01-01",
            "evaluated_at": "2026-02-01",
            "implemented_at": None,
            "implemented_in_session": None,
            "benchmark": {"auc": 0.9},
        }
        entry = _dict_to_entry(d)
        assert entry.title == "Bar"
        assert entry.effort == "high"
        assert entry.benchmark == {"auc": 0.9}


# ---------------------------------------------------------------------------
# Real registry.json loading test
# ---------------------------------------------------------------------------


class TestNewCategories:
    """Tests for the 3 new categories added in session 35."""

    def test_valid_categories_includes_new(self):
        assert "risk" in VALID_CATEGORIES
        assert "feature_selection" in VALID_CATEGORIES
        assert "backtesting" in VALID_CATEGORIES

    def test_register_risk_category(self, registry: ResearchRegistry):
        entry = _make_entry(item_id="risk-item", category="risk")
        registry.register(entry)
        assert registry.get("risk-item").category == "risk"

    def test_register_feature_selection_category(self, registry: ResearchRegistry):
        entry = _make_entry(item_id="fs-item", category="feature_selection")
        registry.register(entry)
        assert registry.get("fs-item").category == "feature_selection"

    def test_register_backtesting_category(self, registry: ResearchRegistry):
        entry = _make_entry(item_id="bt-item", category="backtesting")
        registry.register(entry)
        assert registry.get("bt-item").category == "backtesting"

    def test_filter_by_risk_category(self, registry: ResearchRegistry):
        registry.register(_make_entry(item_id="risk-1", category="risk", priority=1))
        registry.register(_make_entry(item_id="risk-2", category="risk", priority=2))
        registry.register(_make_entry(item_id="other", category="calibration", priority=1))
        items = registry.list_items(category="risk")
        assert len(items) == 2
        assert all(e.category == "risk" for e in items)

    def test_filter_by_feature_selection_category(self, registry: ResearchRegistry):
        registry.register(_make_entry(item_id="fs-1", category="feature_selection"))
        registry.register(_make_entry(item_id="other", category="ensemble"))
        items = registry.list_items(category="feature_selection")
        assert len(items) == 1
        assert items[0].item_id == "fs-1"

    def test_filter_by_backtesting_category(self, registry: ResearchRegistry):
        registry.register(_make_entry(item_id="bt-1", category="backtesting"))
        registry.register(_make_entry(item_id="other", category="drift"))
        items = registry.list_items(category="backtesting")
        assert len(items) == 1
        assert items[0].item_id == "bt-1"

    def test_all_nine_categories_accepted(self, registry: ResearchRegistry):
        """All 9 categories (6 original + 3 new) are accepted."""
        all_categories = [
            "calibration",
            "ensemble",
            "sizing",
            "drift",
            "regime",
            "execution",
            "risk",
            "feature_selection",
            "backtesting",
        ]
        for i, cat in enumerate(all_categories):
            registry.register(_make_entry(item_id=f"cat-{i}", category=cat))
        assert len(registry.list_items()) == len(all_categories)

    def test_new_p5_categories_accepted(self, registry: ResearchRegistry):
        """New P5 categories (deep_learning, microstructure, llm_signals) are valid."""
        for cat in ("deep_learning", "microstructure", "llm_signals"):
            entry = _make_entry(item_id=f"{cat}-test", category=cat)
            registry.register(entry)
            assert registry.get(f"{cat}-test").category == cat

    def test_equities_category_accepted(self, registry: ResearchRegistry):
        entry = _make_entry(item_id="eq-test", category="equities")
        registry.register(entry)
        assert registry.get("eq-test").category == "equities"

    def test_sports_category_accepted(self, registry: ResearchRegistry):
        entry = _make_entry(item_id="sp-test", category="sports")
        registry.register(entry)
        assert registry.get("sp-test").category == "sports"

    def test_valid_categories_has_22(self):
        """22 total categories matching research/index.json."""
        assert len(VALID_CATEGORIES) == 22
        assert "deep_learning" in VALID_CATEGORIES
        assert "microstructure" in VALID_CATEGORIES
        assert "llm_signals" in VALID_CATEGORIES
        assert "infrastructure" in VALID_CATEGORIES
        assert "weather" in VALID_CATEGORIES
        assert "equities" in VALID_CATEGORIES
        assert "sports" in VALID_CATEGORIES
        assert "options" in VALID_CATEGORIES


# ---------------------------------------------------------------------------
# Multi-file registry tests
# ---------------------------------------------------------------------------


def _create_multi_file_structure(base_dir: Path) -> Path:
    """Create a multi-file registry structure with index.json + categories/*.json."""
    registry_dir = base_dir / "research"
    registry_dir.mkdir()
    categories_dir = registry_dir / "categories"
    categories_dir.mkdir()

    # calibration.json — 1 item
    cal_data = {
        "venn-abers": {
            "title": "Venn-ABERS Calibration",
            "category": "calibration",
            "status": "implemented",
            "priority": 2,
            "effort": "low",
            "ev_impact": "moderate",
            "papers": [],
            "code_targets": [],
            "depends_on": [],
            "blocks": [],
            "new_deps": [],
            "domains": ["crypto", "nfl"],
            "notes_file": "",
            "proposed_at": "2026-01-01",
            "evaluated_at": None,
            "implemented_at": "2026-02-01",
            "implemented_in_session": 5,
            "benchmark": None,
        },
    }
    (categories_dir / "calibration.json").write_text(
        json.dumps(cal_data, indent=2) + "\n",
    )

    # ensemble.json — 1 item
    ens_data = {
        "deep-ensemble": {
            "title": "Deep Ensemble",
            "category": "ensemble",
            "status": "proposed",
            "priority": 1,
            "effort": "low",
            "ev_impact": "moderate",
            "papers": [],
            "code_targets": [],
            "depends_on": [],
            "blocks": [],
            "new_deps": [],
            "domains": ["crypto"],
            "notes_file": "",
            "proposed_at": "2026-01-15",
            "evaluated_at": None,
            "implemented_at": None,
            "implemented_in_session": None,
            "benchmark": None,
        },
    }
    (categories_dir / "ensemble.json").write_text(
        json.dumps(ens_data, indent=2) + "\n",
    )

    # index.json
    index = {
        "categories": {
            "calibration": "calibration.json",
            "ensemble": "ensemble.json",
        },
    }
    (registry_dir / "index.json").write_text(json.dumps(index, indent=2) + "\n")

    return registry_dir


class TestMultiFileRegistry:
    """Tests for the multi-file per-category registry mode."""

    @pytest.fixture()
    def registry_dir(self, tmp_path: Path) -> Path:
        return _create_multi_file_structure(tmp_path)

    def test_load_from_directory(self, registry_dir: Path):
        """Multi-file mode loads items from all category files."""
        reg = ResearchRegistry(registry_dir=registry_dir)
        items = reg.list_items()
        assert len(items) == 2

    def test_get_item_from_multi_file(self, registry_dir: Path):
        """Retrieves an item by ID from a category file."""
        reg = ResearchRegistry(registry_dir=registry_dir)
        entry = reg.get("venn-abers")
        assert entry is not None
        assert entry.title == "Venn-ABERS Calibration"
        assert entry.category == "calibration"
        assert entry.status == "implemented"

    def test_save_writes_to_correct_category_file(self, registry_dir: Path):
        """Updating status writes only to that category's file."""
        reg = ResearchRegistry(registry_dir=registry_dir)
        reg.update_status("deep-ensemble", "evaluating")

        # Verify the ensemble file was updated
        ens_path = registry_dir / "categories" / "ensemble.json"
        ens_data = json.loads(ens_path.read_text())
        assert ens_data["deep-ensemble"]["status"] == "evaluating"

        # Verify the calibration file was NOT rewritten (still has original content)
        cal_path = registry_dir / "categories" / "calibration.json"
        cal_data = json.loads(cal_path.read_text())
        assert cal_data["venn-abers"]["status"] == "implemented"

    def test_register_new_item_creates_category_file(self, registry_dir: Path):
        """Registering into a new category auto-creates the category file."""
        reg = ResearchRegistry(registry_dir=registry_dir)
        reg.register(
            _make_entry(
                item_id="drift-new",
                category="drift",
                priority=3,
            )
        )

        drift_path = registry_dir / "categories" / "drift.json"
        assert drift_path.exists()
        drift_data = json.loads(drift_path.read_text())
        assert "drift-new" in drift_data

    def test_register_updates_index(self, registry_dir: Path):
        """New category is added to index.json."""
        reg = ResearchRegistry(registry_dir=registry_dir)
        reg.register(
            _make_entry(
                item_id="risk-new",
                category="risk",
                priority=2,
            )
        )

        index_data = json.loads((registry_dir / "index.json").read_text())
        assert "risk" in index_data["categories"]
        assert index_data["categories"]["risk"] == "risk.json"

    def test_list_categories(self, registry_dir: Path):
        """Returns sorted list of categories with entries."""
        reg = ResearchRegistry(registry_dir=registry_dir)
        cats = reg.list_categories()
        assert cats == ["calibration", "ensemble"]

    def test_get_category_stats(self, registry_dir: Path):
        """Returns per-category status counts."""
        reg = ResearchRegistry(registry_dir=registry_dir)
        stats = reg.get_category_stats()
        assert stats == {
            "calibration": {"implemented": 1},
            "ensemble": {"proposed": 1},
        }

    def test_backwards_compat_single_file(self, tmp_path: Path):
        """registry.json works when index.json is absent (single-file fallback)."""
        registry_dir = tmp_path / "research"
        registry_dir.mkdir()
        single_data = {
            "item-a": {
                "title": "Item A",
                "category": "calibration",
                "status": "proposed",
                "priority": 1,
                "effort": "low",
                "ev_impact": "moderate",
            },
        }
        (registry_dir / "registry.json").write_text(
            json.dumps(single_data, indent=2) + "\n",
        )

        reg = ResearchRegistry(registry_dir=registry_dir)
        items = reg.list_items()
        assert len(items) == 1
        assert items[0].item_id == "item-a"

    def test_phase_filter(self, registry_dir: Path):
        """Priority filter works across multi-file categories."""
        reg = ResearchRegistry(registry_dir=registry_dir)
        p1 = reg.list_items(priority=1)
        assert len(p1) == 1
        assert p1[0].item_id == "deep-ensemble"

        p2 = reg.list_items(priority=2)
        assert len(p2) == 1
        assert p2[0].item_id == "venn-abers"


class TestRealRegistry:
    """Tests against the production research registry (multi-file mode)."""

    @staticmethod
    def _load_production_registry() -> ResearchRegistry | None:
        """Load the production registry, skipping if not available."""
        index = Path("research/index.json")
        single = Path("research/registry.json")
        if index.exists():
            return ResearchRegistry(registry_dir="research")
        if single.exists():
            return ResearchRegistry(path=single)
        return None

    def test_load_production_registry(self):
        """Verify the actual research registry is well-formed."""
        reg = self._load_production_registry()
        if reg is None:
            pytest.skip("research registry not found (running from non-project root)")

        items = reg.list_items()
        assert len(items) >= 33  # 12 original + 21 new items (session 35)

        # Verify all statuses are valid
        for item in items:
            assert item.status in VALID_STATUSES
            assert item.category in VALID_CATEGORIES

        # Verify dependency consistency
        all_ids = {e.item_id for e in items}
        for item in items:
            for dep in item.depends_on:
                assert dep in all_ids, f"{item.item_id} depends on unknown '{dep}'"

    def test_production_registry_new_categories_present(self):
        """Verify new categories are populated in the production registry."""
        reg = self._load_production_registry()
        if reg is None:
            pytest.skip("research registry not found (running from non-project root)")

        risk_items = reg.list_items(category="risk")
        assert len(risk_items) >= 2  # evt-cvar, liquidity-scoring, drawdown-prediction

        fs_items = reg.list_items(category="feature_selection")
        assert len(fs_items) >= 2  # boruta-shap, target-permutation

        bt_items = reg.list_items(category="backtesting")
        assert len(bt_items) >= 2  # cpcv-backtest, tail-gan

    def test_production_registry_cross_domain_coverage(self):
        """Verify items span all 5 domains."""
        reg = self._load_production_registry()
        if reg is None:
            pytest.skip("research registry not found (running from non-project root)")

        all_domains = set()
        for item in reg.list_items():
            all_domains.update(item.domains)
        assert all_domains >= {"crypto", "nfl", "mlb", "nhl", "economics"}

    def test_production_registry_blocks_consistency(self):
        """Verify that blocks references point to existing items."""
        reg = self._load_production_registry()
        if reg is None:
            pytest.skip("research registry not found (running from non-project root)")

        all_ids = {e.item_id for e in reg.list_items()}
        for item in reg.list_items():
            for blocked in item.blocks:
                assert blocked in all_ids, f"{item.item_id} blocks unknown '{blocked}'"

    def test_production_registry_index_categories_match(self):
        """Verify index.json categories match actual category files."""
        research_dir = Path("research")
        if not (research_dir / "index.json").exists():
            pytest.skip("research/index.json not found")
        index = json.loads((research_dir / "index.json").read_text())
        for cat_name, cat_file in index["categories"].items():
            cat_path = research_dir / "categories" / cat_file
            assert cat_path.exists(), f"Category file missing: {cat_path}"

    def test_production_registry_has_p5_categories(self):
        """Verify P5 category files exist."""
        research_dir = Path("research")
        if not (research_dir / "index.json").exists():
            pytest.skip("research/index.json not found")
        index = json.loads((research_dir / "index.json").read_text())
        for cat in ("deep_learning", "microstructure", "llm_signals"):
            assert cat in index["categories"], f"Missing P5 category: {cat}"


# ---------------------------------------------------------------------------
# CLI tests
# ---------------------------------------------------------------------------


class TestCLI:
    @pytest.fixture(autouse=True)
    def _setup_cli(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """Redirect registry path for CLI tests."""
        self.registry_path = tmp_path / "registry.json"
        # Populate a small registry
        reg = ResearchRegistry(path=self.registry_path)
        reg.register(
            _make_entry(
                item_id="deep-ensemble",
                title="Deep Ensemble",
                category="ensemble",
                priority=1,
                domains=["crypto"],
            )
        )
        reg.register(
            _make_entry(
                item_id="venn-abers",
                title="Venn-ABERS",
                category="calibration",
                priority=2,
                domains=["crypto", "nfl"],
            )
        )
        # Patch default path by capturing the real __init__ first
        _real_init = ResearchRegistry.__init__
        registry_path = self.registry_path
        monkeypatch.setattr(
            "sibyl.research.registry.ResearchRegistry.__init__",
            lambda self_inner, path=registry_path: _real_init(self_inner, path=path),
        )

    def test_research_list(self):
        from typer.testing import CliRunner

        from sibyl.cli import app

        runner = CliRunner()
        result = runner.invoke(app, ["research", "list"])
        assert result.exit_code == 0
        # Rich truncates columns in narrow terminals — check partial match
        assert "deep-en" in result.output
        assert "venn-ab" in result.output

    def test_research_list_filter_category(self):
        from typer.testing import CliRunner

        from sibyl.cli import app

        runner = CliRunner()
        result = runner.invoke(app, ["research", "list", "--category", "calibration"])
        assert result.exit_code == 0
        assert "venn-ab" in result.output
        assert "deep-en" not in result.output

    def test_research_show(self):
        from typer.testing import CliRunner

        from sibyl.cli import app

        runner = CliRunner()
        result = runner.invoke(app, ["research", "show", "deep-ensemble"])
        assert result.exit_code == 0
        assert "Deep Ensemble" in result.output
        assert "ensemble" in result.output

    def test_research_show_not_found(self):
        from typer.testing import CliRunner

        from sibyl.cli import app

        runner = CliRunner()
        result = runner.invoke(app, ["research", "show", "nonexistent"])
        assert result.exit_code == 1

    def test_research_roadmap(self):
        from typer.testing import CliRunner

        from sibyl.cli import app

        runner = CliRunner()
        result = runner.invoke(app, ["research", "roadmap"])
        assert result.exit_code == 0
        assert "Phase 1" in result.output
        assert "Phase 2" in result.output

    def test_research_status_update(self):
        from typer.testing import CliRunner

        from sibyl.cli import app

        runner = CliRunner()
        result = runner.invoke(app, ["research", "status", "deep-ensemble", "evaluating"])
        assert result.exit_code == 0
        assert "evaluating" in result.output

    def test_research_status_not_found(self):
        from typer.testing import CliRunner

        from sibyl.cli import app

        runner = CliRunner()
        result = runner.invoke(app, ["research", "status", "nonexistent", "evaluating"])
        assert result.exit_code == 1

    def test_research_benchmark(self):
        from typer.testing import CliRunner

        from sibyl.cli import app

        runner = CliRunner()
        result = runner.invoke(
            app,
            ["research", "benchmark", "deep-ensemble", "auc=0.901", "brier=0.131"],
        )
        assert result.exit_code == 0
        assert "0.901" in result.output

    def test_research_benchmark_invalid_format(self):
        from typer.testing import CliRunner

        from sibyl.cli import app

        runner = CliRunner()
        result = runner.invoke(app, ["research", "benchmark", "deep-ensemble", "bad_format"])
        assert result.exit_code == 1

    def test_research_list_phase_filter(self):
        from typer.testing import CliRunner

        from sibyl.cli import app

        runner = CliRunner()
        result = runner.invoke(app, ["research", "list", "--phase", "p1_p4"])
        assert result.exit_code == 0

    def test_research_categories(self):
        from typer.testing import CliRunner

        from sibyl.cli import app

        runner = CliRunner()
        result = runner.invoke(app, ["research", "categories"])
        assert result.exit_code == 0
        assert "calibration" in result.output.lower()
