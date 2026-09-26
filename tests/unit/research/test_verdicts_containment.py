"""tests/unit/research/test_verdicts_containment.py — a TRIPWIRE, not a boundary.

Real containment is at the database: ``research_verdicts`` lives in its own
schema and the promotion-gate and DSR roles hold no ``SELECT`` on it (spec §6.1).
This test catches ACCIDENTAL Python coupling only. It cannot see raw SQL
strings, ``importlib``, a materialised view, a portal endpoint, or an operator
reading a number off a dashboard and typing it into a manual override.

**Do not read a green result here as "the store is contained."**

Why it matters that it never reaches a gate: measured against the repo's own
``deflated_sharpe_ratio`` at ``sample_sharpe=2.0, n_observations=60``, DSR is
0.001138 at n_trials=100 (reject) but 1.000000 at n_trials=1 — and
``overfitting_gate.py:427`` sets ``hard_gating = n_trials is not None and
n_trials > 1``, so a singleton regime cell would score a perfect DSR *and* skip
overfitting gating entirely.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[3] / "src" / "sibyl"

GATE_PATHS = [
    SRC / "autopilot" / "sports_promotion.py",
    SRC / "autopilot" / "live_secondary.py",
    SRC / "autopilot" / "live_confirmation.py",
    SRC / "autopilot" / "overfitting_gate.py",
    SRC / "research" / "strategy_trials.py",
    # The weather gates: the live verdict (RSI S2') and the promotion gate (RSI PR-3b).
    # tournament.py stays out: it WRITES via record_verdict, which the spec allows, and a
    # string tripwire cannot tell a write from a read.
    SRC / "research" / "weather_live_gate.py",
    SRC / "research" / "weather_paired_gate.py",
]

FORBIDDEN = ("sibyl.research.verdicts", "research_verdicts")


@pytest.mark.parametrize("path", GATE_PATHS, ids=lambda p: p.name)
def test_gate_path_does_not_reference_the_archive(path: Path):
    if not path.exists():
        pytest.skip(f"{path.name} not present")
    text = path.read_text()
    for needle in FORBIDDEN:
        assert needle not in text, (
            f"{path.name} references {needle!r}. The verdict archive must never "
            f"reach a promotion gate or the DSR deflator: regime-conditional "
            f"trial counts score DSR 1.000000 at n_trials=1 and disarm PBO "
            f"hard-gating entirely (overfitting_gate.py:427)."
        )


def test_verdicts_module_imports_no_gate_module():
    """The reverse direction: the archive must not pull a gate into its own graph."""
    tree = ast.parse((SRC / "research" / "verdicts.py").read_text())
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
        elif isinstance(node, ast.Import):
            imported.extend(a.name for a in node.names)
    assert not [m for m in imported if "autopilot" in m], imported


def test_the_gate_paths_actually_exist():
    """Guard the guard: a renamed gate module would make every check above vacuous.

    A parametrised test that skips every case reports green. This asserts the
    tripwire is watching something real.
    """
    present = [p for p in GATE_PATHS if p.exists()]
    # EVERY listed gate must exist: with a floor below the list (it was >= 4 of 7), a
    # listed gate could be renamed or deleted and drop out of the tripwire on a green run.
    assert len(present) == len(GATE_PATHS), (
        f"only {len(present)} of {len(GATE_PATHS)} gate paths found"
    )
