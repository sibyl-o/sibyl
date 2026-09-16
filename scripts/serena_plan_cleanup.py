#!/usr/bin/env python3
"""Archive Serena plan files older than 90 days.

The plan folder grows by ~3 files/week from plan-mode sessions. Since
2026-09-09 the whole folder lives at ``.serena/memories/_archive/plans/``
(under Serena's ``ignored_memory_patterns``), so nothing in it loads at
session start any more — this retention pass now only keeps ``_index.md``
short for the ``/plans`` command; it no longer affects context size.

This script:
1. Walks ``.serena/memories/_archive/plans/*.md`` (excluding ``_index.md``
   and anything already under the nested ``_archive/``).
2. For each plan file whose name starts with ``YYYY-MM-DD_`` and whose
   date is older than ``--age-days`` (default 90), moves it to
   ``.serena/memories/_archive/plans/_archive/<YYYY>/``.
3. Updates ``_index.md`` to remove the moved-out entries (keeps an
   index of active plans only).

Idempotent. ``--dry-run`` is the default; ``--execute`` to apply.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import shutil
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

logger = logging.getLogger("serena_plan_cleanup")

DEFAULT_PLANS_DIR = Path(".serena/memories/_archive/plans")
DEFAULT_AGE_DAYS = 90
_DATE_PREFIX = re.compile(r"^(\d{4})-(\d{2})-(\d{2})_")


def _plan_date(filename: str) -> date | None:
    """Extract the YYYY-MM-DD prefix from a plan filename, if present."""
    m = _DATE_PREFIX.match(filename)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def collect_candidates(plans_dir: Path, *, age_days: int, today: date | None = None) -> list[Path]:
    today = today or datetime.now(UTC).date()
    cutoff = today - timedelta(days=age_days)
    out: list[Path] = []
    for f in plans_dir.glob("*.md"):
        if f.name == "_index.md":
            continue
        d = _plan_date(f.name)
        if d is None or d > cutoff:
            continue
        out.append(f)
    return sorted(out)


def archive_plan(plan: Path) -> Path:
    """Move ``plan`` to ``_archive/<YYYY>/<filename>``. Returns the new path."""
    d = _plan_date(plan.name)
    year = str(d.year) if d else "unknown"
    archive_dir = plan.parent / "_archive" / year
    archive_dir.mkdir(parents=True, exist_ok=True)
    dst = archive_dir / plan.name
    if dst.exists():
        raise FileExistsError(f"archive target already exists: {dst}")
    shutil.move(str(plan), str(dst))
    return dst


def _rewrite_index(index_path: Path, archived_names: set[str]) -> int:
    """Strip lines referencing archived plans from the index file.

    Returns the count of lines removed. Best-effort regex match —
    plan-index lines look like ``- [name](file.md) — description``.
    """
    if not index_path.is_file():
        return 0
    lines = index_path.read_text().splitlines()
    kept: list[str] = []
    removed = 0
    for line in lines:
        # Match any line that mentions an archived filename
        if any(name in line for name in archived_names):
            removed += 1
            continue
        kept.append(line)
    if removed:
        # Preserve trailing newline if original had one
        suffix = "\n" if index_path.read_text().endswith("\n") else ""
        index_path.write_text("\n".join(kept) + suffix)
    return removed


def run(
    *,
    plans_dir: Path = DEFAULT_PLANS_DIR,
    age_days: int = DEFAULT_AGE_DAYS,
    execute: bool = False,
    today: date | None = None,
) -> dict:
    candidates = collect_candidates(plans_dir, age_days=age_days, today=today)
    archived: list[dict] = []
    errors: list[dict] = []
    archived_names: set[str] = set()

    for plan in candidates:
        if not execute:
            archived.append({"name": plan.name, "would_move_to": str(plan.parent / "_archive")})
            continue
        try:
            dst = archive_plan(plan)
            archived.append({"name": plan.name, "moved_to": str(dst)})
            archived_names.add(plan.name)
        except Exception as exc:  # noqa: BLE001
            errors.append({"name": plan.name, "error": str(exc)})

    n_index_removed = 0
    if execute and archived_names:
        n_index_removed = _rewrite_index(plans_dir / "_index.md", archived_names)

    return {
        "plans_dir": str(plans_dir),
        "age_days": age_days,
        "execute": execute,
        "n_candidates": len(candidates),
        "n_archived": len([a for a in archived if "moved_to" in a]),
        "n_index_lines_removed": n_index_removed,
        "archived": archived,
        "errors": errors,
    }


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--execute", action="store_true", help="Apply moves (default dry-run).")
    p.add_argument(
        "--age-days",
        type=int,
        default=DEFAULT_AGE_DAYS,
        help=f"Archive plans older than N days (default {DEFAULT_AGE_DAYS}).",
    )
    p.add_argument(
        "--plans-dir",
        type=Path,
        default=DEFAULT_PLANS_DIR,
        help=f"Plans directory (default {DEFAULT_PLANS_DIR}).",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = _build_parser().parse_args(argv)
    if not args.plans_dir.is_dir():
        logger.error("plans dir not found: %s", args.plans_dir)
        return 2
    summary = run(
        plans_dir=args.plans_dir,
        age_days=args.age_days,
        execute=args.execute,
    )
    for a in summary["archived"]:
        if "moved_to" in a:
            print(f"archived   {a['name']}  -> {a['moved_to']}")
        else:
            print(f"would-move {a['name']}  -> {a['would_move_to']}")
    print(json.dumps(summary, default=str))
    return 1 if summary["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
