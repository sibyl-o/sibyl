"""Tests for ``scripts/check_hardcoded_paths.py``.

The linter (AD-17) flags hardcoded ``/home/sibyl`` / ``/Users/`` absolute paths
in ``src/sibyl/**`` — operator-specific literals that work on one machine and
break everywhere else. A baseline grandfathers pre-existing hits so the guard
only blocks *new* literals. This suite covers the regex matcher, the baseline
mechanism, and the end-to-end CLI against the current repo state.
"""

from __future__ import annotations

import importlib
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "check_hardcoded_paths.py"


def _load_module():
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))
    try:
        if "check_hardcoded_paths" in sys.modules:
            del sys.modules["check_hardcoded_paths"]
        return importlib.import_module("check_hardcoded_paths")
    finally:
        sys.path.pop(0)


def test_real_repo_exits_clean() -> None:
    """End-to-end: linter exits 0 against the current tree + baseline."""
    result = subprocess.run(
        [sys.executable, str(_SCRIPT)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"linter failed: stdout={result.stdout!r} stderr={result.stderr!r}"
    )


@pytest.mark.parametrize(
    "line,expected",
    [
        ('CLAUDE = "/home/sibyl/.local/bin/claude"', ["/home/sibyl/.local/bin/claude"]),
        ("path = '/Users/dro/sibyl/data'", ["/Users/dro/sibyl/data"]),
        # Bare prefix with trailing delimiter still matches.
        ('root = "/home/sibyl/"', ["/home/sibyl/"]),
        # Two literals on one line → two matches.
        (
            'a, b = "/home/sibyl/x", "/Users/me/y"',
            ["/home/sibyl/x", "/Users/me/y"],
        ),
        # Quote/backtick/paren/whitespace terminate the literal.
        ('Path("/home/sibyl/sibyl") / "data"', ["/home/sibyl/sibyl"]),
        # No hardcoded path → no matches.
        ('p = Path.home() / "sibyl" / "data"', []),
        ("# derive from REPO_ROOT, never hardcode", []),
        # Unrelated absolute paths are out of scope.
        ('tmp = "/tmp/sibyl-dx/foo.json"', []),
        ('etc = "/etc/sibyl/config"', []),
    ],
)
def test_path_matcher(line: str, expected: list[str]) -> None:
    mod = _load_module()
    assert mod.PATH_RE.findall(line) == expected


def test_baseline_round_trip(tmp_path, monkeypatch) -> None:
    """``--write-baseline`` then a no-arg run should report zero new findings."""
    mod = _load_module()
    tmp_baseline = tmp_path / "baseline.txt"
    monkeypatch.setattr(mod, "BASELINE_PATH", tmp_baseline)
    monkeypatch.setattr(sys, "argv", ["check_hardcoded_paths.py", "--write-baseline"])
    rc1 = mod.main()
    assert rc1 == 0
    assert tmp_baseline.exists()
    monkeypatch.setattr(sys, "argv", ["check_hardcoded_paths.py"])
    rc2 = mod.main()
    assert rc2 == 0, "after write-baseline, normal run must report 0 new findings"


def test_ignore_baseline_reports_existing(tmp_path, monkeypatch, capsys) -> None:
    """``--ignore-baseline`` surfaces grandfathered literals as failures."""
    mod = _load_module()
    # Point at an empty baseline so any real hit must come from the source tree.
    monkeypatch.setattr(mod, "BASELINE_PATH", tmp_path / "empty.txt")
    monkeypatch.setattr(sys, "argv", ["check_hardcoded_paths.py", "--ignore-baseline"])
    rc = mod.main()
    assert rc == 1, "with no baseline, the existing literals must fail the guard"
    captured = capsys.readouterr()
    assert "NEW hardcoded absolute path" in captured.err


def test_scan_file_detects_literal(tmp_path) -> None:
    """``_scan_file`` reports line number and the matched literal."""
    mod = _load_module()
    f = tmp_path / "mod.py"
    f.write_text('x = 1\nLOG = "/home/sibyl/claude-routines/logs"\n', encoding="utf-8")
    findings = mod._scan_file(f)
    assert findings == [
        (2, 'LOG = "/home/sibyl/claude-routines/logs"', "/home/sibyl/claude-routines/logs")
    ]
