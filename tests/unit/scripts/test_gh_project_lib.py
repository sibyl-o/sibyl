"""Tests for scripts/_gh_project_lib.py — the shared `gh` CLI wrapper.

Every function here shells out to the real `gh` binary in production; tests
never do that — they monkeypatch subprocess.run and assert on the argv gh
would have received, plus on how stdout/stderr/returncode get turned into
either a return value or a GhCommandError.
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "_gh_project_lib.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("_gh_project_lib", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gh_lib = _load_module()


def _fake_run(returncode: int, stdout: str = "", stderr: str = ""):
    def _inner(args, input=None, capture_output=None, text=None, check=None):
        result = MagicMock()
        result.args = args
        result.returncode = returncode
        result.stdout = stdout
        result.stderr = stderr
        return result

    return _inner


def test_run_gh_returns_stdout_on_success(monkeypatch):
    monkeypatch.setattr(subprocess, "run", _fake_run(0, stdout="hello\n"))
    assert gh_lib.run_gh(["issue", "list"]) == "hello\n"


def test_run_gh_prepends_gh_binary(monkeypatch):
    captured = {}

    def _capture(args, **kwargs):
        captured["args"] = args
        result = MagicMock()
        result.returncode = 0
        result.stdout = ""
        result.stderr = ""
        return result

    monkeypatch.setattr(subprocess, "run", _capture)
    gh_lib.run_gh(["project", "list", "--owner", "sibyl-o"])
    assert captured["args"] == ["gh", "project", "list", "--owner", "sibyl-o"]


def test_run_gh_raises_on_nonzero_exit(monkeypatch):
    monkeypatch.setattr(subprocess, "run", _fake_run(1, stderr="boom"))
    with pytest.raises(gh_lib.GhCommandError) as exc_info:
        gh_lib.run_gh(["issue", "list"])
    assert exc_info.value.returncode == 1
    assert "boom" in str(exc_info.value)


def test_run_gh_passes_input_text(monkeypatch):
    captured = {}

    def _capture(args, input=None, **kwargs):
        captured["input"] = input
        result = MagicMock()
        result.returncode = 0
        result.stdout = ""
        result.stderr = ""
        return result

    monkeypatch.setattr(subprocess, "run", _capture)
    gh_lib.run_gh(["issue", "comment", "1", "--body-file", "-"], input_text="hi")
    assert captured["input"] == "hi"


def test_run_gh_json_parses_stdout(monkeypatch):
    monkeypatch.setattr(subprocess, "run", _fake_run(0, stdout='{"a": 1}'))
    assert gh_lib.run_gh_json(["project", "list", "--format", "json"]) == {"a": 1}
