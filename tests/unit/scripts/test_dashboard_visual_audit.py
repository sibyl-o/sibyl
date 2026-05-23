"""Tests for ``scripts/dashboard_visual_audit.py``.

Audit 2026-05-22 (5th-pass dashboard audit) found ``DEFAULT_PAGES`` had drifted
behind the filesystem: 5 pages (paper-soak, paper-trading, prs, sports,
tomorrow) had shipped without a registry update, so the hourly Telegram audit
couldn't regress them. The fix made ``DEFAULT_PAGES`` derived; this test
guards against the inverse — derivation breaking and silently shrinking the
audited surface.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_PAGES_DIR = _REPO_ROOT / "src" / "sibyl" / "monitoring" / "static" / "portal" / "pages"


def _expected_pages_sorted_pinned() -> list[str]:
    pages = sorted(p.stem for p in _PAGES_DIR.glob("*.html"))
    pinned = "live"
    if pinned in pages:
        pages.remove(pinned)
        return [pinned, *pages]
    return pages


@pytest.fixture
def visual_audit_module(monkeypatch):
    """Import ``dashboard_visual_audit`` with playwright stubbed.

    Playwright is a visual-audit-only extra; CI's unit-tests stage doesn't
    install it. Stub the import so the module loads with its DEFAULT_PAGES
    derivation intact.
    """
    fake_playwright = MagicMock()
    fake_playwright.sync_api = MagicMock(
        ConsoleMessage=MagicMock,
        Page=MagicMock,
        Request=MagicMock,
        Response=MagicMock,
        sync_playwright=MagicMock(),
        Error=Exception,
    )
    monkeypatch.setitem(sys.modules, "playwright", fake_playwright)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_playwright.sync_api)
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))
    try:
        import importlib

        if "dashboard_visual_audit" in sys.modules:
            del sys.modules["dashboard_visual_audit"]
        return importlib.import_module("dashboard_visual_audit")
    finally:
        sys.path.pop(0)


def test_default_pages_matches_filesystem(visual_audit_module) -> None:
    """Every ``pages/*.html`` is covered by the visual-audit registry."""
    assert visual_audit_module.DEFAULT_PAGES == _expected_pages_sorted_pinned(), (
        "DEFAULT_PAGES drifted from pages/*.html — derivation broken?"
    )


def test_pages_directory_has_pages() -> None:
    """Sanity: the pages directory exists and has > 10 page fragments."""
    found = list(_PAGES_DIR.glob("*.html"))
    assert len(found) >= 10, f"expected ≥10 page fragments under {_PAGES_DIR}, got {len(found)}"
