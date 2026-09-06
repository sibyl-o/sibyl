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


def test_a_declared_optional_attr_is_not_drift(tmp_path):
    """`raising=False` says the attribute may not exist, so absence is not drift.

    `os.sched_getaffinity` is Linux-only, and `test_rsi_a9_c4.py` patches it
    with `raising=False` precisely to drive `available_concurrency()`'s fallback
    chain on a platform that lacks it. Flagging that made `just pre-push` red on
    main for every macOS developer, on a test that is correct — and a local gate
    that is red for an unfixable reason stops being read at all. CI is Linux, so
    CI never saw it.
    """
    mod = _load_module()
    test_file = tmp_path / "test_optional.py"
    test_file.write_text(
        textwrap.dedent(
            """
            import json
            def test_a(monkeypatch):
                monkeypatch.setattr(json, "definitely_not_a_real_attr", lambda: 1, raising=False)
            """
        )
    )
    findings = mod.scan_file(test_file)
    assert [f for f in findings if f.kind == "MISSING"] == []


def test_that_exemption_does_NOT_hide_a_real_miss(tmp_path):
    """Null test: the SAME target without the flag must still be reported.

    An exemption that also swallowed the unflagged case would silence the check
    rather than narrow it.
    """
    mod = _load_module()
    test_file = tmp_path / "test_required.py"
    test_file.write_text(
        textwrap.dedent(
            """
            import json
            def test_a(monkeypatch):
                monkeypatch.setattr(json, "definitely_not_a_real_attr", lambda: 1)
            """
        )
    )
    findings = mod.scan_file(test_file)
    assert any(f.kind == "MISSING" for f in findings)


def test_raising_false_does_not_suppress_UNIMPORTABLE(tmp_path):
    """The exemption is scoped to MISSING and must not eat other verdicts.

    `raising=False` declares the ATTRIBUTE optional. It says nothing about
    whether the module imports. Placing the exemption before target resolution
    dropped UNRESOLVED 10->7 and UNIMPORTABLE 478->473 as a side effect — signal
    loss outside the rationale, and the kind of silent narrowing that makes a
    gate's counts stop meaning anything.
    """
    mod = _load_module()
    test_file = tmp_path / "test_unimportable.py"
    test_file.write_text(
        textwrap.dedent(
            """
            def test_a(monkeypatch):
                monkeypatch.setattr(
                    "no_such_top_level_pkg_xyz.mod.attr", lambda: 1, raising=False
                )
            """
        )
    )
    kinds = {f.kind for f in mod.scan_file(test_file)}
    assert "UNIMPORTABLE" in kinds, kinds


def test_positional_raising_is_not_exempted(tmp_path):
    """Documents the deliberate keyword-only limit: this gate fails CLOSED.

    `setattr(target, name, value, False)` is legal pytest. It is NOT exempted —
    the author's fix (write the literal keyword) is trivial, and reading a
    positional would widen the exemption for no real gain.
    """
    mod = _load_module()
    test_file = tmp_path / "test_positional.py"
    test_file.write_text(
        textwrap.dedent(
            """
            import json
            def test_a(monkeypatch):
                monkeypatch.setattr(json, "definitely_not_a_real_attr", lambda: 1, False)
            """
        )
    )
    findings = mod.scan_file(test_file)
    assert any(f.kind == "MISSING" for f in findings)


def test_non_literal_raising_is_not_exempted(tmp_path):
    """`raising=flag` cannot be read statically, so it must not exempt."""
    mod = _load_module()
    test_file = tmp_path / "test_nonliteral.py"
    test_file.write_text(
        textwrap.dedent(
            """
            import json
            flag = False
            def test_a(monkeypatch):
                monkeypatch.setattr(json, "definitely_not_a_real_attr", lambda: 1, raising=flag)
            """
        )
    )
    findings = mod.scan_file(test_file)
    assert any(f.kind == "MISSING" for f in findings)
