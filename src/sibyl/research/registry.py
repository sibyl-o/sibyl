"""Research registry for tracking ML enhancement items — JSON or PostgreSQL.

Backend selection follows the same pattern as ``sibyl.models.registry``:
* ``SIBYL_REGISTRY_BACKEND=pg`` → PostgreSQL via ``sibyl.db``.
* ``SIBYL_REGISTRY_BACKEND=json`` (default) → JSON file(s).
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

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
        "options",
        "value_investing",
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
    """Research registry with JSON or PostgreSQL backend.

    Supports two JSON modes:
    - **Multi-file**: ``index.json`` + ``categories/*.json``
    - **Single-file**: ``registry.json``

    When ``backend="pg"`` (or ``SIBYL_REGISTRY_BACKEND=pg``), all
    operations go to PostgreSQL via ``sibyl.db.SibylDatabase``.
    """

    def __init__(
        self,
        registry_dir: str | Path = "research",
        *,
        path: str | Path | None = None,
        backend: str | None = None,
        db: Any = None,
    ) -> None:
        if backend is None:
            backend = os.getenv("SIBYL_REGISTRY_BACKEND", "json")
        self._backend = backend
        self._db = db

        self._entries: dict[str, ResearchEntry] = {}
        self._category_files: dict[str, Path] = {}
        self._dirty: set[str] = set()

        if self._backend == "pg":
            # PG backend — no JSON loading needed
            self._path = Path(path) if path else Path(registry_dir) / "index.json"
            self._registry_dir = Path(registry_dir)
            self._multi = True
            return

        if path is not None:
            self._path = Path(path)
            self._registry_dir = None  # type: ignore[assignment]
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
                self._path = index
                self._multi = True

    def _get_db(self) -> Any:
        if self._db is None:
            from sibyl.db import get_db

            self._db = get_db()
        return self._db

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
        if self._backend == "pg":
            self._pg_upsert(entry)
            return
        self._entries[entry.item_id] = entry
        if self._multi:
            self._dirty.add(entry.category)
        self._save()

    def get(self, item_id: str) -> ResearchEntry | None:
        """Get a research entry by ID."""
        if self._backend == "pg":
            return self._pg_get(item_id)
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
        if self._backend == "pg":
            return self._pg_list(status=status, category=category, domain=domain, priority=priority)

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
        if status not in VALID_STATUSES:
            msg = f"Invalid status '{status}'. Valid: {sorted(VALID_STATUSES)}"
            raise ValueError(msg)

        if self._backend == "pg":
            self._pg_update_status(item_id, status, **kwargs)
            return

        entry = self._entries.get(item_id)
        if entry is None:
            msg = f"Research item '{item_id}' not found"
            raise KeyError(msg)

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
        if self._backend == "pg":
            self._pg_add_benchmark(item_id, benchmark)
            return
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
        if self._backend == "pg":
            entries = self._pg_list_active()
        else:
            exclude = ("rejected", "deferred")
            entries = [e for e in self._entries.values() if e.status not in exclude]
        roadmap: dict[int, list[ResearchEntry]] = {}
        for entry in entries:
            roadmap.setdefault(entry.priority, []).append(entry)
        for items in roadmap.values():
            items.sort(key=lambda e: e.item_id)
        return dict(sorted(roadmap.items()))

    def get_dependencies(self, item_id: str) -> list[ResearchEntry]:
        """Get all items that this item depends on."""
        entry = self.get(item_id)
        if entry is None:
            return []
        result = []
        for dep_id in entry.depends_on:
            dep = self.get(dep_id)
            if dep is not None:
                result.append(dep)
        return result

    def get_blocked_by(self, item_id: str) -> list[ResearchEntry]:
        """Get items that are blocked by this item."""
        if self._backend == "pg":
            return self._pg_blocked_by(item_id)
        return [e for e in self._entries.values() if item_id in e.depends_on]

    def list_categories(self) -> list[str]:
        """Return sorted list of categories that have at least one entry."""
        if self._backend == "pg":
            db = self._get_db()
            rows = db.fetch_all("SELECT DISTINCT category FROM research_registry ORDER BY category")
            return [r[0] for r in rows]
        cats: set[str] = set()
        for entry in self._entries.values():
            cats.add(entry.category)
        return sorted(cats)

    def get_category_stats(self) -> dict[str, dict[str, int]]:
        """Return per-category status counts."""
        if self._backend == "pg":
            db = self._get_db()
            rows = db.fetch_all(
                "SELECT category, status, COUNT(*) FROM research_registry "
                "GROUP BY category, status ORDER BY category, status"
            )
            stats: dict[str, dict[str, int]] = {}
            for cat, status, count in rows:
                stats.setdefault(cat, {})[status] = count
            return stats

        stats_j: dict[str, dict[str, int]] = {}
        for entry in self._entries.values():
            cat = entry.category
            if cat not in stats_j:
                stats_j[cat] = {}
            stats_j[cat][entry.status] = stats_j[cat].get(entry.status, 0) + 1
        return dict(sorted(stats_j.items()))

    def save(self) -> None:
        """Public save method (no-op for PG backend)."""
        if self._backend != "pg":
            self._save()

    # ── PG backend ────────────────────────────────────────────────

    _UPSERT_SQL = """
        INSERT INTO research_registry (
            item_id, title, category, status, priority,
            effort, ev_impact, papers, code_targets,
            depends_on, blocks, new_deps, domains, notes_file,
            proposed_at, evaluated_at, implemented_at,
            implemented_in_session, benchmark
        ) VALUES (
            %s, %s, %s, %s, %s,
            %s, %s, %s, %s,
            %s, %s, %s, %s, %s,
            %s, %s, %s,
            %s, %s
        )
        ON CONFLICT (item_id) DO UPDATE SET
            title = EXCLUDED.title,
            category = EXCLUDED.category,
            status = EXCLUDED.status,
            priority = EXCLUDED.priority,
            effort = EXCLUDED.effort,
            ev_impact = EXCLUDED.ev_impact,
            papers = EXCLUDED.papers,
            code_targets = EXCLUDED.code_targets,
            depends_on = EXCLUDED.depends_on,
            blocks = EXCLUDED.blocks,
            new_deps = EXCLUDED.new_deps,
            domains = EXCLUDED.domains,
            notes_file = EXCLUDED.notes_file,
            proposed_at = EXCLUDED.proposed_at,
            evaluated_at = EXCLUDED.evaluated_at,
            implemented_at = EXCLUDED.implemented_at,
            implemented_in_session = EXCLUDED.implemented_in_session,
            benchmark = EXCLUDED.benchmark
    """

    def _pg_upsert(self, entry: ResearchEntry) -> None:
        db = self._get_db()
        db.execute(
            self._UPSERT_SQL,
            (
                entry.item_id,
                entry.title,
                entry.category,
                entry.status,
                entry.priority,
                entry.effort,
                entry.ev_impact,
                json.dumps(entry.papers),
                json.dumps(entry.code_targets),
                json.dumps(entry.depends_on),
                json.dumps(entry.blocks),
                json.dumps(entry.new_deps),
                json.dumps(entry.domains),
                entry.notes_file,
                entry.proposed_at or None,
                entry.evaluated_at,
                entry.implemented_at,
                entry.implemented_in_session,
                json.dumps(entry.benchmark) if entry.benchmark else None,
            ),
        )

    def _pg_get(self, item_id: str) -> ResearchEntry | None:
        db = self._get_db()
        row = db.fetch_one_dict(
            "SELECT * FROM research_registry WHERE item_id = %s",
            (item_id,),
        )
        return _row_to_research_entry(row) if row else None

    def _pg_list(
        self,
        status: str | None = None,
        category: str | None = None,
        domain: str | None = None,
        priority: int | None = None,
    ) -> list[ResearchEntry]:
        db = self._get_db()
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = %s")
            params.append(status)
        if category:
            clauses.append("category = %s")
            params.append(category)
        if domain:
            clauses.append("domains @> %s::jsonb")
            params.append(json.dumps([domain]))
        if priority is not None:
            clauses.append("priority = %s")
            params.append(priority)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = db.fetch_all_dicts(
            f"SELECT * FROM research_registry{where} ORDER BY priority, item_id",
            tuple(params) or None,
        )
        return [_row_to_research_entry(r) for r in rows]

    def _pg_list_active(self) -> list[ResearchEntry]:
        db = self._get_db()
        rows = db.fetch_all_dicts(
            "SELECT * FROM research_registry WHERE status NOT IN ('rejected', 'deferred') "
            "ORDER BY priority, item_id",
        )
        return [_row_to_research_entry(r) for r in rows]

    def _pg_update_status(self, item_id: str, status: str, **kwargs: Any) -> None:
        db = self._get_db()
        row = db.fetch_one(
            "SELECT 1 FROM research_registry WHERE item_id = %s",
            (item_id,),
        )
        if row is None:
            msg = f"Research item '{item_id}' not found"
            raise KeyError(msg)

        now = datetime.now(UTC).isoformat()
        sets = ["status = %s"]
        params: list[Any] = [status]

        if status == "evaluating":
            sets.append("evaluated_at = %s")
            params.append(now)
        elif status == "implemented":
            sets.append("implemented_at = %s")
            params.append(now)
            if "session" in kwargs:
                sets.append("implemented_in_session = %s")
                params.append(kwargs["session"])

        params.append(item_id)
        db.execute(
            f"UPDATE research_registry SET {', '.join(sets)} WHERE item_id = %s",
            tuple(params),
        )

    def _pg_add_benchmark(self, item_id: str, benchmark: dict[str, Any]) -> None:
        db = self._get_db()
        row = db.fetch_one(
            "SELECT 1 FROM research_registry WHERE item_id = %s",
            (item_id,),
        )
        if row is None:
            msg = f"Research item '{item_id}' not found"
            raise KeyError(msg)
        db.execute(
            "UPDATE research_registry SET benchmark = %s WHERE item_id = %s",
            (json.dumps(benchmark), item_id),
        )

    def _pg_blocked_by(self, item_id: str) -> list[ResearchEntry]:
        db = self._get_db()
        rows = db.fetch_all_dicts(
            "SELECT * FROM research_registry WHERE depends_on @> %s::jsonb ORDER BY item_id",
            (json.dumps([item_id]),),
        )
        return [_row_to_research_entry(r) for r in rows]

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


def _row_to_research_entry(row: dict[str, Any]) -> ResearchEntry:
    """Convert a PG row dict to a ResearchEntry."""

    def _json_or(val: Any, default: Any) -> Any:
        if val is None:
            return default
        if isinstance(val, str):
            return json.loads(val)
        return val

    return ResearchEntry(
        item_id=row["item_id"],
        title=row.get("title", ""),
        category=row.get("category", ""),
        status=row.get("status", "proposed"),
        priority=row.get("priority", 4),
        effort=row.get("effort", "medium"),
        ev_impact=row.get("ev_impact", "moderate"),
        papers=_json_or(row.get("papers"), []),
        code_targets=_json_or(row.get("code_targets"), []),
        depends_on=_json_or(row.get("depends_on"), []),
        blocks=_json_or(row.get("blocks"), []),
        new_deps=_json_or(row.get("new_deps"), []),
        domains=_json_or(row.get("domains"), []),
        notes_file=row.get("notes_file", ""),
        proposed_at=str(row["proposed_at"]) if row.get("proposed_at") else "",
        evaluated_at=str(row["evaluated_at"]) if row.get("evaluated_at") else None,
        implemented_at=str(row["implemented_at"]) if row.get("implemented_at") else None,
        implemented_in_session=row.get("implemented_in_session"),
        benchmark=_json_or(row.get("benchmark"), None),
    )
