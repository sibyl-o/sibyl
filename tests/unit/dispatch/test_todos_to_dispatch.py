"""Tests for ``scripts/todos_to_dispatch.py`` — the TODOS.md → queue feeder.

Covers the pure parse/dedup logic (no DB): only ``(auto-dev)``-tagged
open items are picked up, codes are extracted as idempotency keys, and
already-queued codes are filtered out.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def feeder():
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))
    try:
        if "todos_to_dispatch" in sys.modules:
            del sys.modules["todos_to_dispatch"]
        yield importlib.import_module("todos_to_dispatch")
    finally:
        sys.path.pop(0)


_SAMPLE = """
# TODOS

- [x] **D1 — SHIPPED.** already done, has (auto-dev) but checked off.
- [ ] **D14 (P4, M, hypothesis) — Feature contract unenforced.** Make it fail-loud. (auto-dev)
- [ ] **D17 (P5, S, verified) — Decide Festina producer roadmap.** Not tagged, skip.
- [ ] **CON-OP-4 (P2) — wire LessonsWritebackSubscriber.** one-liner. (auto-dev)
- [ ] No code here but tagged (auto-dev)
- [ ] **LV-2 (P2)** — xlang correctness. (auto-dev)
"""


def test_parse_picks_only_tagged_open_items(feeder) -> None:
    items = feeder.parse_auto_dev_items(_SAMPLE)
    codes = {it.code for it in items}
    # D1 is checked off (- [x]); D17 untagged; "No code" has no code → all excluded.
    assert codes == {"D14", "CON-OP-4", "LV-2"}


def test_parse_extracts_priority(feeder) -> None:
    by_code = {it.code: it for it in feeder.parse_auto_dev_items(_SAMPLE)}
    assert by_code["D14"].priority == 4
    assert by_code["CON-OP-4"].priority == 2
    assert by_code["LV-2"].priority == 2


def test_dispatch_priority_inverts_p_level(feeder) -> None:
    by_code = {it.code: it for it in feeder.parse_auto_dev_items(_SAMPLE)}
    assert by_code["D14"].dispatch_priority == 6  # P4 → 10-4
    assert by_code["CON-OP-4"].dispatch_priority == 8  # P2 → 10-2


def test_brief_strips_marker(feeder) -> None:
    by_code = {it.code: it for it in feeder.parse_auto_dev_items(_SAMPLE)}
    assert "(auto-dev)" not in by_code["D14"].brief
    assert "Feature contract" in by_code["D14"].brief


def test_eligible_filters_existing_keys(feeder) -> None:
    items = feeder.parse_auto_dev_items(_SAMPLE)
    eligible = feeder.eligible_items(items, existing_keys={"CON-OP-4"})
    assert {it.code for it in eligible} == {"D14", "LV-2"}


def test_untagged_item_never_parsed(feeder) -> None:
    items = feeder.parse_auto_dev_items("- [ ] **D99 (P1) — untagged item.**")
    assert items == []
