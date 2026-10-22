"""Tests for ``scripts/check_subprocess_api_leaks.py``.

The guard flags ``subprocess`` calls that invoke ``claude`` without stripping
``ANTHROPIC_API_KEY`` from the child env — the regression that routes Claude
Code through the $0 paid API key instead of the operator's Max-plan session
(see ``memory/feedback_no_anthropic_api.md``). This suite covers the
claude-invocation detector, the safe-``env=`` classifier across every form used
in the repo, and the end-to-end CLI against the current tree.
"""

from __future__ import annotations

import importlib
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "check_subprocess_api_leaks.py"


def _load_module():
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))
    try:
        if "check_subprocess_api_leaks" in sys.modules:
            del sys.modules["check_subprocess_api_leaks"]
        return importlib.import_module("check_subprocess_api_leaks")
    finally:
        sys.path.pop(0)


def _scan(src: str) -> list[tuple[int, str]]:
    mod = _load_module()
    return mod._scan_source(textwrap.dedent(src))


# --- end-to-end -----------------------------------------------------------


# Runs the guard over the whole tree by design, so scoping it would weaken it;
# it gets its own budget instead of the global 60 s. Measured 2026-10-21 at
# -n 0 on the Mac: 3.7 s quiet, 15.7 s beside a concurrent pytest run. CI
# runners share gmk's 16 cores with the production fleet, so a run there is
# several times slower again: a sibling scan at 3.6 s quiet went past 60 s on
# #2623. 5x the loaded figure is ~80 s; 180 keeps the same margin as that one.
@pytest.mark.timeout(180)
def test_real_repo_exits_clean() -> None:
    """The guard exits 0 against the current tree (every claude call scrubs)."""
    result = subprocess.run(
        [sys.executable, str(_SCRIPT)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"guard failed on tree: stdout={result.stdout!r} stderr={result.stderr!r}"
    )


# --- violations the guard MUST catch --------------------------------------


def test_literal_claude_no_env_flagged() -> None:
    findings = _scan(
        """
        import subprocess
        def go(prompt):
            return subprocess.run(["claude", "--print"], input=prompt)
        """
    )
    assert len(findings) == 1


def test_inherited_env_dict_environ_flagged() -> None:
    """``env=dict(os.environ)`` keeps the key -> leak."""
    findings = _scan(
        """
        import os, subprocess
        def go(prompt):
            return subprocess.run(["claude", "-p"], env=dict(os.environ))
        """
    )
    assert len(findings) == 1


def test_resolved_bin_var_no_env_flagged() -> None:
    """A ``bin_path = resolve_claude_bin()`` command var is still detected."""
    findings = _scan(
        """
        import subprocess
        def go(prompt):
            bin_path = resolve_claude_bin()
            return subprocess.run([bin_path, "--print"], input=prompt)
        """
    )
    assert len(findings) == 1


def test_popen_env_os_environ_flagged() -> None:
    findings = _scan(
        """
        import os, subprocess
        def go():
            return subprocess.Popen(["claude", "-p"], env=os.environ)
        """
    )
    assert len(findings) == 1


# --- safe forms the guard MUST NOT flag -----------------------------------


def test_canonical_helper_is_safe() -> None:
    findings = _scan(
        """
        import subprocess
        from sibyl.learning.claude_print_invoker import claude_subprocess_env
        def go(prompt):
            return subprocess.run(
                ["claude", "--print"], input=prompt, env=claude_subprocess_env()
            )
        """
    )
    assert findings == []


def test_dict_comprehension_filter_is_safe() -> None:
    """The ``{k: v ... if k != 'ANTHROPIC_API_KEY'}`` idiom (explain_consumer)."""
    findings = _scan(
        """
        import os, subprocess
        def go(claude_bin, prompt):
            child_env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
            return subprocess.run([claude_bin, "-p", prompt], env=child_env)
        """
    )
    assert findings == []


def test_local_pop_loop_helper_is_safe() -> None:
    """A differently-named local helper that pops the key (daily_memory_sync)."""
    findings = _scan(
        """
        import os, subprocess
        def _claude_env():
            env = dict(os.environ)
            for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_API_KEY"):
                env.pop(k, None)
            return env
        def go(prompt):
            bin_path = _resolve_claude_bin()
            return subprocess.run([bin_path, "--print"], input=prompt, env=_claude_env())
        """
    )
    assert findings == []


def test_from_scratch_whitelist_dict_is_safe() -> None:
    """A minimal hand-built env dict that never sets an Anthropic key."""
    findings = _scan(
        """
        import os, subprocess
        def go(cmd):
            safe_env = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "")}
            return subprocess.Popen(["claude", "-p"], env=safe_env)
        """
    )
    assert findings == []


def test_dict_that_sets_the_key_is_flagged() -> None:
    """A from-scratch dict that *adds* the key still leaks it."""
    findings = _scan(
        """
        import subprocess
        def go(cmd, key):
            env = {"PATH": "/usr/bin", "ANTHROPIC_API_KEY": key}
            return subprocess.run(["claude", "-p"], env=env)
        """
    )
    assert len(findings) == 1


# --- non-claude / non-subprocess calls are ignored ------------------------


def test_non_claude_subprocess_ignored() -> None:
    findings = _scan(
        """
        import subprocess
        def go():
            return subprocess.run(["git", "status"])
        """
    )
    assert findings == []


def test_non_subprocess_run_ignored() -> None:
    """A ``run(...)`` method on some other object is not a subprocess call."""
    findings = _scan(
        """
        def go(runner):
            return runner.run(["claude", "-p"])
        """
    )
    assert findings == []
