"""Festina dormant-book detector — the silent '0 orders' alarm."""

from __future__ import annotations

import math

from sibyl.trading.festina.dormancy import (
    RunCandidacy,
    assess_dormancy,
    candidates_clearing_gate,
    execution_gap,
    run_ids_with_orders,
)


def _run(run_id: int, composites: list[float]) -> dict:
    return {
        "run_id": run_id,
        "scores": {f"T{i}": {"composite": c} for i, c in enumerate(composites)},
    }


# ── candidates_clearing_gate ─────────────────────────────────────────


def test_counts_names_clearing_gate_and_max():
    n, mx = candidates_clearing_gate({"A": {"composite": 0.4}, "B": {"composite": 0.1}}, 0.3)
    assert n == 1
    assert mx == 0.4


def test_empty_scores_zero_and_nan():
    n, mx = candidates_clearing_gate({}, 0.3)
    assert n == 0
    assert math.isnan(mx)


def test_ignores_nonfinite_and_missing_composites():
    scores = {
        "A": {"composite": float("nan")},
        "B": {"composite": None},
        "C": {},
        "D": {"composite": 0.5},
    }
    n, mx = candidates_clearing_gate(scores, 0.3)
    assert n == 1  # only D
    assert mx == 0.5


def test_string_and_bool_composites_ignored_no_crash():
    # A malformed JSONB row (string/bool composite) must not crash the monitor —
    # math.isfinite("0.5") would raise; the type guard prevents it.
    scores = {"A": {"composite": "0.5"}, "B": {"composite": True}, "C": {"composite": 0.4}}
    n, mx = candidates_clearing_gate(scores, 0.3)
    assert n == 1  # only C (the real float)
    assert mx == 0.4


def test_zero_composite_not_counted_at_zero_gate():
    # Mirrors the allocator: composite <= 0 is dropped even at min_conviction=0,
    # so a zero is NOT a candidate (the >= alone would wrongly count it).
    n, _ = candidates_clearing_gate({"A": {"composite": 0.0}, "B": {"composite": 0.1}}, 0.0)
    assert n == 1  # only B (>0)


# ── assess_dormancy ──────────────────────────────────────────────────


def test_dormant_when_window_runs_all_empty():
    # Two consecutive runs where nothing clears 0.3 → dormant (the bug we saw).
    runs = [_run(85, [0.2, 0.1, -0.3]), _run(84, [0.18, 0.0])]
    v = assess_dormancy(runs, min_conviction=0.3, window=2)
    assert v.is_dormant is True
    assert [r.n_candidates for r in v.runs] == [0, 0]


def test_not_dormant_when_recent_run_has_candidates():
    # Latest run revived (a name clears the gate) → not dormant, even if the
    # prior run was empty.
    runs = [_run(86, [0.45, 0.1]), _run(85, [0.2, 0.1])]
    v = assess_dormancy(runs, min_conviction=0.3, window=2)
    assert v.is_dormant is False
    assert v.runs[0].run_id == 86  # most-recent first
    assert v.runs[0].n_candidates == 1


def test_not_dormant_when_all_runs_have_candidates():
    runs = [_run(86, [0.5]), _run(85, [0.4])]
    assert assess_dormancy(runs, min_conviction=0.3, window=2).is_dormant is False


def test_full_window_guard_one_empty_run_does_not_alarm():
    # Only one run available; window=2 → not enough history to call it dormant.
    runs = [_run(86, [0.2, 0.1])]
    v = assess_dormancy(runs, min_conviction=0.3, window=2)
    assert v.is_dormant is False
    assert len(v.runs) == 1


def test_examines_most_recent_window_by_run_id():
    # Unordered input + an old empty run shouldn't matter; only the latest 2 count.
    runs = [_run(80, []), _run(86, [0.5]), _run(85, [0.4]), _run(83, [])]
    v = assess_dormancy(runs, min_conviction=0.3, window=2)
    assert [r.run_id for r in v.runs] == [86, 85]
    assert v.is_dormant is False


def test_min_conviction_threshold_respected():
    # A name at 0.25 clears a 0.20 gate but not a 0.30 gate.
    runs = [_run(86, [0.25]), _run(85, [0.25])]
    assert assess_dormancy(runs, min_conviction=0.20, window=2).is_dormant is False
    assert assess_dormancy(runs, min_conviction=0.30, window=2).is_dormant is True


def test_summary_line_shape():
    runs = [_run(85, [0.2]), _run(84, [0.18])]
    line = assess_dormancy(runs, min_conviction=0.3, window=2).summary_line()
    assert line.startswith("dormancy=DORMANT window=2 min_conviction=0.3 runs=[")
    assert "r85:0cand" in line and "r84:0cand" in line


# ── run_ids_with_orders + execution_gap ──────────────────────────────


def test_run_ids_with_orders_parses_skips_malformed_and_minus1():
    lines = [
        '{"run_id": 86, "ticker": "AAPL", "side": "BUY"}',
        '{"run_id": 86, "ticker": "MSFT"}',  # dup run_id, fine
        '{"run_id": -1, "ticker": "X"}',  # manual cleanup → skipped
        "not json",  # malformed → skipped
        "",  # blank → skipped
        '{"ticker": "no_run_id"}',  # missing run_id → skipped
    ]
    assert run_ids_with_orders(lines) == {86}


def test_execution_gap_true_when_nonempty_target_no_orders():
    runs = [RunCandidacy(86, 5, 0.4), RunCandidacy(85, 3, 0.35)]  # both non-empty
    assert execution_gap(runs, placed_run_ids=set()) is True  # nothing placed


def test_execution_gap_false_when_orders_placed():
    runs = [RunCandidacy(86, 5, 0.4), RunCandidacy(85, 3, 0.35)]
    assert execution_gap(runs, placed_run_ids={86}) is False  # 86 placed → no gap


def test_execution_gap_false_when_all_targets_empty():
    # Empty targets → that's gate-dormancy, not an execution gap (no target to place).
    runs = [RunCandidacy(86, 0, 0.2), RunCandidacy(85, 0, 0.18)]
    assert execution_gap(runs, placed_run_ids=set()) is False


def test_execution_gap_false_on_empty_runs():
    assert execution_gap([], placed_run_ids=set()) is False
