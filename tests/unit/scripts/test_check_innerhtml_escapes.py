"""Tests for ``scripts/check_innerhtml_escapes.py``.

The linter catches the ``${err}``-style anti-pattern (PRs #141 / #302) where
an interpolation lands in ``innerHTML`` without going through
``App.escapeHtml(...)``. Audit 2026-05-22 (5th-pass) shipped the linter +
baseline; this suite covers the safe-pattern allowlist, the baseline
mechanism, and the end-to-end CLI against the current repo state.
"""

from __future__ import annotations

import importlib
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "check_innerhtml_escapes.py"


def _load_module():
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))
    try:
        if "check_innerhtml_escapes" in sys.modules:
            del sys.modules["check_innerhtml_escapes"]
        return importlib.import_module("check_innerhtml_escapes")
    finally:
        sys.path.pop(0)


def test_real_repo_exits_clean() -> None:
    """End-to-end: linter exits 0 against the current main + baseline."""
    result = subprocess.run(
        [sys.executable, str(_SCRIPT)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"linter failed on main: stdout={result.stdout!r} stderr={result.stderr!r}"
    )


@pytest.mark.parametrize(
    "expr,expected_safe",
    [
        ("App.escapeHtml(err)", True),
        ("App.escapeHtml(String(err))", True),
        ("escapeHtml(item.label)", True),
        ("safeClassName(cls)", True),
        ("42", True),
        ('"static"', True),
        ("items.length", True),
        ("(detail.checks || []).length", True),
        ("data.consecutive_failures ?? 0", True),
        ("data.host ?? '?'", True),
        ('count === 1 ? "y" : "ies"', True),
        ("idx", True),  # NUMERIC_NAMES allowlist
        ("W", True),  # NUMERIC_NAMES allowlist
        # Truncated-prefix heuristic: presence of escapeHtml( = safe.
        ("cond ? `<br>${App.escapeHtml(x)}", True),
        # .map().join() = pre-built fragment array.
        ("visible.map(renderRow).join('')", True),
        # NOT safe — bare identifiers from server-controlled data.
        ("err", False),
        ("item.url", False),
        ("page", False),  # ``page`` is from location.hash; explicitly not safe
        ("data.last_error", False),
        ("op.event_type.replace(/_/g, ' ')", False),
        ("humanStatus(dom.status, dom.season_label).toUpperCase()", False),
    ],
)
def test_safe_interp_classifier(expr: str, expected_safe: bool) -> None:
    mod = _load_module()
    assert mod._is_safe_interp(expr) is expected_safe, (
        f"_is_safe_interp({expr!r}) returned {not expected_safe}, expected {expected_safe}"
    )


def test_baseline_round_trip(tmp_path, monkeypatch) -> None:
    """``--write-baseline`` then no-arg should report zero new findings."""
    mod = _load_module()
    # Point baseline path at a tmp file so we don't disturb the real one.
    tmp_baseline = tmp_path / "baseline.txt"
    monkeypatch.setattr(mod, "BASELINE_PATH", tmp_baseline)
    # Re-invoke main() write-baseline then again with no args.
    monkeypatch.setattr(sys, "argv", ["check_innerhtml_escapes.py", "--write-baseline"])
    rc1 = mod.main()
    assert rc1 == 0
    assert tmp_baseline.exists()
    monkeypatch.setattr(sys, "argv", ["check_innerhtml_escapes.py"])
    rc2 = mod.main()
    assert rc2 == 0, "after write-baseline, normal run must report 0 new findings"
