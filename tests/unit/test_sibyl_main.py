"""Smoke test: ``python -m sibyl`` is invocable.

FEST-1 fix — the dashboard's ``_read_festina_weights_cached`` calls
``sys.executable -m sibyl festina weights`` as a subprocess.  Without
``src/sibyl/__main__.py`` that exits non-zero and ``configured_weights``
is always empty.  These tests guard against the module being removed.
"""

from __future__ import annotations

import importlib
import subprocess
import sys


def test_sibyl_main_importable() -> None:
    """``sibyl.__main__`` must be importable without errors."""
    mod = importlib.import_module("sibyl.__main__")
    # The module must expose an ``app`` attribute (the Typer CLI).
    assert hasattr(mod, "app"), "sibyl.__main__ must export 'app'"


def test_python_m_sibyl_help_exits_zero() -> None:
    """``python -m sibyl --help`` must exit 0.

    This is the exact invocation pattern used by the dashboard's
    ``_read_festina_weights_cached`` subprocess call.
    """
    result = subprocess.run(
        [sys.executable, "-m", "sibyl", "--help"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, (
        f"python -m sibyl --help exited {result.returncode}.\n"
        f"stdout: {result.stdout[:500]}\nstderr: {result.stderr[:500]}"
    )
    assert "Usage" in result.stdout, "Expected 'Usage' in --help output"


def test_python_m_sibyl_festina_weights_help_exits_zero() -> None:
    """``python -m sibyl festina weights --help`` must exit 0.

    This is the sub-command the dashboard subprocess actually calls.
    """
    result = subprocess.run(
        [sys.executable, "-m", "sibyl", "festina", "weights", "--help"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, (
        f"python -m sibyl festina weights --help exited {result.returncode}.\n"
        f"stdout: {result.stdout[:500]}\nstderr: {result.stderr[:500]}"
    )
    assert "Usage" in result.stdout
