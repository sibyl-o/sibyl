"""Tests for scripts/check_portal_pages_drift.py.

The guard asserts the portal page registry is consistent across its three
declaration sites: the server ``PAGES`` dict (portal_routes.py), the sidebar
nav in index.html (which portal.js derives its routable set from), and the
fragment files under pages/. See dashboard audit 2026-06-09 F#2 for the drift
this prevents (portal.js once hardcoded 11 of 20 pages).
"""

from __future__ import annotations

import importlib
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "check_portal_pages_drift.py"


def _load_module():
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))
    try:
        if "check_portal_pages_drift" in sys.modules:
            del sys.modules["check_portal_pages_drift"]
        return importlib.import_module("check_portal_pages_drift")
    finally:
        sys.path.pop(0)


def test_real_repo_exits_clean() -> None:
    """End-to-end: the guard exits 0 against the current tree."""
    result = subprocess.run(
        [sys.executable, str(_SCRIPT)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"guard failed on current tree: stdout={result.stdout!r} stderr={result.stderr!r}"
    )


def test_server_pages_parses_dict_literal() -> None:
    mod = _load_module()
    src = 'X = 1\nPAGES = {\n    "live": "live.html",\n    "audit": "audit.html",\n}\n'
    assert mod.server_pages(src) == {"live": "live.html", "audit": "audit.html"}


def test_server_pages_missing_raises() -> None:
    mod = _load_module()
    with pytest.raises(ValueError, match="not found"):
        mod.server_pages("OTHER = {'a': 1}\n")


def test_server_pages_non_dict_raises() -> None:
    mod = _load_module()
    with pytest.raises(ValueError, match="not a dict"):
        mod.server_pages("PAGES = ['live']\n")


def test_nav_regex_matches_real_index_shape() -> None:
    mod = _load_module()
    html = (
        '<a class="nav-link" data-page="live" href="#live"><span>1 · Live</span></a>\n'
        '<a class="nav-link" data-page="paper-trading" href="#paper-trading">π</a>\n'
        '<a class="other" data-page="nope">x</a>\n'
    )
    assert mod.DATA_PAGE_RE.findall(html) == ["live", "paper-trading"]


def test_hardcoded_pages_literal_detected() -> None:
    mod = _load_module()
    assert mod.HARDCODED_PAGES_RE.search('const PAGES = ["live", "audit"];')
    assert mod.HARDCODED_PAGES_RE.search("const PAGES  =  [")
    # The derived form must NOT trip the guard.
    assert not mod.HARDCODED_PAGES_RE.search(
        'const PAGES = Array.from(document.querySelectorAll(".nav-link[data-page]"))'
    )
