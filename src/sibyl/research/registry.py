"""JSON-backed research registry for tracking ML enhancement items."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

VALID_STATUSES = frozenset(
    {"proposed", "evaluating", "implementing", "implemented", "rejected", "deferred", "superseded"}
)
VALID_CATEGORIES = frozenset(
    {
        "calibration",
        "ensemble",
        "sizing",
        "drift",
        "regime",
        "execution",
        "risk",
        "feature_selection",
        "feature_engineering",
        "backtesting",
        "monitoring",
        "portfolio",
        "strategy",
        "deep_learning",
        "microstructure",
        "llm_signals",
        "weather",
        "equities",
        "sports",
        "infrastructure",
    }
)
VALID_EFFORTS = frozenset({"low", "medium", "medium-high", "high"})
VALID_EV_IMPACTS = frozenset({"marginal", "moderate", "significant"})


@dataclass
class ResearchEntry:
    """A tracked ML research item with code mappings and status."""

    # Identity
    item_id: str
    title: str
    category: str

    # Status lifecycle
    status: str  # proposed | evaluating | implementing | implemented | rejected | deferred
    priority: int  # 1=highest, 4=lowest (maps to phases)

    # Effort & impact
    effort: str  # low | medium | high
    ev_impact: str  # marginal | moderate | significant

    # Academic references
    papers: list[dict[str, str]] = field(default_factory=list)

    # Code mapping — which files/symbols this modifies
    code_targets: list[dict[str, str]] = field(default_factory=list)

    # Dependencies on other research items
    depends_on: list[str] = field(default_factory=list)
    blocks: list[str] = field(default_factory=list)

    # Implementation details
    new_deps: list[str] = field(default_factory=list)
    domains: list[str] = field(default_factory=list)
    notes_file: str = ""

    # Timestamps
    proposed_at: str = ""
    evaluated_at: str | None = None
    implemented_at: str | None = None
    implemented_in_session: int | None = None

    # Benchmark results (populated during evaluation)
    benchmark: dict[str, Any] | None = None


class ResearchRegistry:
    """JSON-backed catalog of research items with query/update operations.

    Supports two modes:
    - **Multi-file**: When ``index.json`` exists in *registry_dir*, loads
      per-category JSON files from a ``categories/`` subdirectory.
    - **Single-file fallback**: When only ``registry.json`` exists (or when
      the legacy ``path=`` kwarg is used), falls back to a single-file store.
    """

    def __init__(
        self,
        registry_dir: str | Path = "research",
        *,
        path: str | Path | None = None,
    ) -> None:
        self._entries: dict[str, ResearchEntry] = {}
        self._category_files: dict[str, Path] = {}
        self._dirty: set[str] = set()

        if path is not None:
            # Legacy single-file mode (backwards compat)
            self._path = Path(path)
            self._registry_dir: Path | None = None
            self._multi = False
            if self._path.exists():
                self._load()
        else:
            self._registry_dir = Path(registry_dir)
            index = self._registry_dir / "index.json"
            single = self._registry_dir / "registry.json"
            if index.exists():
                self._path = index
                self._multi = True
                self._load()
            elif single.exists():
                self._path = single
                self._multi = False
                self._load()
            else:
                # No files yet — default to multi-file mode
                self._path = index
                self._multi = True

    @property
    def path(self) -> Path:
        return self._path

    def register(self, entry: ResearchEntry) -> None:
        """Add or update a research entry."""
        if entry.status not in VALID_STATUSES:
            msg = f"Invalid status '{entry.status}'. Valid: {sorted(VALID_STATUSES)}"
            raise ValueError(msg)
        if entry.category not in VALID_CATEGORIES:
            msg = f"Invalid category '{entry.category}'. Valid: {sorted(VALID_CATEGORIES)}"
            raise ValueError(msg)
        self._entries[entry.item_id] = entry
        if self._multi:
            self._dirty.add(entry.category)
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

        def _sort_key(e: ResearchEntry) -> tuple[int, str]:
            if isinstance(e.priority, (int, float)):
                return (int(e.priority), e.item_id)
            return (int(str(e.priority).replace("P", "")), e.item_id)

        return sorted(entries, key=_sort_key)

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

        if self._multi:
            self._dirty.add(entry.category)
        self._save()

    def add_benchmark(self, item_id: str, benchmark: dict[str, Any]) -> None:
        """Record benchmark results for an item."""
        entry = self._entries.get(item_id)
        if entry is None:
            msg = f"Research item '{item_id}' not found"
            raise KeyError(msg)
        entry.benchmark = benchmark
        if self._multi:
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
        return [self._entries[dep_id] for dep_id in entry.depends_on if dep_id in self._entries]

    def get_blocked_by(self, item_id: str) -> list[ResearchEntry]:
        """Get items that are blocked by this item."""
        return [e for e in self._entries.values() if item_id in e.depends_on]

    def list_categories(self) -> list[str]:
        """Return sorted list of categories that have at least one entry."""
        cats: set[str] = set()
        for entry in self._entries.values():
            cats.add(entry.category)
        return sorted(cats)

    def get_category_stats(self) -> dict[str, dict[str, int]]:
        """Return per-category status counts.

        Returns a dict mapping category name to a dict of status→count,
        sorted by category name.
        """
        stats: dict[str, dict[str, int]] = {}
        for entry in self._entries.values():
            cat = entry.category
            if cat not in stats:
                stats[cat] = {}
            stats[cat][entry.status] = stats[cat].get(entry.status, 0) + 1
        return dict(sorted(stats.items()))

    def save(self) -> None:
        """Public save method."""
        self._save()

    # ------------------------------------------------------------------
    # Load helpers
    # ------------------------------------------------------------------

    def _load(self) -> None:
        """Dispatch to multi-file or single-file loader."""
        if self._multi:
            self._load_multi()
        else:
            self._load_single()

    def _load_single(self) -> None:
        """Load registry from a single JSON file."""
        data = json.loads(self._path.read_text())
        for item_id, entry_data in data.items():
            entry_data["item_id"] = item_id
            self._entries[item_id] = _dict_to_entry(entry_data)

    def _load_multi(self) -> None:
        """Load registry from per-category JSON files listed in index.json."""
        assert self._registry_dir is not None
        index_data = json.loads(self._path.read_text())
        categories_dir = self._registry_dir / "categories"
        for cat_name, cat_file in index_data.get("categories", {}).items():
            cat_path = categories_dir / cat_file
            self._category_files[cat_name] = cat_path
            if cat_path.exists():
                cat_data = json.loads(cat_path.read_text())
                for item_id, entry_data in cat_data.items():
                    entry_data["item_id"] = item_id
                    self._entries[item_id] = _dict_to_entry(entry_data)

    # ------------------------------------------------------------------
    # Save helpers
    # ------------------------------------------------------------------

    def _save(self) -> None:
        """Dispatch to multi-file or single-file saver."""
        if self._multi:
            self._save_multi()
        else:
            self._save_single()

    def _save_single(self) -> None:
        """Persist registry to a single JSON file (atomic write)."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        data = {}
        for item_id, entry in sorted(self._entries.items()):
            d = asdict(entry)
            d.pop("item_id")  # Key is already the dict key
            data[item_id] = d
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, default=str) + "\n")
        tmp.rename(self._path)

    def _save_multi(self) -> None:
        """Write only dirty category files, then update index if needed."""
        assert self._registry_dir is not None
        categories_dir = self._registry_dir / "categories"
        categories_dir.mkdir(parents=True, exist_ok=True)

        # Group entries by category
        by_cat: dict[str, dict[str, dict[str, Any]]] = {}
        for item_id, entry in sorted(self._entries.items()):
            cat = entry.category
            if cat not in by_cat:
                by_cat[cat] = {}
            d = asdict(entry)
            d.pop("item_id")
            by_cat[cat][item_id] = d

        index_changed = False
        for cat in self._dirty:
            cat_file = f"{cat}.json"
            cat_path = categories_dir / cat_file
            # Register in category_files if new
            if cat not in self._category_files:
                self._category_files[cat] = cat_path
                index_changed = True
            # Write category file (atomic)
            cat_data = by_cat.get(cat, {})
            tmp = cat_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(cat_data, indent=2, default=str) + "\n")
            tmp.rename(cat_path)

        self._dirty.clear()

        if index_changed:
            self._save_index()

    def _save_index(self) -> None:
        """Write/update index.json with category→filename mappings and stats."""
        assert self._registry_dir is not None
        index_path = self._registry_dir / "index.json"
        self._registry_dir.mkdir(parents=True, exist_ok=True)
        index_data: dict[str, Any] = {
            "categories": {
                cat: cat_path.name for cat, cat_path in sorted(self._category_files.items())
            },
        }
        # Auto-compute stats from entries
        status_counts: dict[str, int] = {}
        for entry in self._entries.values():
            status_counts[entry.status] = status_counts.get(entry.status, 0) + 1
        index_data["stats"] = {
            "total": len(self._entries),
            **{s: c for s, c in sorted(status_counts.items())},
        }
        tmp = index_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(index_data, indent=2) + "\n")
        tmp.rename(index_path)


def _dict_to_entry(d: dict[str, Any]) -> ResearchEntry:
    """Convert a dict to a ResearchEntry, handling missing fields gracefully."""
    return ResearchEntry(
        item_id=d["item_id"],
        title=d.get("title", ""),
        category=d.get("category", ""),
        status=d.get("status", "proposed"),
        priority=d.get("priority", 4),
        effort=d.get("effort", "medium"),
        ev_impact=d.get("ev_impact", "moderate"),
        papers=d.get("papers", []),
        code_targets=d.get("code_targets", []),
        depends_on=d.get("depends_on", []),
        blocks=d.get("blocks", []),
        new_deps=d.get("new_deps", []),
        domains=d.get("domains", []),
        notes_file=d.get("notes_file", ""),
        proposed_at=d.get("proposed_at", ""),
        evaluated_at=d.get("evaluated_at"),
        implemented_at=d.get("implemented_at"),
        implemented_in_session=d.get("implemented_in_session"),
        benchmark=d.get("benchmark"),
    )
