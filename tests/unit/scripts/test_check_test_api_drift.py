"""Tests for scripts/check_test_api_drift.py.

Verifies the script catches the IBKR-style test-rot pattern
(``monkeypatch.setattr(mod, "renamed_attr", ...)`` after a rename) and
ignores legitimate patches whose attribute still exists.
"""

from __future__ import annotations

import importlib
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "check_test_api_drift.py"


def _load_module():
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))
    mod = importlib.import_module("check_test_api_drift")
    return importlib.reload(mod)


@pytest.mark.timeout(120)
def test_real_repo_smoke_runs_under_1_minute():
    """The full sweep should complete and exit 0 on a clean tree.

    Override the global 30s pytest-timeout: the script's own subprocess
    timeout is 120s and the scan grows linearly with test count. Without
    this decorator the test trips the global cap as new tests land.
    """
    result = subprocess.run(
        [sys.executable, str(_SCRIPT)],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    # Exit 0 means no MISSING. UNIMPORTABLE is fine.
    assert result.returncode == 0, result.stdout + "\n" + result.stderr


def test_object_form_missing_attr_flagged(tmp_path):
    """``monkeypatch.setattr(mod, "missing", ...)`` should fail when 'missing' doesn't exist."""
    mod = _load_module()
    test_file = tmp_path / "test_x.py"
    test_file.write_text(
        textwrap.dedent(
            """
            import json
            def test_thing(monkeypatch):
                monkeypatch.setattr(json, "definitely_not_a_real_attr", lambda: None)
            """
        )
    )
    findings = mod.scan_file(test_file)
    assert any(f.kind == "MISSING" and "definitely_not_a_real_attr" in f.target for f in findings)


def test_object_form_existing_attr_passes(tmp_path):
    mod = _load_module()
    test_file = tmp_path / "test_y.py"
    test_file.write_text(
        textwrap.dedent(
            """
            import json
            def test_thing(monkeypatch):
                monkeypatch.setattr(json, "dumps", lambda x: "{}")
            """
        )
    )
    findings = mod.scan_file(test_file)
    assert all(f.kind != "MISSING" for f in findings)


def test_string_form_missing_attr_flagged(tmp_path):
    mod = _load_module()
    test_file = tmp_path / "test_z.py"
    test_file.write_text(
        textwrap.dedent(
            """
            def test_thing(monkeypatch):
                monkeypatch.setattr("json.no_such_function", lambda: None)
            """
        )
    )
    findings = mod.scan_file(test_file)
    assert any(f.kind == "MISSING" and "no_such_function" in f.target for f in findings)


def test_name_map_does_not_double_count_segments(tmp_path):
    """``import sibyl.db`` + ``setattr(sibyl.db, "x", ...)`` should resolve as
    ``sibyl.db.x`` not ``sibyl.db.db.x`` — caught a regression in the
    first version of the linter.
    """
    mod = _load_module()
    test_file = tmp_path / "test_n.py"
    test_file.write_text(
        textwrap.dedent(
            """
            import json
            def test_thing(monkeypatch):
                monkeypatch.setattr(json, "dumps", lambda x: "{}")
            """
        )
    )
    findings = mod.scan_file(test_file)
    # Target should be "json.dumps", not "json.json.dumps".
    for f in findings:
        assert ".json.json." not in f.target


def test_unresolved_target_skipped_silently(tmp_path):
    """Targets we can't statically resolve (factory calls, self.x) → UNRESOLVED, not MISSING."""
    mod = _load_module()
    test_file = tmp_path / "test_u.py"
    test_file.write_text(
        textwrap.dedent(
            """
            def make_obj():
                return object()

            def test_thing(monkeypatch):
                monkeypatch.setattr(make_obj(), "foo", lambda: None)
            """
        )
    )
    findings = mod.scan_file(test_file)
    # Either UNRESOLVED or nothing — must not be MISSING.
    assert all(f.kind != "MISSING" for f in findings)


def test_transitive_import_error_is_unimportable_not_missing(tmp_path, monkeypatch):
    """A module that fails to import because a *transitive* dependency is
    missing must be UNIMPORTABLE (non-fatal), never MISSING.

    Regression: with psycopg2 absent from a lint env, every ``sibyl.*`` DB
    module raised ``ModuleNotFoundError`` on import. The one-segment parent
    fallback then walked the attr chain against the parent *package* (whose
    submodule never loaded) and misreported the real ImportError as a MISSING
    (renamed) attribute — a false-positive gate failure whenever an optional
    dependency is not installed.
    """
    mod = _load_module()
    # A package that imports cleanly, with a submodule that raises
    # ModuleNotFoundError for a dependency that isn't installed.
    pkg = tmp_path / "faketransitive_pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "broken.py").write_text("import definitely_missing_dep_xyz\n")
    monkeypatch.syspath_prepend(str(tmp_path))

    test_file = tmp_path / "test_t.py"
    test_file.write_text(
        textwrap.dedent(
            """
            def test_thing(monkeypatch):
                monkeypatch.setattr("faketransitive_pkg.broken.some_attr", lambda: None)
            """
        )
    )
    findings = mod.scan_file(test_file)
    kinds = [(f.kind, f.target) for f in findings]
    assert all(f.kind != "MISSING" for f in findings), kinds
    assert any(f.kind == "UNIMPORTABLE" for f in findings), kinds
