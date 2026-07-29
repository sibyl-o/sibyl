"""Tests for scripts/check_required_check_triggers.py.

The guard's whole job is to catch the deadlock shape that stranded #1473/#1535:
a workflow producing a branch-protection-required context filtered off the
``pull_request`` event, so the context never reports and the PR is unmergeable
forever. These tests drive ``check()`` against synthetic workflow files, plus a
smoke test against the real repo (must be clean on a fixed main).
"""

from __future__ import annotations

import importlib
import subprocess
import sys
import textwrap
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "check_required_check_triggers.py"

_CONTEXTS = ("lint",)


def _load_module():
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))
    mod = importlib.import_module("check_required_check_triggers")
    return importlib.reload(mod)


def _write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "wf.yml"
    path.write_text(textwrap.dedent(body).lstrip(), encoding="utf-8")
    return path


def test_real_repo_exits_clean():
    """Smoke test: the real ci.yml/test.yml must always run on pull_request."""
    result = subprocess.run(
        [sys.executable, str(_SCRIPT)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr


def test_unfiltered_pull_request_is_clean(tmp_path):
    mod = _load_module()
    wf = _write(
        tmp_path,
        """
        name: Test
        on:
          push:
            branches: [main]
            paths-ignore: ['**/*.md']
          pull_request:
            branches: [main]
        """,
    )
    assert mod.check(wf, _CONTEXTS) == []


def test_paths_ignore_on_pull_request_is_flagged(tmp_path):
    """The exact #1535 shape: docs-only PRs never produce the required context."""
    mod = _load_module()
    wf = _write(
        tmp_path,
        """
        name: Test
        on:
          pull_request:
            branches: [main]
            paths-ignore: ['docs/**', '**/*.md']
        """,
    )
    problems = mod.check(wf, _CONTEXTS)
    assert len(problems) == 1
    assert "paths-ignore" in problems[0]
    assert "lint" in problems[0]


def test_paths_allowlist_on_pull_request_is_flagged(tmp_path):
    """The inverse filter deadlocks identically — any PR outside it is stuck."""
    mod = _load_module()
    wf = _write(
        tmp_path,
        """
        name: Test
        on:
          pull_request:
            paths: ['src/**']
        """,
    )
    problems = mod.check(wf, _CONTEXTS)
    assert len(problems) == 1
    assert "`paths:`" in problems[0]


def test_both_filters_flagged_separately(tmp_path):
    mod = _load_module()
    wf = _write(
        tmp_path,
        """
        name: Test
        on:
          pull_request:
            paths: ['src/**']
            paths-ignore: ['docs/**']
        """,
    )
    assert len(mod.check(wf, _CONTEXTS)) == 2


def test_missing_pull_request_trigger_is_flagged(tmp_path):
    """No PR trigger at all is the same deadlock, reached a different way."""
    mod = _load_module()
    wf = _write(
        tmp_path,
        """
        name: Test
        on:
          push:
            branches: [main]
        """,
    )
    problems = mod.check(wf, _CONTEXTS)
    assert len(problems) == 1
    assert "no `pull_request:` trigger" in problems[0]


def test_bare_pull_request_key_is_clean(tmp_path):
    """`pull_request:` with no body is unfiltered — fires on every PR."""
    mod = _load_module()
    wf = _write(
        tmp_path,
        """
        name: Test
        on:
          pull_request:
        """,
    )
    assert mod.check(wf, _CONTEXTS) == []


def test_on_list_form_including_pull_request_is_clean(tmp_path):
    """`on: [push, pull_request]` carries no filters — unfiltered by construction."""
    mod = _load_module()
    wf = _write(
        tmp_path,
        """
        name: Test
        on: [push, pull_request]
        """,
    )
    assert mod.check(wf, _CONTEXTS) == []


def test_on_scalar_form_without_pull_request_is_flagged(tmp_path):
    mod = _load_module()
    wf = _write(
        tmp_path,
        """
        name: Test
        on: push
        """,
    )
    assert len(mod.check(wf, _CONTEXTS)) == 1


def test_on_parsed_as_yaml_boolean_is_handled(tmp_path):
    """YAML 1.1 makes `on:` the boolean True; the guard must not miss it."""
    mod = _load_module()
    wf = _write(
        tmp_path,
        """
        name: Test
        on:
          pull_request:
            paths-ignore: ['**/*.md']
        """,
    )
    import yaml

    parsed = yaml.safe_load(wf.read_text(encoding="utf-8"))
    assert True in parsed, "precondition: PyYAML folds `on:` to the boolean True"
    assert len(mod.check(wf, _CONTEXTS)) == 1


def test_every_declared_workflow_exists():
    """A stale entry in REQUIRED_CHECK_WORKFLOWS must fail loudly, not silently."""
    mod = _load_module()
    for name in mod.REQUIRED_CHECK_WORKFLOWS:
        assert (mod.WORKFLOWS / name).exists(), f"{name} declared but missing"
