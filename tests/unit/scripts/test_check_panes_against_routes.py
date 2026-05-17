"""Tests for scripts/check_panes_against_routes.py.

Smoke-tests the live repo and unit-tests the URL normalization +
collection helpers.
"""

from __future__ import annotations

import importlib
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "check_panes_against_routes.py"


def _load_module():
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))
    mod = importlib.import_module("check_panes_against_routes")
    return importlib.reload(mod)


def test_real_repo_exits_clean():
    result = subprocess.run(
        [sys.executable, str(_SCRIPT)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("/api/portal/foo", "/api/portal/foo"),
        ("/api/portal/foo?limit=10", "/api/portal/foo"),
        ("/api/portal/workspaces/${encodeURIComponent(name)}", "/api/portal/workspaces/{*}"),
        ("/api/portal/paper_soak/{domain}", "/api/portal/paper_soak/{*}"),
        ("/api/foo/", "/api/foo"),
    ],
)
def test_normalize_path(raw, expected):
    mod = _load_module()
    assert mod._normalize_path(raw) == expected


def test_collect_pane_urls_picks_up_fetch_calls(tmp_path, monkeypatch):
    mod = _load_module()
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    portal = tmp_path / "portal"
    portal.mkdir()
    (portal / "page.html").write_text('<script>fetch("/api/portal/x");</script>\n')
    (portal / "page.js").write_text('App.fetchJSON("/api/portal/y/${id}");\n')
    # Should ignore non-JS/HTML files.
    (portal / "other.txt").write_text('"/api/portal/zzz"\n')
    found = mod.collect_pane_urls((portal,))
    assert "/api/portal/x" in found
    assert "/api/portal/y/{*}" in found
    assert "/api/portal/zzz" not in found


def test_main_fails_when_url_missing(tmp_path, monkeypatch, capsys):
    mod = _load_module()
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    portal = tmp_path / "portal"
    portal.mkdir()
    (portal / "page.js").write_text('fetch("/api/portal/missing");\n')
    spec = tmp_path / "spec.yaml"
    spec.write_text(
        "openapi: 3.1.0\ninfo: {title: t, version: '0'}\n"
        "paths:\n  /api/portal/exists: {get: {responses: {'200': {description: ok}}}}\n"
    )
    monkeypatch.setattr(mod, "PORTAL_ROOTS", (portal,))
    rc = mod.main(["--declared", str(spec)])
    assert rc == 1
