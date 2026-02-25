# P5 Research Registry — Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal**: Refactor the research registry from single-file to per-category sub-registries and populate 63 new P5 research items across 4 themes (Deep Learning, Microstructure, LLM Signals, Execution).

**Architecture**: Split `research/registry.json` (78 items, 3760 lines) into 16 per-category JSON files under `research/categories/`, governed by `research/index.json` manifest. Refactor `ResearchRegistry` class to discover and load all category files, with dirty-tracking for targeted saves. Add `--phase` filter and `sibyl research categories` CLI subcommand. Backwards-compatible: falls back to single `registry.json` if `index.json` absent.

**Tech Stack**: Python 3.13, dataclasses, JSON, typer CLI, pytest

---

## Current State

- `src/sibyl/research/registry.py` — 221 LOC, `ResearchRegistry` class (single-file JSON)
- `research/registry.json` — 78 items (66 P1-P4 + 12 P5), 3760 lines
- `tests/unit/research/test_registry.py` — 635 lines, 50 tests
- `src/sibyl/cli/__init__.py` — research CLI at lines 2632-2857 (5 subcommands)
- 13 existing categories in `VALID_CATEGORIES`

---

## Task 1: Add 3 New Categories to VALID_CATEGORIES

**Files:**
- Modify: `src/sibyl/research/registry.py:15-19`
- Test: `tests/unit/research/test_registry.py`

**Step 1: Write the failing test**

Add to `tests/unit/research/test_registry.py`, in `TestNewCategories`:

```python
def test_new_p5_categories_accepted(self, registry: ResearchRegistry):
    """New P5 categories (deep_learning, microstructure, llm_signals) are valid."""
    for cat in ("deep_learning", "microstructure", "llm_signals"):
        entry = _make_entry(item_id=f"{cat}-test", category=cat)
        registry.register(entry)
        assert registry.get(f"{cat}-test").category == cat

def test_valid_categories_has_16(self):
    """16 total categories after P5 additions."""
    assert len(VALID_CATEGORIES) == 16
    assert "deep_learning" in VALID_CATEGORIES
    assert "microstructure" in VALID_CATEGORIES
    assert "llm_signals" in VALID_CATEGORIES
```

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/unit/research/test_registry.py::TestNewCategories::test_new_p5_categories_accepted -v`
Expected: FAIL — `ValueError: Invalid category 'deep_learning'`

**Step 3: Implement — add 3 new categories**

In `src/sibyl/research/registry.py:15-19`, update `VALID_CATEGORIES`:

```python
VALID_CATEGORIES = frozenset(
    {"calibration", "ensemble", "sizing", "drift", "regime", "execution",
     "risk", "feature_selection", "feature_engineering", "backtesting",
     "monitoring", "portfolio", "strategy",
     "deep_learning", "microstructure", "llm_signals"}
)
```

**Step 4: Run test to verify it passes**

Run: `uv run pytest tests/unit/research/test_registry.py::TestNewCategories -v`
Expected: PASS

**Step 5: Commit**

```bash
git add src/sibyl/research/registry.py tests/unit/research/test_registry.py
git commit -m "Add 3 new P5 research categories: deep_learning, microstructure, llm_signals"
```

---

## Task 2: Refactor ResearchRegistry for Multi-File Loading

**Files:**
- Modify: `src/sibyl/research/registry.py:66-196`
- Test: `tests/unit/research/test_registry.py`

**Step 1: Write failing tests for multi-file mode**

Add new test class to `tests/unit/research/test_registry.py`:

```python
class TestMultiFileRegistry:
    """Tests for per-category sub-registry loading."""

    @pytest.fixture()
    def registry_dir(self, tmp_path: Path) -> Path:
        """Create a multi-file registry structure."""
        categories_dir = tmp_path / "categories"
        categories_dir.mkdir()

        # Create index.json
        index = {
            "categories": {
                "calibration": {
                    "file": "categories/calibration.json",
                    "description": "Calibration research",
                },
                "ensemble": {
                    "file": "categories/ensemble.json",
                    "description": "Ensemble methods",
                },
            }
        }
        (tmp_path / "index.json").write_text(json.dumps(index))

        # Create category files
        cal_data = {
            "venn-abers": {
                "title": "Venn-ABERS",
                "category": "calibration",
                "status": "implemented",
                "priority": 2,
                "effort": "low",
                "ev_impact": "moderate",
            }
        }
        (categories_dir / "calibration.json").write_text(json.dumps(cal_data))

        ens_data = {
            "deep-ensemble": {
                "title": "Deep Ensemble",
                "category": "ensemble",
                "status": "proposed",
                "priority": 1,
                "effort": "low",
                "ev_impact": "moderate",
            }
        }
        (categories_dir / "ensemble.json").write_text(json.dumps(ens_data))

        return tmp_path

    def test_load_from_directory(self, registry_dir: Path):
        reg = ResearchRegistry(registry_dir=registry_dir)
        assert len(reg.list_items()) == 2

    def test_get_item_from_multi_file(self, registry_dir: Path):
        reg = ResearchRegistry(registry_dir=registry_dir)
        entry = reg.get("venn-abers")
        assert entry is not None
        assert entry.category == "calibration"

    def test_save_writes_to_correct_category_file(self, registry_dir: Path):
        reg = ResearchRegistry(registry_dir=registry_dir)
        reg.update_status("deep-ensemble", "evaluating")
        # Verify only ensemble.json changed
        ens_data = json.loads((registry_dir / "categories" / "ensemble.json").read_text())
        assert ens_data["deep-ensemble"]["status"] == "evaluating"
        # calibration.json unchanged
        cal_data = json.loads((registry_dir / "categories" / "calibration.json").read_text())
        assert cal_data["venn-abers"]["status"] == "implemented"

    def test_register_new_item_creates_category_file(self, registry_dir: Path):
        reg = ResearchRegistry(registry_dir=registry_dir)
        entry = _make_entry(item_id="new-risk", category="risk")
        reg.register(entry)
        risk_file = registry_dir / "categories" / "risk.json"
        assert risk_file.exists()
        data = json.loads(risk_file.read_text())
        assert "new-risk" in data

    def test_register_updates_index(self, registry_dir: Path):
        reg = ResearchRegistry(registry_dir=registry_dir)
        entry = _make_entry(item_id="new-risk", category="risk")
        reg.register(entry)
        index = json.loads((registry_dir / "index.json").read_text())
        assert "risk" in index["categories"]

    def test_list_categories(self, registry_dir: Path):
        reg = ResearchRegistry(registry_dir=registry_dir)
        cats = reg.list_categories()
        assert "calibration" in cats
        assert "ensemble" in cats

    def test_get_category_stats(self, registry_dir: Path):
        reg = ResearchRegistry(registry_dir=registry_dir)
        stats = reg.get_category_stats()
        assert stats["calibration"]["implemented"] == 1
        assert stats["ensemble"]["proposed"] == 1

    def test_backwards_compat_single_file(self, tmp_path: Path):
        """Falls back to registry.json when index.json is absent."""
        reg_file = tmp_path / "registry.json"
        data = {
            "test-item": {
                "title": "Test",
                "category": "calibration",
                "status": "proposed",
                "priority": 1,
                "effort": "low",
                "ev_impact": "moderate",
            }
        }
        reg_file.write_text(json.dumps(data))
        reg = ResearchRegistry(registry_dir=tmp_path)
        assert len(reg.list_items()) == 1
        assert reg.get("test-item") is not None

    def test_phase_filter(self, registry_dir: Path):
        reg = ResearchRegistry(registry_dir=registry_dir)
        p1 = reg.list_items(priority=1)
        p2 = reg.list_items(priority=2)
        assert len(p1) == 1
        assert len(p2) == 1
        assert p1[0].item_id == "deep-ensemble"
        assert p2[0].item_id == "venn-abers"
```

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/research/test_registry.py::TestMultiFileRegistry -v`
Expected: FAIL — `TypeError: __init__() got an unexpected keyword argument 'registry_dir'`

**Step 3: Implement multi-file ResearchRegistry**

Rewrite `ResearchRegistry` in `src/sibyl/research/registry.py`:

```python
class ResearchRegistry:
    """JSON-backed catalog of research items with query/update operations.

    Supports two modes:
    1. Multi-file: registry_dir with index.json + categories/*.json
    2. Single-file fallback: registry_dir/registry.json (legacy)
    """

    def __init__(
        self,
        registry_dir: str | Path = "research",
        *,
        path: str | Path | None = None,
    ) -> None:
        # Legacy single-file mode via path= kwarg
        if path is not None:
            self._dir = Path(path).parent
            self._single_file = Path(path)
            self._multi_file = False
        else:
            self._dir = Path(registry_dir)
            self._single_file = self._dir / "registry.json"
            self._multi_file = (self._dir / "index.json").exists()

        self._entries: dict[str, ResearchEntry] = {}
        self._category_files: dict[str, Path] = {}  # category → file path
        self._dirty: set[str] = set()  # dirty category names
        self._load()

    @property
    def path(self) -> Path:
        """Legacy path property for backwards compatibility."""
        return self._single_file

    def register(self, entry: ResearchEntry) -> None:
        """Add or update a research entry."""
        if entry.status not in VALID_STATUSES:
            msg = f"Invalid status '{entry.status}'. Valid: {sorted(VALID_STATUSES)}"
            raise ValueError(msg)
        if entry.category not in VALID_CATEGORIES:
            msg = f"Invalid category '{entry.category}'. Valid: {sorted(VALID_CATEGORIES)}"
            raise ValueError(msg)
        self._entries[entry.item_id] = entry
        if self._multi_file:
            self._dirty.add(entry.category)
            # Ensure category is tracked
            if entry.category not in self._category_files:
                cat_path = self._dir / "categories" / f"{entry.category}.json"
                self._category_files[entry.category] = cat_path
                self._save_index()
        self._save()

    def get(self, item_id: str) -> ResearchEntry | None:
        """Get a research entry by ID."""
        return self._entries.get(item_id)

    def list_items(
        self,
        *,
        status: str | None = None,
        category: str | None = None,
        domain: str | None = None,
        priority: int | None = None,
    ) -> list[ResearchEntry]:
        """List items with optional filters."""
        entries = list(self._entries.values())
        if status:
            entries = [e for e in entries if e.status == status]
        if category:
            entries = [e for e in entries if e.category == category]
        if domain:
            entries = [e for e in entries if domain in e.domains]
        if priority is not None:
            entries = [e for e in entries if e.priority == priority]
        return sorted(entries, key=lambda e: (e.priority, e.item_id))

    def update_status(self, item_id: str, status: str, **kwargs: Any) -> None:
        """Update an item's status and optionally other fields."""
        entry = self._entries.get(item_id)
        if entry is None:
            msg = f"Research item '{item_id}' not found"
            raise KeyError(msg)
        if status not in VALID_STATUSES:
            msg = f"Invalid status '{status}'. Valid: {sorted(VALID_STATUSES)}"
            raise ValueError(msg)

        entry.status = status
        now = datetime.now(UTC).isoformat()

        if status == "evaluating":
            entry.evaluated_at = now
        elif status == "implemented":
            entry.implemented_at = now
            if "session" in kwargs:
                entry.implemented_in_session = kwargs["session"]

        if self._multi_file:
            self._dirty.add(entry.category)
        self._save()

    def add_benchmark(self, item_id: str, benchmark: dict[str, Any]) -> None:
        """Record benchmark results for an item."""
        entry = self._entries.get(item_id)
        if entry is None:
            msg = f"Research item '{item_id}' not found"
            raise KeyError(msg)
        entry.benchmark = benchmark
        if self._multi_file:
            self._dirty.add(entry.category)
        self._save()

    def get_roadmap(self) -> dict[int, list[ResearchEntry]]:
        """Return items grouped by priority phase."""
        roadmap: dict[int, list[ResearchEntry]] = {}
        for entry in self._entries.values():
            if entry.status in ("rejected", "deferred"):
                continue
            roadmap.setdefault(entry.priority, []).append(entry)
        for items in roadmap.values():
            items.sort(key=lambda e: e.item_id)
        return dict(sorted(roadmap.items()))

    def get_dependencies(self, item_id: str) -> list[ResearchEntry]:
        """Get all items that this item depends on."""
        entry = self._entries.get(item_id)
        if entry is None:
            return []
        return [
            self._entries[dep_id]
            for dep_id in entry.depends_on
            if dep_id in self._entries
        ]

    def get_blocked_by(self, item_id: str) -> list[ResearchEntry]:
        """Get items that are blocked by this item."""
        return [
            e for e in self._entries.values()
            if item_id in e.depends_on
        ]

    def list_categories(self) -> list[str]:
        """Return all categories that have items."""
        cats = {e.category for e in self._entries.values()}
        return sorted(cats)

    def get_category_stats(self) -> dict[str, dict[str, int]]:
        """Return per-category counts by status."""
        stats: dict[str, dict[str, int]] = {}
        for entry in self._entries.values():
            if entry.category not in stats:
                stats[entry.category] = {}
            stats[entry.category][entry.status] = (
                stats[entry.category].get(entry.status, 0) + 1
            )
        return dict(sorted(stats.items()))

    def save(self) -> None:
        """Public save method."""
        self._save()

    def _load(self) -> None:
        """Load registry — multi-file or single-file fallback."""
        if self._multi_file:
            self._load_multi()
        elif self._single_file.exists():
            self._load_single(self._single_file)

    def _load_multi(self) -> None:
        """Load from index.json + category files."""
        index_path = self._dir / "index.json"
        index = json.loads(index_path.read_text())
        for cat_name, cat_info in index.get("categories", {}).items():
            cat_path = self._dir / cat_info["file"]
            self._category_files[cat_name] = cat_path
            if cat_path.exists():
                data = json.loads(cat_path.read_text())
                for item_id, entry_data in data.items():
                    entry_data["item_id"] = item_id
                    self._entries[item_id] = _dict_to_entry(entry_data)

    def _load_single(self, path: Path) -> None:
        """Load from a single JSON file (legacy mode)."""
        data = json.loads(path.read_text())
        for item_id, entry_data in data.items():
            entry_data["item_id"] = item_id
            self._entries[item_id] = _dict_to_entry(entry_data)

    def _save(self) -> None:
        """Persist registry — multi-file or single-file."""
        if self._multi_file:
            self._save_multi()
        else:
            self._save_single()

    def _save_multi(self) -> None:
        """Write only dirty category files."""
        categories_dir = self._dir / "categories"
        categories_dir.mkdir(parents=True, exist_ok=True)

        # If no dirty tracking yet (e.g. register sets it), save all
        cats_to_save = self._dirty if self._dirty else set(self._category_files.keys())

        for cat in cats_to_save:
            cat_entries = {
                item_id: entry
                for item_id, entry in sorted(self._entries.items())
                if entry.category == cat
            }
            if not cat_entries:
                continue
            data = {}
            for item_id, entry in cat_entries.items():
                d = asdict(entry)
                d.pop("item_id")
                data[item_id] = d

            cat_path = self._category_files.get(
                cat, categories_dir / f"{cat}.json"
            )
            tmp = cat_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2, default=str) + "\n")
            tmp.rename(cat_path)

        self._dirty.clear()

    def _save_single(self) -> None:
        """Write to single JSON file (legacy mode)."""
        self._single_file.parent.mkdir(parents=True, exist_ok=True)
        data = {}
        for item_id, entry in sorted(self._entries.items()):
            d = asdict(entry)
            d.pop("item_id")
            data[item_id] = d
        tmp = self._single_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, default=str) + "\n")
        tmp.rename(self._single_file)

    def _save_index(self) -> None:
        """Update index.json with current category mappings."""
        index_path = self._dir / "index.json"
        index: dict[str, Any] = {}
        if index_path.exists():
            index = json.loads(index_path.read_text())
        cats = index.setdefault("categories", {})
        for cat_name, cat_path in sorted(self._category_files.items()):
            if cat_name not in cats:
                cats[cat_name] = {
                    "file": str(cat_path.relative_to(self._dir)),
                    "description": "",
                }
        tmp = index_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(index, indent=2) + "\n")
        tmp.rename(index_path)
```

**Step 4: Run tests**

Run: `uv run pytest tests/unit/research/test_registry.py -v`
Expected: ALL PASS (both old single-file tests via `path=` kwarg, and new multi-file tests)

**Step 5: Commit**

```bash
git add src/sibyl/research/registry.py tests/unit/research/test_registry.py
git commit -m "Refactor ResearchRegistry for per-category multi-file loading"
```

---

## Task 3: Write Migration Script and Run It

**Files:**
- Create: `scripts/migrate_registry.py`
- Create: `research/index.json`
- Create: `research/categories/*.json` (16 files)
- Remove: `research/registry.json` (after migration)

**Step 1: Write migration script**

Create `scripts/migrate_registry.py`:

```python
#!/usr/bin/env python3
"""Migrate research/registry.json to per-category sub-registries."""

import json
from collections import defaultdict
from pathlib import Path

CATEGORY_DESCRIPTIONS = {
    "backtesting": "Backtesting methodology and validation",
    "calibration": "Probability calibration and reliability",
    "deep_learning": "Neural architectures for time series prediction",
    "drift": "Distribution drift and concept drift detection",
    "ensemble": "Model ensemble and combination methods",
    "execution": "Trade execution, order routing, cost modeling",
    "feature_engineering": "Feature construction and transformation",
    "feature_selection": "Feature selection and importance analysis",
    "llm_signals": "LLM-powered signal generation and analysis",
    "microstructure": "Market microstructure analysis and modeling",
    "monitoring": "Production monitoring and diagnostics",
    "portfolio": "Portfolio construction and allocation",
    "regime": "Market regime detection and adaptation",
    "risk": "Risk measurement and management",
    "sizing": "Position sizing and Kelly criterion",
    "strategy": "Trading strategy research",
}

def migrate():
    src = Path("research/registry.json")
    if not src.exists():
        print(f"ERROR: {src} not found")
        return

    data = json.loads(src.read_text())
    print(f"Loaded {len(data)} items from {src}")

    # Group by category
    by_cat: dict[str, dict] = defaultdict(dict)
    for item_id, entry in data.items():
        cat = entry.get("category", "uncategorized")
        by_cat[cat][item_id] = entry

    # Create categories directory
    cat_dir = Path("research/categories")
    cat_dir.mkdir(exist_ok=True)

    # Write per-category files
    index_cats = {}
    for cat, items in sorted(by_cat.items()):
        cat_file = cat_dir / f"{cat}.json"
        cat_file.write_text(json.dumps(dict(sorted(items.items())), indent=2, default=str) + "\n")
        print(f"  {cat}.json: {len(items)} items")
        index_cats[cat] = {
            "file": f"categories/{cat}.json",
            "description": CATEGORY_DESCRIPTIONS.get(cat, ""),
        }

    # Add empty entries for new P5 categories not yet in registry
    for cat in ("deep_learning", "microstructure", "llm_signals"):
        if cat not in index_cats:
            cat_file = cat_dir / f"{cat}.json"
            cat_file.write_text("{}\n")
            print(f"  {cat}.json: 0 items (new category)")
            index_cats[cat] = {
                "file": f"categories/{cat}.json",
                "description": CATEGORY_DESCRIPTIONS.get(cat, ""),
            }

    # Write index.json
    index = {"categories": dict(sorted(index_cats.items()))}
    index_path = Path("research/index.json")
    index_path.write_text(json.dumps(index, indent=2) + "\n")
    print(f"\nWrote {index_path} with {len(index_cats)} categories")

    # Verify roundtrip
    from sibyl.research.registry import ResearchRegistry
    reg = ResearchRegistry(registry_dir="research")
    loaded = reg.list_items()
    assert len(loaded) == len(data), f"Roundtrip failed: {len(loaded)} != {len(data)}"
    print(f"Roundtrip verified: {len(loaded)} items")

    # Remove old file
    src.rename(src.with_suffix(".json.bak"))
    print(f"\nMigration complete. Old file backed up to {src.with_suffix('.json.bak')}")

if __name__ == "__main__":
    migrate()
```

**Step 2: Run migration**

Run: `cd /home/dro/rice/sibyl && uv run python scripts/migrate_registry.py`
Expected: All 78 items split across 13 category files, index.json created, roundtrip verified.

**Step 3: Verify structure**

Run: `ls -la research/categories/ && cat research/index.json`
Expected: 16 JSON files (13 populated + 3 empty new categories), index.json with all 16 entries.

**Step 4: Delete backup and migration script**

```bash
rm research/registry.json.bak
```

**Step 5: Commit**

```bash
git add research/index.json research/categories/ scripts/migrate_registry.py
git rm research/registry.json
git commit -m "Migrate research registry to per-category sub-registries (78 items, 16 categories)"
```

---

## Task 4: Update Existing Tests for Multi-File Mode

**Files:**
- Modify: `tests/unit/research/test_registry.py:446-507`

The `TestRealRegistry` tests currently reference `research/registry.json`. Update them to work with the new directory structure.

**Step 1: Update production registry tests**

Replace `TestRealRegistry` class in `tests/unit/research/test_registry.py`:

```python
class TestRealRegistry:
    def test_load_production_registry(self):
        """Verify the actual research registry is well-formed."""
        research_dir = Path("research")
        if not (research_dir / "index.json").exists():
            pytest.skip("research/index.json not found (running from non-project root)")

        registry = ResearchRegistry(registry_dir=research_dir)
        items = registry.list_items()
        assert len(items) >= 33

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
        research_dir = Path("research")
        if not (research_dir / "index.json").exists():
            pytest.skip("research/index.json not found")

        registry = ResearchRegistry(registry_dir=research_dir)
        risk_items = registry.list_items(category="risk")
        assert len(risk_items) >= 2

        fs_items = registry.list_items(category="feature_selection")
        assert len(fs_items) >= 2

        bt_items = registry.list_items(category="backtesting")
        assert len(bt_items) >= 2

    def test_production_registry_cross_domain_coverage(self):
        """Verify items span all 5 domains."""
        research_dir = Path("research")
        if not (research_dir / "index.json").exists():
            pytest.skip("research/index.json not found")

        registry = ResearchRegistry(registry_dir=research_dir)
        all_domains = set()
        for item in registry.list_items():
            all_domains.update(item.domains)
        assert all_domains >= {"crypto", "nfl", "mlb", "nhl", "economics"}

    def test_production_registry_blocks_consistency(self):
        """Verify that blocks references point to existing items."""
        research_dir = Path("research")
        if not (research_dir / "index.json").exists():
            pytest.skip("research/index.json not found")

        registry = ResearchRegistry(registry_dir=research_dir)
        all_ids = {e.item_id for e in registry.list_items()}
        for item in registry.list_items():
            for blocked in item.blocks:
                assert blocked in all_ids, f"{item.item_id} blocks unknown '{blocked}'"

    def test_production_registry_index_categories_match(self):
        """Verify index.json categories match actual category files."""
        research_dir = Path("research")
        if not (research_dir / "index.json").exists():
            pytest.skip("research/index.json not found")

        import json
        index = json.loads((research_dir / "index.json").read_text())
        for cat_name, cat_info in index["categories"].items():
            cat_path = research_dir / cat_info["file"]
            assert cat_path.exists(), f"Category file missing: {cat_path}"

    def test_production_registry_has_p5_categories(self):
        """Verify P5 category files exist."""
        research_dir = Path("research")
        if not (research_dir / "index.json").exists():
            pytest.skip("research/index.json not found")

        import json
        index = json.loads((research_dir / "index.json").read_text())
        for cat in ("deep_learning", "microstructure", "llm_signals"):
            assert cat in index["categories"], f"Missing P5 category: {cat}"
```

**Step 2: Run tests**

Run: `uv run pytest tests/unit/research/test_registry.py -v`
Expected: ALL PASS

**Step 3: Commit**

```bash
git add tests/unit/research/test_registry.py
git commit -m "Update production registry tests for multi-file structure"
```

---

## Task 5: Add `--phase` CLI Filter and `categories` Subcommand

**Files:**
- Modify: `src/sibyl/cli/__init__.py:2639-2857`
- Test: `tests/unit/research/test_registry.py`

**Step 1: Write CLI tests**

Add to `TestCLI` class in `tests/unit/research/test_registry.py`:

```python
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
        assert "calibration" in result.output
```

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/research/test_registry.py::TestCLI::test_research_list_phase_filter -v`
Expected: FAIL — unknown option `--phase`

**Step 3: Implement CLI changes**

In `src/sibyl/cli/__init__.py`, modify `research_list` function (L2639):

```python
@research_app.command("list")
def research_list(
    status: str | None = typer.Option(None, help="Filter by status"),
    category: str | None = typer.Option(None, help="Filter by category"),
    domain: str | None = typer.Option(None, help="Filter by domain"),
    priority: int | None = typer.Option(None, help="Filter by priority (1-5)"),
    phase: str | None = typer.Option(None, "--phase", help="Filter by phase (p1_p4, p5)"),
) -> None:
    """List all research items."""
    from sibyl.research.registry import ResearchRegistry

    registry = ResearchRegistry()
    # Phase is syntactic sugar for priority range
    if phase and priority is None:
        if phase == "p5":
            priority = 5
        # p1_p4: filter handled below
    entries = registry.list_items(
        status=status, category=category, domain=domain, priority=priority,
    )
    if phase == "p1_p4":
        entries = [e for e in entries if e.priority <= 4]

    # ... rest unchanged ...
```

Add new subcommand after the `benchmark` command:

```python
@research_app.command("categories")
def research_categories() -> None:
    """Show category summary with item counts by status."""
    from sibyl.research.registry import ResearchRegistry

    registry = ResearchRegistry()
    stats = registry.get_category_stats()

    if not stats:
        console.print("[yellow]No research items found.[/]")
        return

    table = Table(title="Research Categories")
    table.add_column("Category", style="cyan")
    table.add_column("Total", justify="right")
    table.add_column("Implemented", justify="right", style="green")
    table.add_column("Proposed", justify="right", style="dim")
    table.add_column("Other", justify="right")

    for cat, counts in stats.items():
        total = sum(counts.values())
        impl = counts.get("implemented", 0)
        prop = counts.get("proposed", 0)
        other = total - impl - prop
        table.add_row(cat, str(total), str(impl), str(prop), str(other) if other else "")

    console.print(table)
```

Update `phase_names` in `research_roadmap` (L2778):

```python
    phase_names = {
        1: "Quick Wins",
        2: "Calibration Upgrade",
        3: "Stacking & Regime Detection",
        4: "Advanced",
        5: "Deep Learning, Microstructure & LLM Signals",
    }
```

Also add `"superseded"` to `status_icons` (L2785):

```python
    status_icons = {
        "proposed": "[dim]○[/]",
        "evaluating": "[yellow]◔[/]",
        "implementing": "[blue]◑[/]",
        "implemented": "[green]●[/]",
        "superseded": "[dim strikethrough]●[/]",
    }
```

**Step 4: Run tests**

Run: `uv run pytest tests/unit/research/test_registry.py::TestCLI -v`
Expected: ALL PASS

**Step 5: Commit**

```bash
git add src/sibyl/cli/__init__.py tests/unit/research/test_registry.py
git commit -m "Add --phase CLI filter and sibyl research categories subcommand"
```

---

## Task 6: Populate deep_learning.json (15 P5 Items)

**Files:**
- Modify: `research/categories/deep_learning.json`

**Step 1: Write the 15 deep learning research items**

Write `research/categories/deep_learning.json` with all 15 items. Each item follows the existing schema. All items have `"priority": 5`, `"status": "proposed"`, `"domains": ["crypto"]`, proposed_at `"2026-02-25T00:00:00+00:00"`.

Items: `patch-tst`, `itransformer`, `tft-v2`, `neural-regime-detector`, `attention-feature-selection`, `temporal-contrastive`, `foundation-model-finetune`, `neural-ensemble-weighting`, `diffusion-forecasting`, `kan-predictor`, `mamba-ssm`, `graph-neural-market`, `neural-calibration`, `self-supervised-pretraining`, `wavenet-crypto`.

Include relevant `papers` entries (author, year, URL) and `code_targets` (target file, symbol, action, notes).

**Step 2: Verify loads correctly**

Run: `uv run python -c "from sibyl.research.registry import ResearchRegistry; r = ResearchRegistry(); dl = r.list_items(category='deep_learning'); print(f'{len(dl)} deep_learning items'); assert len(dl) == 15"`
Expected: `15 deep_learning items`

**Step 3: Commit**

```bash
git add research/categories/deep_learning.json
git commit -m "Add 15 deep_learning P5 research items"
```

---

## Task 7: Populate microstructure.json (14 P5 Items)

**Files:**
- Modify: `research/categories/microstructure.json`

**Step 1: Write the 14 microstructure research items**

Same schema as Task 6. Items: `lob-shape-features`, `kyle-lambda`, `pin-model`, `hawkes-arrival`, `trade-informativeness`, `queue-position-model`, `spread-decomposition`, `price-discovery-share`, `tick-imbalance-bars`, `amihud-illiquidity`, `roll-spread`, `vpin-v2`, `realized-measures`, `flash-crash-detector`.

All with classic market microstructure paper references.

**Step 2: Verify**

Run: `uv run python -c "from sibyl.research.registry import ResearchRegistry; r = ResearchRegistry(); ms = r.list_items(category='microstructure'); print(f'{len(ms)} microstructure items'); assert len(ms) == 14"`

**Step 3: Commit**

```bash
git add research/categories/microstructure.json
git commit -m "Add 14 microstructure P5 research items"
```

---

## Task 8: Populate llm_signals.json (12 P5 Items)

**Files:**
- Modify: `research/categories/llm_signals.json`

**Step 1: Write the 12 LLM signal research items**

Items: `news-sentiment-llm`, `event-extraction`, `contract-understanding`, `social-sentiment-llm`, `fomc-minutes-analysis`, `narrative-regime`, `anomaly-explanation`, `rag-research-assistant`, `claude-signal-v2`, `embedding-similarity`, `multimodal-chart`, `onchain-llm-analysis`.

New deps include: `transformers`, `sentence-transformers`, `anthropic`, etc.

**Step 2: Verify**

Run: `uv run python -c "from sibyl.research.registry import ResearchRegistry; r = ResearchRegistry(); llm = r.list_items(category='llm_signals'); print(f'{len(llm)} llm_signals items'); assert len(llm) == 12"`

**Step 3: Commit**

```bash
git add research/categories/llm_signals.json
git commit -m "Add 12 llm_signals P5 research items"
```

---

## Task 9: Add P5 Execution Items (12 New Items)

**Files:**
- Modify: `research/categories/execution.json`

**Step 1: Add 12 new P5 execution items**

Append to existing execution.json (currently 18 items). New items: `almgren-chriss`, `smart-order-routing`, `fill-probability`, `latency-aware-execution`, `twap-vwap` (check: skip if `vwap-twap-execution` already exists), `adaptive-aggression`, `execution-ml`, `slippage-prediction` (check: skip if `slippage-attribution` already exists), `market-making-v2`, `cross-exchange-latency-arb`, `post-trade-tca`, `adverse-selection-aware-mm`.

Before adding, check for existing overlaps:
- `vwap-twap-execution` already exists → skip `twap-vwap`
- `slippage-attribution` already exists → skip `slippage-prediction`

Net new: 10 items (12 minus 2 overlaps).

**Step 2: Verify**

Run: `uv run python -c "from sibyl.research.registry import ResearchRegistry; r = ResearchRegistry(); ex = r.list_items(category='execution'); print(f'{len(ex)} execution items'); assert len(ex) >= 28"`

**Step 3: Commit**

```bash
git add research/categories/execution.json
git commit -m "Add 10 P5 execution research items (Almgren-Chriss, smart routing, fill probability)"
```

---

## Task 10: Add P5 Cross-Cutting Items (10 New Items)

**Files:**
- Modify: `research/categories/backtesting.json` (1 new)
- Modify: `research/categories/feature_engineering.json` (3 new)
- Modify: `research/categories/feature_selection.json` (1 new)
- Modify: `research/categories/ensemble.json` (1 new)
- Modify: `research/categories/calibration.json` (1 new)
- Modify: `research/categories/monitoring.json` (1 new)
- Modify: `research/categories/regime.json` (1 new)
- Modify: `research/categories/portfolio.json` (1 new, check overlap with `dynamic-portfolio-rebalancing`)

**Step 1: Add cross-cutting items to their respective category files**

Items and destinations:
- `multi-domain-backtest` → backtesting.json
- `synthetic-data-augmentation` → feature_engineering.json
- `causal-inference` → feature_engineering.json
- `feature-store` → feature_engineering.json
- `online-feature-selection` → feature_selection.json
- `model-distillation` → ensemble.json
- `uncertainty-decomposition` → calibration.json
- `data-quality-monitoring` → monitoring.json
- `cross-asset-correlation-regime` → regime.json
- `portfolio-rebalancing` → portfolio.json (check: skip if `dynamic-portfolio-rebalancing` exists)

Before adding, check overlaps:
- `dynamic-portfolio-rebalancing` already exists in portfolio → skip `portfolio-rebalancing`

Net new: 9 items.

**Step 2: Verify total item count**

Run: `uv run python -c "from sibyl.research.registry import ResearchRegistry; r = ResearchRegistry(); items = r.list_items(); print(f'{len(items)} total items'); p5 = r.list_items(priority=5); print(f'{len(p5)} P5 items')"`
Expected: ~138 total items, ~72 P5 items (12 existing + 15 + 14 + 12 + 10 + 9)

**Step 3: Commit**

```bash
git add research/categories/
git commit -m "Add 9 P5 cross-cutting research items across 8 categories"
```

---

## Task 11: Run Full Test Suite

**Step 1: Run all registry tests**

Run: `uv run pytest tests/unit/research/test_registry.py -v`
Expected: ALL PASS

**Step 2: Run full test suite for regressions**

Run: `uv run pytest tests/ -q`
Expected: 5213+ tests pass, 0 failures

**Step 3: Lint**

Run: `uv run ruff check src/sibyl/research/registry.py src/sibyl/cli/__init__.py`
Expected: No errors

---

## Task 12: Update research/README.md

**Files:**
- Modify: `research/README.md`

**Step 1: Update README header stats**

Update the total item count, category count, status breakdown, and P5 theme descriptions. Add per-category file references. Update the Mermaid dependency graph and implementation timeline to include P5 entries.

Key changes:
- Total items: 66 → ~138
- Categories: 13 → 16
- P5 section with 4 themes described
- New categories listed: deep_learning, microstructure, llm_signals
- File structure diagram showing `categories/` directory

**Step 2: Verify README references are accurate**

Manually verify counts match: `uv run python -c "from sibyl.research.registry import ResearchRegistry; r = ResearchRegistry(); print(len(r.list_items()))"`

**Step 3: Commit**

```bash
git add research/README.md
git commit -m "Update research README for P5 registry expansion and multi-file structure"
```

---

## Task 13: Update CLAUDE.md and Docs

**Files:**
- Modify: `CLAUDE.md`
- Modify: `docs/SESSION_LOG.md`
- Modify: `docs/KEY_CLASSES.md`

**Step 1: Update CLAUDE.md**

- Stats: update research registry count (66 → ~138 items, 65 implemented + ~73 proposed)
- Research module description: mention per-category sub-registries

**Step 2: Update SESSION_LOG.md**

Add session entry for this work (session ID from context).

**Step 3: Update KEY_CLASSES.md**

Add `list_categories()` and `get_category_stats()` to ResearchRegistry entry.

**Step 4: Commit**

```bash
git add CLAUDE.md docs/SESSION_LOG.md docs/KEY_CLASSES.md
git commit -m "Sync docs for P5 research registry expansion"
```

---

## Verification

```bash
# Registry loads correctly
uv run python -c "from sibyl.research.registry import ResearchRegistry; r = ResearchRegistry(); print(f'{len(r.list_items())} items, {len(r.list_categories())} categories')"

# CLI works
uv run sibyl research list --phase p5
uv run sibyl research categories
uv run sibyl research roadmap

# Tests pass
uv run pytest tests/unit/research/test_registry.py -v
uv run pytest tests/ -q

# Lint clean
uv run ruff check src/sibyl/research/registry.py
```
