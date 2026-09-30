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
    # RSI S3a-2a: weather's single-look actuator and its Layer-0 snapshot. The actuator
    # reads its own store (look1_decisions), never the archive; the store module owns the
    # one sanctioned archive write.
    SRC / "autopilot" / "single_look_canary.py",
    SRC / "autopilot" / "weather_layer0.py",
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


# ── RSI S3a: the look-1 decision store, contained both ways ─────────────────────────
#
# The actuator reads its own store (``live_gate_decisions``, migration 072), never this
# archive. The store module writes the archive copy through ONE sanctioned import, and
# research code never touches the store.

STORE_MODULE = SRC / "autopilot" / "look1_decisions.py"


def _code_strings(path: Path) -> list[str]:
    """Every string constant in ``path`` that is not a docstring."""
    tree = ast.parse(path.read_text())
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                docstrings.add(id(body[0].value))
    return [
        n.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docstrings
    ]


def test_research_code_never_touches_the_decision_store():
    offenders = [
        str(p.relative_to(SRC))
        for p in (SRC / "research").rglob("*.py")
        if any(n in p.read_text() for n in ("live_gate_decisions", "look1_decisions"))
    ]
    assert offenders == []


def test_only_the_store_module_writes_the_decision_store():
    # Parse only the files that mention the table at all: a string constant naming it
    # must appear in the file's text, and AST-parsing every source file took ~11 s alone
    # and ran past the 60 s pytest-timeout under load.
    writers = sorted(
        str(p.relative_to(SRC))
        for p in SRC.rglob("*.py")
        if "live_gate_decisions" in p.read_text()
        for s in _code_strings(p)
        if "live_gate_decisions" in s
        and any(verb in s.upper() for verb in ("INSERT", "UPDATE", "DELETE"))
    )
    assert set(writers) == {"autopilot/look1_decisions.py"}, writers


def test_the_store_module_reaches_the_archive_only_through_its_one_sanctioned_write():
    """An AST allow-list, since a string check cannot tell a write from a read: exactly one
    import from ``sibyl.research.verdicts``, of ``insert_verdict_on``, and no SQL naming
    the archive table."""
    tree = ast.parse(STORE_MODULE.read_text())
    imported = [
        (node.module, alias.name)
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module and "verdicts" in node.module
        for alias in node.names
    ]
    assert imported == [("sibyl.research.verdicts", "insert_verdict_on")], imported
    assert not [n for n in ast.walk(tree) if isinstance(n, ast.Import)
                and any("verdicts" in a.name for a in n.names)]  # fmt: skip
    assert [s for s in _code_strings(STORE_MODULE) if "research_verdicts" in s] == []
