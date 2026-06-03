#!/usr/bin/env python3
"""Feed opted-in ``TODOS.md`` items into the ``DispatchQueue``.

The autonomous dev loop (``scripts/auto_dev_supervisor.sh``) drains the
``dispatch_tasks`` queue; this feeder is what fills it. To keep the
operator in control of *what* the loop builds, only open items the
operator has explicitly tagged with a trailing ``(auto-dev)`` marker are
enqueued — nothing is auto-selected.

Idempotency: each item carries a short code (``D14``, ``LV-1``,
``CON-OP-4``, …). The feeder skips any code that already has a
non-cancelled dispatch task, so re-running it (every supervisor pass)
never double-enqueues. ``cancel`` a task to let its item be re-fed.

Usage::

    # Show what would be enqueued (no DB writes):
    uv run python scripts/todos_to_dispatch.py --dry-run

    # Actually enqueue eligible items:
    uv run python scripts/todos_to_dispatch.py
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("todos_to_dispatch")

_AUTO_DEV_MARKER = "(auto-dev)"
# Unchecked checkbox line:  - [ ] **CODE (P4, M, ...) — text...
_OPEN_ITEM_RE = re.compile(r"^\s*-\s*\[\s\]\s+(.*)$")
_CODE_RE = re.compile(r"\*\*([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*)\b")
_PRIORITY_RE = re.compile(r"\bP([0-5])\b")


@dataclass(frozen=True)
class TodoItem:
    code: str
    priority: int  # TODOS P-level (1=highest); 5 default
    brief: str
    raw: str

    @property
    def dispatch_priority(self) -> int:
        """Map TODOS P-level (P1 highest) → queue priority (higher claimed
        first). P1→9 … P5→5."""
        return max(1, 10 - self.priority)


def _extract_code(text: str) -> str | None:
    m = _CODE_RE.search(text)
    return m.group(1) if m else None


def _extract_priority(text: str) -> int:
    m = _PRIORITY_RE.search(text)
    return int(m.group(1)) if m else 5


def _clean_brief(text: str) -> str:
    """Strip the marker + leading ``**CODE ...**`` bold and collapse ws."""
    text = text.replace(_AUTO_DEV_MARKER, " ")
    return re.sub(r"\s+", " ", text).strip()


def parse_auto_dev_items(markdown: str) -> list[TodoItem]:
    """Parse open ``- [ ]`` items carrying the ``(auto-dev)`` marker.

    Items without a parseable code are skipped (the code is the
    idempotency key — without it we can't dedupe safely).
    """
    items: list[TodoItem] = []
    seen: set[str] = set()
    for line in markdown.splitlines():
        m = _OPEN_ITEM_RE.match(line)
        if not m:
            continue
        body = m.group(1)
        if _AUTO_DEV_MARKER not in body:
            continue
        code = _extract_code(body)
        if not code or code in seen:
            continue
        seen.add(code)
        items.append(
            TodoItem(
                code=code,
                priority=_extract_priority(body),
                brief=_clean_brief(body),
                raw=line.rstrip(),
            )
        )
    return items


def eligible_items(items: list[TodoItem], existing_keys: set[str]) -> list[TodoItem]:
    """Drop items whose code already has a live (non-cancelled) dispatch."""
    return [it for it in items if it.code not in existing_keys]


def _existing_keys_from_queue(queue) -> set[str]:
    """Codes with a non-cancelled dispatch task (any non-terminal *or*
    completed/failed state — a shipped or human-flagged item should not
    re-enqueue; cancel it to re-feed)."""
    keys: set[str] = set()
    for task in queue.list_tasks(limit=500):
        if task.status == "cancelled":
            continue
        key = (task.payload or {}).get("todo_key")
        if key:
            keys.add(str(key))
    return keys


def _build_brief(item: TodoItem) -> str:
    return (
        f"Autonomous dev task from TODOS.md item {item.code}.\n\n"
        f"{item.brief}\n\n"
        "Implement the change in this worktree following the repo's conventions "
        "(see CLAUDE.md). When done, run `just pre-push` and make every gate pass. "
        "Keep the change scoped to this item; do not touch unrelated files."
    )


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--todos", default="TODOS.md", help="Path to TODOS.md (default: ./TODOS.md)")
    p.add_argument(
        "--dry-run", action="store_true", help="Print what would be enqueued; no DB writes."
    )
    args = p.parse_args(argv)

    todos_path = Path(args.todos)
    if not todos_path.is_file():
        logger.error("TODOS file not found: %s", todos_path)
        return 1
    items = parse_auto_dev_items(todos_path.read_text())
    if not items:
        logger.info("no open items tagged %s", _AUTO_DEV_MARKER)
        return 0

    existing: set[str] = set()
    queue = None
    try:
        from sibyl.dispatch.queue import DispatchQueue

        queue = DispatchQueue()
        existing = _existing_keys_from_queue(queue)
    except Exception as exc:  # noqa: BLE001 — DB optional for dry-run
        if not args.dry_run:
            logger.error("could not reach dispatch queue: %s", exc)
            return 2
        logger.warning("dry-run: DB unavailable (%s) — showing all parsed items", exc)

    todo = eligible_items(items, existing)
    logger.info(
        "%d tagged / %d already queued / %d eligible",
        len(items),
        len(items) - len(todo),
        len(todo),
    )
    for it in todo:
        if args.dry_run or queue is None:
            prio = f"P{it.priority}→prio {it.dispatch_priority}"
            print(f"[would enqueue] {it.code} ({prio}): {it.brief[:100]}")
            continue
        dispatch_id = queue.enqueue(
            parent_session="auto-dev",
            subtask_brief=_build_brief(it),
            payload={"todo_key": it.code, "source": "TODOS.md"},
            priority=it.dispatch_priority,
        )
        print(f"enqueued {it.code} as dispatch {dispatch_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
