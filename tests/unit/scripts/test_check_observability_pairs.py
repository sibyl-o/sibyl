"""Tests for scripts/check_observability_pairs.py.

The script scans the live ``src/`` tree, so these tests mostly verify the
helper functions (find_writers / find_readers / _is_under) against
inputs we construct in tmp_path. The end-to-end CLI is also smoke-tested
against the real repo state — should always exit 0 on a clean main.
"""

from __future__ import annotations

import importlib
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "check_observability_pairs.py"


def _load_module():
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))
    mod = importlib.import_module("check_observability_pairs")
    return importlib.reload(mod)


def test_real_repo_exits_clean():
    """A smoke test: the linter should exit 0 against the current main."""
    result = subprocess.run(
        [sys.executable, str(_SCRIPT)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr


def test_find_writers_detects_observed_inserts(tmp_path, monkeypatch):
    mod = _load_module()
    # Re-root REPO_ROOT so path.relative_to() works inside tmp_path.
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    src = tmp_path / "src"
    src.mkdir()
    (src / "writer.py").write_text(
        '"""writer"""\nq = "INSERT INTO sibyl_events (channel) VALUES (%s)"\n'
    )
    out = mod.find_writers(src)
    assert "sibyl_events" in out
    assert out["sibyl_events"][0][1] == 2  # lineno


def test_find_readers_detects_select_join_update(tmp_path, monkeypatch):
    mod = _load_module()
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    src = tmp_path / "src"
    src.mkdir()
    (src / "reader.py").write_text(
        '"""reader"""\n'
        'a = "SELECT * FROM festina_runs"\n'
        'b = "JOIN festina_runs ON ..."\n'
        'c = "UPDATE festina_runs SET x=1"\n'
    )
    out = mod.find_readers((src,))
    assert "festina_runs" in out
    assert len(out["festina_runs"]) == 3


def test_is_under_handles_files_and_dirs(tmp_path):
    mod = _load_module()
    monitoring = tmp_path / "monitoring"
    monitoring.mkdir()
    inside = monitoring / "x.py"
    inside.write_text("")
    outside = tmp_path / "outside.py"
    outside.write_text("")
    assert mod._is_under(inside, (monitoring,))
    assert not mod._is_under(outside, (monitoring,))
