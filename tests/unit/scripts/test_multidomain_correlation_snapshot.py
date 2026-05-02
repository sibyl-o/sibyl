"""Tests for scripts/multidomain_correlation_snapshot.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

# Path-load the script (scripts/ isn't a package).
_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "multidomain_correlation_snapshot.py"
_spec = importlib.util.spec_from_file_location("multidomain_correlation_snapshot", _SCRIPT)
assert _spec is not None and _spec.loader is not None
mod = importlib.util.module_from_spec(_spec)
sys.modules["multidomain_correlation_snapshot"] = mod
_spec.loader.exec_module(mod)


def _write_history(path: Path, weeks: list[tuple[str, int]]) -> None:
    """Write a walkforward-style history file. weeks = [(week, cumulative_pnl_cents)]."""
    path.parent.mkdir(parents=True, exist_ok=True)
    history = [
        {"week": w, "n_predictions": 100, "brier": 0.22, "realized_pnl_cents": pnl}
        for w, pnl in weeks
    ]
    path.write_text(json.dumps(history))


class TestPnLDeltas:
    def test_compute_per_week_deltas(self) -> None:
        history = {
            "nfl": [
                {"week": "W01", "realized_pnl_cents": 0},
                {"week": "W02", "realized_pnl_cents": 100},
                {"week": "W03", "realized_pnl_cents": 75},
                {"week": "W04", "realized_pnl_cents": 200},
            ]
        }
        deltas = mod._compute_weekly_pnl_deltas(history)
        assert deltas == {"nfl": {"W02": 100, "W03": -25, "W04": 125}}

    def test_single_week_returns_no_deltas(self) -> None:
        history = {"nfl": [{"week": "W01", "realized_pnl_cents": 50}]}
        assert mod._compute_weekly_pnl_deltas(history) == {}

    def test_missing_pnl_treated_as_zero(self) -> None:
        history = {"nfl": [{"week": "W01"}, {"week": "W02", "realized_pnl_cents": 50}]}
        deltas = mod._compute_weekly_pnl_deltas(history)
        assert deltas["nfl"]["W02"] == 50.0


class TestCorrelation:
    def test_perfect_positive(self) -> None:
        c = mod._correlation([1, 2, 3, 4], [10, 20, 30, 40])
        assert c is not None
        assert abs(c - 1.0) < 1e-9

    def test_perfect_negative(self) -> None:
        c = mod._correlation([1, 2, 3, 4], [40, 30, 20, 10])
        assert c is not None
        assert abs(c + 1.0) < 1e-9

    def test_uncorrelated(self) -> None:
        c = mod._correlation([1, -1, 1, -1], [1, 1, -1, -1])
        assert c is not None
        assert abs(c) < 1e-9

    def test_constant_returns_none(self) -> None:
        assert mod._correlation([1, 1, 1, 1], [1, 2, 3, 4]) is None
        assert mod._correlation([1, 2, 3], [5, 5, 5]) is None

    def test_too_few_points_returns_none(self) -> None:
        assert mod._correlation([1.0], [1.0]) is None


class TestSnapshot:
    def test_two_domain_correlation(self) -> None:
        deltas = {
            "nfl": {f"W{i:02d}": float(i) for i in range(8)},
            "nhl": {f"W{i:02d}": float(i * 2) for i in range(8)},
        }
        snap = mod.compute_snapshot(deltas, trailing_weeks=8)
        assert snap["domains"] == ["nfl", "nhl"]
        # Perfect linear relationship → correlation 1.0
        assert abs(snap["correlation_matrix"]["nfl"]["nhl"] - 1.0) < 1e-9
        assert snap["diversification_ratio"] is not None

    def test_anticorrelated_domains(self) -> None:
        deltas = {
            "nfl": {f"W{i:02d}": float(i) for i in range(8)},
            "nhl": {f"W{i:02d}": float(-i) for i in range(8)},
        }
        snap = mod.compute_snapshot(deltas, trailing_weeks=8)
        assert abs(snap["correlation_matrix"]["nfl"]["nhl"] + 1.0) < 1e-9
        # Perfect anticorrelation → portfolio sigma is exactly zero
        # (streams cancel) → diversification ratio is undefined (None,
        # the divide-by-zero guard). That's mathematically correct:
        # infinite diversification can't be represented as a finite
        # number.
        assert snap["diversification_ratio"] is None
        assert snap["portfolio_sigma_cents"] == 0.0

    def test_trailing_window_applied(self) -> None:
        deltas = {"nfl": {f"W{i:02d}": float(i) for i in range(20)}}
        snap = mod.compute_snapshot(deltas, trailing_weeks=5)
        # Only the last 5 weeks should appear
        assert snap["trailing_weeks"] == 5
        assert len(snap["weeks"]) == 5
        assert snap["weeks"][-1] == "W19"

    def test_single_domain_diagonal_correlation(self) -> None:
        deltas = {"nfl": {f"W{i:02d}": float(i) for i in range(5)}}
        snap = mod.compute_snapshot(deltas)
        assert snap["correlation_matrix"]["nfl"]["nfl"] == 1.0

    def test_no_overlapping_weeks(self) -> None:
        snap = mod.compute_snapshot({})
        assert "error" in snap


class TestMain:
    def test_no_walkforward_dir_returns_zero(self, tmp_path: Path) -> None:
        rc = mod.main(
            [
                "--walkforward-dir",
                str(tmp_path / "missing"),
                "--output-dir",
                str(tmp_path / "out"),
            ]
        )
        assert rc == 0

    def test_writes_correlation_file(self, tmp_path: Path) -> None:
        wf = tmp_path / "wf"
        out = tmp_path / "out"
        _write_history(wf / "nfl.json", [(f"W{i:02d}", i * 10) for i in range(5)])
        _write_history(wf / "nhl.json", [(f"W{i:02d}", i * 20) for i in range(5)])
        rc = mod.main(
            [
                "--walkforward-dir",
                str(wf),
                "--output-dir",
                str(out),
                "--week",
                "2026-W18",
            ]
        )
        assert rc == 0
        produced = list(out.glob("correlation_*.json"))
        assert len(produced) == 1
        snap = json.loads(produced[0].read_text())
        assert "nfl" in snap["domains"]
        assert "nhl" in snap["domains"]
