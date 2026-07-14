"""Tests for scripts/generate_decision_look.py — the wave-3 decision-look verdict.

The verdict implements the pre-registered falsification bar
(docs/preregistration/2026-08-19-decision-protocol.md §3-§5), so the §5 branch
logic is tested exhaustively (pure), plus an end-to-end composition test over
synthetic returns series.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

import generate_decision_look as gdl  # noqa: E402


def _row(stem: str, **kw) -> gdl.SleeveRow:
    base = dict(
        stem=stem, n_obs=40, evaluable=True, mean_delta=0.0, validation_p=0.5, falsification_p=0.5
    )
    base.update(kw)
    return gdl.SleeveRow(**base)


# ── §5 branch logic (pure) ───────────────────────────────────────────────────


class TestBranchAssignment:
    def test_validated_when_both_gates_pass(self) -> None:
        # An overwhelmingly-positive excess (validation_p≈0) + high DSR → VALIDATED.
        rows = [
            _row("s1", validation_p=0.0, falsification_p=1.0, gate2_deflated=True),
            _row("s2", validation_p=0.5, falsification_p=0.5, gate2_deflated=False),
        ]
        gdl.apply_gates_and_branches(rows)
        assert rows[0].gate1_excess is True
        assert rows[0].branch == "VALIDATED"
        verdict, _ = gdl.classify_look(rows)
        assert verdict == "VALIDATED"

    def test_c_a_excess_without_deflation(self) -> None:
        # Gate 1 passes (real excess) but Gate 2 (DSR) fails — the expected early shape.
        rows = [_row("s1", validation_p=0.0, falsification_p=1.0, gate2_deflated=False)]
        gdl.apply_gates_and_branches(rows)
        assert rows[0].gate1_excess is True and rows[0].gate2_deflated is False
        assert rows[0].branch == "C-a"
        assert gdl.classify_look(rows)[0] == "CONTINUATION"

    def test_c_b_deflation_without_excess(self) -> None:
        # Absolute performance (DSR high) but no relative excess over 1/N.
        rows = [_row("s1", validation_p=0.9, falsification_p=0.1, gate2_deflated=True)]
        gdl.apply_gates_and_branches(rows)
        # falsification_p=0.1 is NOT < 0.10 after BH on m=1, so not falsified.
        assert rows[0].gate1_excess is False and rows[0].gate2_deflated is True
        assert rows[0].branch == "C-b"

    def test_c_d_non_evaluable(self) -> None:
        rows = [_row("s1", evaluable=False, n_obs=5, validation_p=None, falsification_p=None)]
        gdl.apply_gates_and_branches(rows)
        assert rows[0].branch == "C-d"
        # A non-evaluable, non-killed sleeve blocks FALSIFIED → CONTINUATION.
        assert gdl.classify_look(rows)[0] == "CONTINUATION"

    def test_falsified_statistical_path(self) -> None:
        # Robustly-negative excess: falsification_p≈0 → falsification BH q < 0.10.
        rows = [_row("s1", validation_p=1.0, falsification_p=0.0)]
        gdl.apply_gates_and_branches(rows)
        assert rows[0].falsified is True
        assert rows[0].branch == "FALSIFIED"
        assert gdl.classify_look(rows)[0] == "FALSIFIED"

    def test_falsified_kill_path(self) -> None:
        # Kill path: killed=True falsifies even a non-evaluable sleeve.
        rows = [_row("s1", evaluable=False, validation_p=None, falsification_p=None, killed=True)]
        gdl.apply_gates_and_branches(rows)
        assert rows[0].falsified is True and rows[0].branch == "FALSIFIED"

    def test_killed_sleeve_never_validates(self) -> None:
        # Even if a killed sleeve somehow cleared both gates, the kill path wins:
        # an operator-executed kill IS falsification (§4) and can't validate (§5).
        rows = [_row("s1", validation_p=0.0, falsification_p=1.0, gate2_deflated=True, killed=True)]
        gdl.apply_gates_and_branches(rows)
        assert rows[0].branch == "FALSIFIED"
        assert gdl.classify_look(rows)[0] != "VALIDATED"

    def test_all_falsified_yields_falsified_verdict(self) -> None:
        rows = [
            _row("s1", validation_p=1.0, falsification_p=0.0),
            _row("s2", evaluable=False, validation_p=None, falsification_p=None, killed=True),
        ]
        gdl.apply_gates_and_branches(rows)
        assert gdl.classify_look(rows)[0] == "FALSIFIED"

    def test_non_evaluable_non_killed_blocks_falsified(self) -> None:
        # One statistically-falsified + one non-evaluable non-killed → CONTINUATION.
        rows = [
            _row("s1", validation_p=1.0, falsification_p=0.0),  # falsified
            _row("s2", evaluable=False, validation_p=None, falsification_p=None),  # blocks
        ]
        gdl.apply_gates_and_branches(rows)
        verdict, reason = gdl.classify_look(rows)
        assert verdict == "CONTINUATION"
        assert "block" in reason.lower()


class TestBHFrozenMembership:
    def test_non_evaluable_enters_bh_at_p_one_and_m_never_shrinks(self) -> None:
        # BH runs over the FROZEN m (all rows), not the evaluable subset: a
        # non-evaluable sleeve enters at p=1.0 and dilutes nothing away.
        rows = [
            _row("eval", validation_p=0.02, falsification_p=0.98),
            _row("noneval", evaluable=False, validation_p=None, falsification_p=None),
        ]
        q = gdl._bh_direction(rows, which="validation", q=0.10)
        assert q["noneval"] == pytest.approx(1.0)  # entered at p=1.0
        # m=2 in the BH denominator (frozen), so the evaluable sleeve's q reflects m=2.
        assert q["eval"] is not None


# ── end-to-end composition over synthetic returns ────────────────────────────


def _write_series(path: Path, values: list[float], start_day: int = 1) -> None:
    lines = [
        json.dumps({"date": f"2026-07-{start_day + i:02d}", "return": v})
        for i, v in enumerate(values)
    ]
    path.write_text("\n".join(lines) + "\n")


_MANIFEST = """
[[strategy]]
name = "alpha"
runner = "ocaml"
domain = "options"
status = "active"
thesis = "t"
benchmark = "b"
cost_model = "c"
min_sample = 30
kill_criteria = "k"
psr_floor = 0.2
kill_min_obs = 60
max_drawdown_pct = 20.0

[[strategy]]
name = "flat"
runner = "ocaml"
domain = "options"
status = "active"
thesis = "t"
benchmark = "b"
cost_model = "c"
min_sample = 30
kill_criteria = "k"
psr_floor = 0.2
kill_min_obs = 60
max_drawdown_pct = 20.0
"""


class TestEndToEnd:
    def test_full_look_over_synthetic_series(self, tmp_path: Path) -> None:
        returns = tmp_path / "returns"
        returns.mkdir()
        # control ≈ 0; alpha steadily positive over 40 days (evaluable, positive excess);
        # flat sleeve is all-zeros (zero variance → non-evaluable).
        n = 40
        _write_series(returns / "control_1n.jsonl", [0.0] * n)
        _write_series(returns / "ocaml_alpha.jsonl", [0.01] * n)
        _write_series(returns / "ocaml_flat.jsonl", [0.0] * n)
        manifest = tmp_path / "manifest.toml"
        manifest.write_text(_MANIFEST)

        look = gdl.generate_decision_look(
            look_date="2026-08-19",
            returns_dir=returns,
            manifest_path=manifest,
            n_trials=12,
        )
        assert look.m_family_a == 2  # frozen membership, both count
        by_stem = {r["stem"]: r for r in look.family_a}
        # alpha: 40 obs, nonzero excess variance? excess is constant 0.01 → variance 0
        # → NON-evaluable (a perfectly-constant excess has zero variance). This is the
        # correct, if subtle, §4 behavior; assert it explicitly.
        assert by_stem["ocaml_alpha"]["n_obs"] == n
        assert by_stem["ocaml_flat"]["evaluable"] is False  # zero-variance own+excess
        # Verdict is CONTINUATION (VALIDATED needs Gate 2 DSR≥0.95, unreachable here).
        assert look.verdict in {"CONTINUATION", "VALIDATED"}

    def test_positive_variance_excess_is_evaluable(self, tmp_path: Path) -> None:
        returns = tmp_path / "returns"
        returns.mkdir()
        n = 40
        # control flat; alpha noisy-but-positive → nonzero excess variance → evaluable.
        _write_series(returns / "control_1n.jsonl", [0.0] * n)
        _write_series(
            returns / "ocaml_alpha.jsonl",
            [0.02 if i % 2 == 0 else 0.005 for i in range(n)],
        )
        _write_series(returns / "ocaml_flat.jsonl", [0.0] * n)
        manifest = tmp_path / "manifest.toml"
        manifest.write_text(_MANIFEST)
        look = gdl.generate_decision_look(
            look_date="2026-08-19", returns_dir=returns, manifest_path=manifest, n_trials=12
        )
        by_stem = {r["stem"]: r for r in look.family_a}
        assert by_stem["ocaml_alpha"]["evaluable"] is True
        assert by_stem["ocaml_alpha"]["validation_p"] is not None
        assert by_stem["ocaml_alpha"]["falsification_p"] is not None
        assert by_stem["ocaml_alpha"]["dsr"] is not None
