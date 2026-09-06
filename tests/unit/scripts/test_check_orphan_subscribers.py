"""Tests for ``scripts/check_orphan_subscribers.py``.

The guard flags ``SettlementBus`` subscriber classes (defining ``on_settlement``)
that are never constructed in ``src/`` — built-but-never-wired dead weight, the
shape of ``ModelPerformanceMonitor`` (dead-code audit 2026-06-04). A baseline
grandfathers existing orphans so only *new* ones fail. This suite covers the
AST construction detector, the base-class / ``__all__`` / exemption filters,
the baseline mechanism, and the end-to-end CLI against the real repo.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

# The end-to-end tests AST-parse every module under src/; on a contended runner
# that blows the global 60s cap (fired 2026-09-01 on main and on two unrelated
# config PRs, blocking the merge queue). Same per-module override convention as
# tests/unit/test_audit_wiring.py, which walks the repo for the same reason.
pytestmark = pytest.mark.timeout(120)

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_module():
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))
    try:
        if "check_orphan_subscribers" in sys.modules:
            del sys.modules["check_orphan_subscribers"]
        return importlib.import_module("check_orphan_subscribers")
    finally:
        sys.path.pop(0)


@pytest.fixture
def mod():
    return _load_module()


# ── end-to-end against the real repo ──────────────────────────────────


def test_real_repo_exits_clean(mod):
    """With the committed baseline, the guard must pass on the real repo."""
    assert mod.main([]) == 0


def test_real_repo_has_baselined_orphans(mod):
    """Sanity: there are baselined orphans (incl. the audit's ModelPerformanceMonitor)."""
    orphans = mod.find_orphans()
    assert any("ModelPerformanceMonitor" in o for o in orphans)


# ── synthetic src tree (isolated from the real repo) ──────────────────


def _build_src(tmp_path: Path, files: dict[str, str]) -> Path:
    src = tmp_path / "src" / "sibyl"
    for rel, body in files.items():
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    return src


def _point_mod_at(mod, tmp_path: Path, src: Path) -> None:
    mod.SRC = src
    mod.REPO_ROOT = tmp_path
    mod.BASELINE_PATH = tmp_path / "baseline.txt"


def test_flags_unwired_subscriber(mod, tmp_path):
    src = _build_src(
        tmp_path,
        {
            "monitoring/orphan.py": (
                "class Orphan:\n    def on_settlement(self, event):\n        return None\n"
            ),
        },
    )
    _point_mod_at(mod, tmp_path, src)
    orphans = mod.find_orphans()
    assert orphans == ["src/sibyl/monitoring/orphan.py::Orphan"]


def test_passes_wired_subscriber(mod, tmp_path):
    """A subscriber that is actually constructed somewhere is NOT flagged."""
    src = _build_src(
        tmp_path,
        {
            "monitoring/wired.py": (
                "class Wired:\n    def on_settlement(self, event):\n        return None\n"
            ),
            "factory.py": (
                "from sibyl.monitoring.wired import Wired\n"
                "def build(bus):\n"
                "    w = Wired()\n"
                "    bus.subscribe(w)\n"
            ),
        },
    )
    _point_mod_at(mod, tmp_path, src)
    assert mod.find_orphans() == []


def test_same_file_wiring_not_flagged(mod, tmp_path):
    """Construction in the SAME file (real code, not a docstring) counts."""
    src = _build_src(
        tmp_path,
        {
            "monitoring/selfwired.py": (
                "class SelfWired:\n"
                "    def on_settlement(self, event):\n"
                "        return None\n"
                "\n"
                "def install(bus):\n"
                "    bus.subscribe(SelfWired())\n"
            ),
        },
    )
    _point_mod_at(mod, tmp_path, src)
    assert mod.find_orphans() == []


def test_docstring_construction_is_not_wiring(mod, tmp_path):
    """A construction that appears only inside a docstring does NOT count."""
    src = _build_src(
        tmp_path,
        {
            "monitoring/doconly.py": (
                "class DocOnly:\n"
                '    """Example::\n'
                "\n"
                "        m = DocOnly()\n"
                '    """\n'
                "    def on_settlement(self, event):\n"
                "        return None\n"
            ),
        },
    )
    _point_mod_at(mod, tmp_path, src)
    assert mod.find_orphans() == ["src/sibyl/monitoring/doconly.py::DocOnly"]


def test_excludes_protocol_definition(mod, tmp_path):
    src = _build_src(
        tmp_path,
        {
            "bus.py": (
                "from typing import Protocol\n"
                "class SettlementSubscriber(Protocol):\n"
                "    def on_settlement(self, event): ...\n"
            ),
        },
    )
    _point_mod_at(mod, tmp_path, src)
    assert mod.find_orphans() == []


def test_excludes_base_class(mod, tmp_path):
    """A subscriber subclassed elsewhere is a base — the subclass is the wiring."""
    src = _build_src(
        tmp_path,
        {
            "base.py": (
                "class BaseSub:\n    def on_settlement(self, event):\n        return None\n"
            ),
            "child.py": (
                "from sibyl.base import BaseSub\n"
                "class ChildSub(BaseSub):\n"
                "    pass\n"
                "def install(bus):\n"
                "    bus.subscribe(ChildSub())\n"
            ),
        },
    )
    _point_mod_at(mod, tmp_path, src)
    # BaseSub excluded (base class); ChildSub is constructed → not flagged.
    assert mod.find_orphans() == []


def test_excludes_init_export(mod, tmp_path):
    src = _build_src(
        tmp_path,
        {
            "monitoring/pub.py": (
                "class PublicSub:\n    def on_settlement(self, event):\n        return None\n"
            ),
            "monitoring/__init__.py": ('__all__ = ["PublicSub"]\n'),
        },
    )
    _point_mod_at(mod, tmp_path, src)
    assert mod.find_orphans() == []


def test_allow_orphan_exemption(mod, tmp_path):
    src = _build_src(
        tmp_path,
        {
            "monitoring/exempt.py": (
                "# allow-orphan: wired dynamically by the gmk-only bootstrap\n"
                "class ExemptSub:\n"
                "    def on_settlement(self, event):\n"
                "        return None\n"
            ),
        },
    )
    _point_mod_at(mod, tmp_path, src)
    assert mod.find_orphans() == []


def test_non_subscriber_class_ignored(mod, tmp_path):
    src = _build_src(
        tmp_path,
        {"monitoring/plain.py": ("class Plain:\n    def compute(self):\n        return 1\n")},
    )
    _point_mod_at(mod, tmp_path, src)
    assert mod.find_orphans() == []


def test_baseline_grandfathers(mod, tmp_path):
    src = _build_src(
        tmp_path,
        {
            "monitoring/orphan.py": (
                "class Orphan:\n    def on_settlement(self, event):\n        return None\n"
            ),
        },
    )
    _point_mod_at(mod, tmp_path, src)
    # Without baseline → fails.
    assert mod.main([]) == 1
    # Write baseline → now clean.
    assert mod.main(["--write-baseline"]) == 0
    assert mod.main([]) == 0
    # New orphan added after baseline → fails again.
    (src / "monitoring" / "second.py").write_text(
        "class Second:\n    def on_settlement(self, event):\n        return None\n",
        encoding="utf-8",
    )
    assert mod.main([]) == 1
