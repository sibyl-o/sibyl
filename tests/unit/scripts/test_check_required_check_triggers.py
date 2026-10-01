"""Tests for scripts/check_required_check_triggers.py.

The guard's job is to catch the deadlock shape that stranded #1473/#1535: a
workflow producing a branch-protection-required context that can be filtered off
the ``pull_request`` event, so the context never reports and the PR is
unmergeable forever. False negatives are what matter here — a guard that says OK
while a deadlock exists is worse than no guard — so most of these tests assert
that a specific silencing edit IS caught.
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

# The contexts branch protection on `main` actually requires, frozen here as a
# tripwire for the guard's one structural hole: REQUIRED_CHECK_WORKFLOWS is
# hand-maintained and cannot see branch-protection state, so a NEW required
# context from an unlisted workflow would leave the guard silently green.
# Re-read the live list with:
#   gh api repos/sibyl-o/sibyl/branches/main/protection/required_status_checks \
#     --jq '.contexts[]'
# Changing branch protection without updating REQUIRED_CHECK_WORKFLOWS reds this.
_REQUIRED_CONTEXTS_ON_MAIN = {
    "lint",
    "typecheck",
    "config-validate",
    "ocaml",
    "test (domains, tests/unit/domains)",
    # The non-domains parts (ci.yml, 2026-10-01): branch protection must list these
    # three in place of "test (non-domains, tests/unit --ignore=tests/unit/domains)".
    "test (non-domains-1, 1)",
    "test (non-domains-2, 2)",
    "test (non-domains-3, 3)",
}


def _load_module():
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))
    mod = importlib.import_module("check_required_check_triggers")
    return importlib.reload(mod)


def _write(tmp_path: Path, on_block: str) -> Path:
    """A minimal workflow with a `lint` job, so only the trigger under test varies."""
    path = tmp_path / "wf.yml"
    path.write_text(
        textwrap.dedent(on_block).strip() + "\njobs:\n  lint:\n    runs-on: ubuntu-latest\n",
        encoding="utf-8",
    )
    return path


# --- the real repo -----------------------------------------------------------


def test_real_repo_exits_clean():
    """Smoke test: the real ci.yml/test.yml must always run on pull_request."""
    result = subprocess.run(
        [sys.executable, str(_SCRIPT)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr


def test_declared_contexts_match_branch_protection():
    """The hand-maintained map must cover exactly what `main` requires."""
    mod = _load_module()
    declared = {ctx for ctxs in mod.REQUIRED_CHECK_WORKFLOWS.values() for ctx in ctxs}
    assert declared == _REQUIRED_CONTEXTS_ON_MAIN


def test_every_declared_workflow_exists():
    """A stale entry in REQUIRED_CHECK_WORKFLOWS must fail loudly, not silently."""
    mod = _load_module()
    for name in mod.REQUIRED_CHECK_WORKFLOWS:
        assert (mod.WORKFLOWS / name).exists(), f"{name} declared but missing"


# --- clean shapes ------------------------------------------------------------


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


def test_bare_pull_request_key_is_clean(tmp_path):
    """`pull_request:` with no body is unfiltered — fires on every PR."""
    mod = _load_module()
    wf = _write(tmp_path, "name: Test\non:\n  pull_request:")
    assert mod.check(wf, _CONTEXTS) == []


def test_on_list_form_including_pull_request_is_clean(tmp_path):
    """`on: [push, pull_request]` carries no filters — unfiltered by construction."""
    mod = _load_module()
    wf = _write(tmp_path, "name: Test\non: [push, pull_request]")
    assert mod.check(wf, _CONTEXTS) == []


def test_complete_types_list_is_clean(tmp_path):
    mod = _load_module()
    wf = _write(
        tmp_path,
        """
        name: Test
        on:
          pull_request:
            types: [opened, synchronize, reopened]
        """,
    )
    assert mod.check(wf, _CONTEXTS) == []


# --- trigger deadlocks (must all be caught) ----------------------------------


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
    wf = _write(tmp_path, "name: Test\non:\n  pull_request:\n    paths: ['src/**']")
    assert len(mod.check(wf, _CONTEXTS)) == 1


def test_branches_ignore_main_is_flagged(tmp_path):
    """Not a path filter, same deadlock — a blocklist-only guard would miss this."""
    mod = _load_module()
    wf = _write(tmp_path, "name: Test\non:\n  pull_request:\n    branches-ignore: [main]")
    problems = mod.check(wf, _CONTEXTS)
    assert len(problems) == 1
    assert "branches-ignore" in problems[0]


def test_branches_not_matching_main_is_flagged(tmp_path):
    mod = _load_module()
    wf = _write(tmp_path, "name: Test\non:\n  pull_request:\n    branches: [develop]")
    problems = mod.check(wf, _CONTEXTS)
    assert len(problems) == 1
    assert "no pattern matches" in problems[0]


def test_branches_glob_matching_main_is_clean(tmp_path):
    """`branches: ['ma*']` does cover main — don't false-positive on globs."""
    mod = _load_module()
    wf = _write(tmp_path, "name: Test\non:\n  pull_request:\n    branches: ['ma*']")
    assert mod.check(wf, _CONTEXTS) == []


def test_types_omitting_synchronize_is_flagged(tmp_path):
    """`types:` REPLACES the defaults — new commits would stop re-checking."""
    mod = _load_module()
    wf = _write(tmp_path, "name: Test\non:\n  pull_request:\n    types: [opened]")
    problems = mod.check(wf, _CONTEXTS)
    assert len(problems) == 1
    assert "synchronize" in problems[0]


def test_missing_pull_request_trigger_is_flagged(tmp_path):
    """No PR trigger at all is the same deadlock, reached a different way."""
    mod = _load_module()
    wf = _write(tmp_path, "name: Test\non:\n  push:\n    branches: [main]")
    problems = mod.check(wf, _CONTEXTS)
    assert len(problems) == 1
    assert "no `pull_request:` trigger" in problems[0]


def test_on_scalar_form_without_pull_request_is_flagged(tmp_path):
    mod = _load_module()
    wf = _write(tmp_path, "name: Test\non: push")
    assert len(mod.check(wf, _CONTEXTS)) == 1


def test_on_parsed_as_yaml_boolean_is_handled(tmp_path):
    """YAML 1.1 makes `on:` the boolean True; the guard must not miss it."""
    import yaml

    mod = _load_module()
    wf = _write(tmp_path, "name: Test\non:\n  pull_request:\n    paths-ignore: ['**/*.md']")
    parsed = yaml.safe_load(wf.read_text(encoding="utf-8"))
    assert True in parsed, "precondition: PyYAML folds `on:` to the boolean True"
    assert len(mod.check(wf, _CONTEXTS)) == 1


# --- emission deadlocks (trigger is fine, context still never appears) --------


def test_renamed_job_is_flagged(tmp_path):
    """Trigger perfect, but nothing emits `lint` — PR waits on it forever."""
    mod = _load_module()
    path = tmp_path / "wf.yml"
    path.write_text(
        "name: Test\non:\n  pull_request:\njobs:\n  linting:\n    runs-on: ubuntu-latest\n",
        encoding="utf-8",
    )
    problems = mod.check(path, _CONTEXTS)
    assert len(problems) == 1
    assert "no job named `lint`" in problems[0]


def test_explicit_job_name_satisfies_the_context(tmp_path):
    """The check-run name comes from `name:` when present, not the job id."""
    mod = _load_module()
    path = tmp_path / "wf.yml"
    path.write_text(
        "name: Test\non:\n  pull_request:\njobs:\n  whatever:\n    name: lint\n    runs-on: ubuntu-latest\n",
        encoding="utf-8",
    )
    assert mod.check(path, _CONTEXTS) == []


def test_matrix_context_matches_on_base_name(tmp_path):
    """`test (domains, ...)` is a matrix expansion of the `test` job."""
    mod = _load_module()
    path = tmp_path / "wf.yml"
    path.write_text(
        "name: Test\non:\n  pull_request:\njobs:\n  test:\n    runs-on: ubuntu-latest\n",
        encoding="utf-8",
    )
    assert mod.check(path, ("test (domains, tests/unit/domains)",)) == []


def test_workflow_with_no_jobs_is_flagged(tmp_path):
    mod = _load_module()
    path = tmp_path / "wf.yml"
    path.write_text("name: Test\non:\n  pull_request:\n", encoding="utf-8")
    problems = mod.check(path, _CONTEXTS)
    assert len(problems) == 1
    assert "no `jobs:` block" in problems[0]
