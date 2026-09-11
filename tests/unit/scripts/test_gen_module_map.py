"""Tests for the generated module map (G1): ``scripts/gen_module_map.py``.

A synthetic tree exercises every purpose-resolution branch and the unit
attribution; the drift test proves ``--check`` reds on a body change and
ignores stamp churn. A light live test asserts the committed
``docs/MODULE_MAP.md`` has the generated header (drift itself is enforced by
``just pre-push`` / CI, not duplicated here).
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "scripts" / "gen_module_map.py"


def _load():
    spec = importlib.util.spec_from_file_location("gen_module_map", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gmm = _load()


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    src = tmp_path / "src" / "sibyl"
    (src / "alpha").mkdir(parents=True)
    (src / "alpha" / "__init__.py").write_text(
        '"""Alpha does the first thing. Second sentence."""\n'
    )
    (src / "alpha" / "run.py").write_text("x = 1\n")
    (src / "beta").mkdir()
    (src / "beta" / "__init__.py").write_text("")
    (src / "beta" / "README.md").write_text(
        "# Beta\n\n> quote\n\nBeta is described by its README | pipe.\n"
    )
    (src / "gamma").mkdir()
    (src / "gamma" / "__init__.py").write_text("")
    (src / "gamma" / "small.py").write_text('"""Small module."""\n')
    (src / "gamma" / "big.py").write_text('"""Big module wins by size. More."""\n' + "# pad\n" * 50)
    (src / "delta").mkdir()
    (src / "delta" / "__init__.py").write_text("")
    (src / "cli").mkdir()
    (src / "cli" / "__init__.py").write_text('"""CLI."""\n')
    (src / "__init__.py").write_text("")
    (src / "build.py").write_text('"""Which git SHA did THIS process import?"""\n')
    sysd = tmp_path / "deploy" / "systemd"
    sysd.mkdir(parents=True)
    (sysd / "one.service").write_text(
        "[Service]\nExecStart=/opt/.venv/bin/python -m sibyl.alpha.run \\\n    --flag\n"
    )
    (sysd / "alphabet.service").write_text(
        "[Service]\nExecStart=/opt/.venv/bin/python -m sibyl.alphabet\n"
    )
    user = tmp_path / "deploy" / "systemd-user"
    user.mkdir()
    (user / "two.service").write_text(
        "[Service]\nExecStart=/home/s/sibyl/.venv/bin/sibyl run --paper\n"
    )
    (user / "three.service").write_text(
        "[Service]\nExecStart=/bin/bash /home/s/sibyl/src/sibyl/gamma/go.sh\n"
    )
    return tmp_path


def test_rows_purposes_counts_and_units(tree: Path):
    body = gmm.render_body(tree)
    assert "| `src/sibyl/alpha/` | Alpha does the first thing. | 2 | 1 — `one.service` |" in body
    assert "| `src/sibyl/beta/` | Beta is described by its README \\| pipe. | 1 | — |" in body
    assert (
        "| `src/sibyl/gamma/` | Big module wins by size. (from `big.py`) | 3 | 1 — `three.service (user)` |"
        in body
    )
    assert "| `src/sibyl/delta/` | (no docstring) | 1 | — |" in body
    assert "| `src/sibyl/cli/` | CLI. | 1 | 1 — `two.service (user)` |" in body
    assert "`build.py` — Which git SHA did THIS process import?" in body
    # `sibyl.alphabet` must not be attributed to `alpha` (word boundary).
    assert "alphabet.service" not in body.split("| `src/sibyl/alpha/`")[1].split("\n")[0]
    assert "5 packages" in body


def test_apply_then_check_is_green_and_stamp_churn_is_not_drift(tree: Path):
    assert gmm.cmd_apply(tree) == 0
    out = tree / "docs" / "MODULE_MAP.md"
    text = out.read_text()
    assert text.startswith(gmm.HEADER + "\n" + gmm.TITLE)
    assert "\nGenerated: " in text
    assert gmm.cmd_check(tree) == 0
    # Re-apply on an unchanged tree does not rewrite.
    before = out.read_text()
    assert gmm.cmd_apply(tree) == 0
    assert out.read_text() == before
    # A different stamp line is not drift.
    out.write_text(
        text.replace("Generated: ", "Generated: 1999-01-01T00:00:00Z at `deadbeef` was ")
    )
    assert gmm.cmd_check(tree) == 0


def test_check_reds_on_body_drift_and_on_missing_file(tree: Path, capsys):
    assert gmm.cmd_check(tree) == 1  # missing
    gmm.cmd_apply(tree)
    (tree / "src" / "sibyl" / "epsilon").mkdir()
    (tree / "src" / "sibyl" / "epsilon" / "__init__.py").write_text('"""New package."""\n')
    rc = gmm.cmd_check(tree)
    out = capsys.readouterr().out
    assert rc == 1
    assert "stale" in out and "epsilon" in out and "just module-map-fix" in out


def test_cli_entrypoint_and_check_exit_codes(tree: Path):
    res = subprocess.run(
        [sys.executable, str(_SCRIPT), "--root", str(tree), "--check"],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 1
    res = subprocess.run(
        [sys.executable, str(_SCRIPT), "--root", str(tree), "--apply"],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    res = subprocess.run(
        [sys.executable, str(_SCRIPT), "--root", str(tree), "--check"],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stdout
    res = subprocess.run(
        [sys.executable, str(_SCRIPT), "--root", str(tree)], capture_output=True, text=True
    )
    assert res.stdout.startswith(gmm.HEADER)


def test_live_module_map_is_generated_shape():
    path = _REPO / "docs" / "MODULE_MAP.md"
    assert path.is_file(), "docs/MODULE_MAP.md is missing — run `just module-map-fix`"
    text = path.read_text()
    assert text.startswith(gmm.HEADER)
    rows = [line for line in text.splitlines() if line.startswith("| `src/sibyl/")]
    assert len(rows) >= 30
