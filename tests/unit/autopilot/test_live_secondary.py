"""ADR-025 §4 live-secondary comparison logic (pure)."""

from __future__ import annotations

from sibyl.autopilot.live_secondary import (
    LiveSecondaryVerdict,
    brier,
    evaluate_live_secondary,
)


def _pairs(probs_outcomes: list[tuple[float, bool]]) -> list[tuple[float, bool]]:
    return probs_outcomes


def _perfect(n: int) -> list[tuple[float, bool]]:
    # alternating certain-correct predictions -> Brier 0
    return [(1.0, True) if i % 2 == 0 else (0.0, False) for i in range(n)]


def _coinflip(n: int) -> list[tuple[float, bool]]:
    # 0.5 on everything -> Brier 0.25 regardless of outcomes
    return [(0.5, i % 2 == 0) for i in range(n)]


class TestBrier:
    def test_empty_is_none(self):
        assert brier([]) is None

    def test_perfect_is_zero(self):
        assert brier(_perfect(10)) == 0.0

    def test_coinflip_is_quarter(self):
        assert brier(_coinflip(10)) == 0.25


class TestEvaluateLiveSecondary:
    def test_pass_when_candidate_better(self):
        v = evaluate_live_secondary(_perfect(100), _coinflip(100), n_target=100)
        assert v.verdict == "PASS"
        assert v.delta is not None and v.delta < 0
        assert v.n_compared == 100
        assert not v.provisional

    def test_pass_within_tolerance_boundary(self):
        # candidate exactly +tolerance worse -> still PASS (<=)
        cand = [(0.9, True)] * 100  # brier 0.01
        inc = _perfect(100)  # brier 0.00
        v = evaluate_live_secondary(cand, inc, n_target=100, tolerance=0.01)
        assert v.delta is not None and abs(v.delta - 0.01) < 1e-12
        assert v.verdict == "PASS"

    def test_regression_beyond_tolerance(self):
        cand = _coinflip(100)  # 0.25
        inc = _perfect(100)  # 0.00
        v = evaluate_live_secondary(cand, inc, n_target=100, tolerance=0.01)
        assert v.verdict == "REGRESSION"
        assert v.delta is not None and v.delta > 0.01

    def test_insufficient_n_below_target_is_provisional(self):
        v = evaluate_live_secondary(_perfect(40), _coinflip(200), n_target=100)
        assert v.verdict == "INSUFFICIENT_N"
        assert v.provisional
        # provisional metrics still reported
        assert v.candidate_brier == 0.0
        assert v.n_compared == 40
        assert "provisional" in v.reason

    def test_windows_trimmed_to_same_length(self):
        # candidate keeps its EARLIEST rows; incumbent keeps its LATEST rows
        cand = _perfect(50) + [(0.5, True)] * 50  # later rows worse
        inc = [(0.5, True)] * 50 + _perfect(50)  # earlier rows worse
        v = evaluate_live_secondary(cand, inc[:50], n_target=100)
        # incumbent has 50 rows -> window 50; candidate window = its FIRST 50 (perfect)
        assert v.n_compared == 50
        assert v.candidate_brier == 0.0
        # incumbent window = its LAST 50 of the passed 50 (all 0.5s) -> 0.25
        assert v.incumbent_brier == 0.25

    def test_empty_candidate(self):
        v = evaluate_live_secondary([], _coinflip(100), n_target=100)
        assert v.verdict == "INSUFFICIENT_N"
        assert v.n_compared == 0
        assert v.delta is None
        assert "candidate" in v.reason

    def test_empty_incumbent(self):
        v = evaluate_live_secondary(_perfect(100), [], n_target=100)
        assert v.verdict == "INSUFFICIENT_N"
        assert "incumbent" in v.reason

    def test_to_dict_round_trip(self):
        v = evaluate_live_secondary(_perfect(100), _coinflip(100), n_target=100)
        d = v.to_dict()
        assert d["verdict"] == "PASS"
        assert isinstance(d["delta"], float)
        assert LiveSecondaryVerdict(**d) == v
