"""Locks the multi-metric auto-promote gate in
``scripts/retrain_equities_taskflow.sh``.

Pre-2026-05-02 the gate classified on ``rank_ic`` ratio alone, letting
v9 candidates with ≥1.05 IC ratio promote despite IR (information ratio)
and hit_rate regressing materially vs the v7 baseline. The new gate
requires ALL THREE ratios to clear ≥ 0.95 with IC ratio ≥ 1.05 for
auto_promote; a single regression downgrades to ASK.
"""

from __future__ import annotations


def _classify(ic: float, ir: float, hit: float) -> str:
    """Mirror of the embedded Python in the shell script's decide stage.

    Kept in a Python helper so the gate's behavior can be unit-tested
    directly without spawning bash. If the shell snippet changes,
    update both sites — the shell's `python -c "..."` block and this
    helper. The forensic memo in `data/equities_v9_gate_forensic.md`
    documents the rationale.
    """
    if ic < 0.95:
        return "auto_reject"
    if ic >= 1.05 and ir >= 0.95 and hit >= 0.95:
        return "auto_promote"
    return "ask"


def test_strong_pass_promotes() -> None:
    # IC up 10%, IR ~unchanged, hit unchanged → auto_promote.
    assert _classify(ic=1.10, ir=1.00, hit=1.00) == "auto_promote"


def test_clear_regression_rejects() -> None:
    # IC down 10% → terminal auto_reject regardless of IR/hit.
    assert _classify(ic=0.90, ir=1.50, hit=1.50) == "auto_reject"


def test_v9_20260428_downgrades_to_ask() -> None:
    """Real numbers from ``models/equities_v9_20260428``: IC up 8.5% but
    IR down 17%, hit down 12%. Pre-fix this auto_promoted; new gate ASKs."""
    ic = 0.150893 / 0.139116
    ir = 0.8777 / 1.0559
    hit = 0.7919 / 0.8986
    assert _classify(ic, ir, hit) == "ask"


def test_v9_20260430_downgrades_to_ask() -> None:
    ic = 0.173213 / 0.139116
    ir = 0.9557 / 1.0559
    hit = 0.7551 / 0.8986
    assert _classify(ic, ir, hit) == "ask"


def test_v9_20260502_downgrades_to_ask() -> None:
    ic = 0.156667 / 0.139116
    ir = 0.9111 / 1.0559
    hit = 0.7500 / 0.8986
    assert _classify(ic, ir, hit) == "ask"


def test_marginal_ir_regression_just_passes() -> None:
    # IR ratio = 0.95 exactly — at the threshold, still auto_promote.
    assert _classify(ic=1.10, ir=0.95, hit=1.00) == "auto_promote"


def test_marginal_ir_regression_just_below_asks() -> None:
    # IR ratio = 0.949 — fractionally below threshold, downgrades.
    assert _classify(ic=1.10, ir=0.949, hit=1.00) == "ask"


def test_shell_snippet_contains_three_metric_gate() -> None:
    """Belt-and-suspenders: confirm the shell script still has the
    multi-metric snippet. If a future refactor reverts to single-metric
    accidentally, this test catches it before another v9-style auto-promote
    slips through."""
    from pathlib import Path

    repo = Path(__file__).resolve().parents[3]
    src = (repo / "scripts" / "retrain_equities_taskflow.sh").read_text()
    # Snippet substrings that would only exist with the multi-metric gate.
    assert "ir = float" in src
    assert "hit = float" in src
    assert "ic >= 1.05 and ir >= 0.95 and hit >= 0.95" in src
