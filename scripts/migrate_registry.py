#!/usr/bin/env python3
"""Migrate research/registry.json to per-category sub-registries.

Creates:
  research/index.json          — category→filename mapping
  research/categories/*.json   — per-category item files

The existing registry.py already supports multi-file mode when index.json
exists, so this script just reshapes the data on disk.
"""

import json
from collections import defaultdict
from pathlib import Path


def migrate() -> None:
    src = Path("research/registry.json")
    if not src.exists():
        print(f"ERROR: {src} not found")
        return

    data: dict = json.loads(src.read_text())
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
    index_cats: dict[str, str] = {}
    for cat, items in sorted(by_cat.items()):
        cat_file = f"{cat}.json"
        cat_path = cat_dir / cat_file
        cat_path.write_text(json.dumps(dict(sorted(items.items())), indent=2, default=str) + "\n")
        print(f"  {cat_file}: {len(items)} items")
        index_cats[cat] = cat_file

    # Add empty entries for new P5 categories not yet in registry
    for cat in ("deep_learning", "microstructure", "llm_signals"):
        if cat not in index_cats:
            cat_file = f"{cat}.json"
            cat_path = cat_dir / cat_file
            cat_path.write_text("{}\n")
            print(f"  {cat_file}: 0 items (new category)")
            index_cats[cat] = cat_file

    # Write index.json — format: {"categories": {"cat_name": "cat_name.json"}}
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


if __name__ == "__main__":
    migrate()
