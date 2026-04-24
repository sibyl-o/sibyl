"""Tests for the pure promotion-gate decision function."""

from __future__ import annotations

from sibyl.autopilot.promotion_gate import PromotionDecision, decide
from sibyl.autopilot.retrain_loop import AutopilotConfig


def _cfg(threshold: float = 0.05) -> AutopilotConfig:
    return AutopilotConfig(min_improvement_pct=threshold)


def test_candidate_wins_on_two_metrics_is_promoted() -> None:
    prod = {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55}
    # +6% on IC, +6% on sharpe, flat on hit_rate → 2 wins.
    cand = {"ic": 0.106, "sharpe": 1.06, "hit_rate": 0.55}
    result = decide(prod, cand, _cfg())
    assert isinstance(result, PromotionDecision)
    assert result.promote is True
    assert "PROMOTE" in result.reason
    assert "ic" in result.per_metric_deltas
    assert "sharpe" in result.per_metric_deltas


def test_candidate_wins_on_only_one_metric_is_rejected() -> None:
    prod = {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55}
    # +10% IC, flat sharpe, flat hit_rate → 1 win, no losses.
    cand = {"ic": 0.11, "sharpe": 1.0, "hit_rate": 0.55}
    result = decide(prod, cand, _cfg())
    assert result.promote is False
    assert "only beats" in result.reason


def test_candidate_regresses_beyond_2x_threshold_is_rejected() -> None:
    # threshold = 0.05 → regression limit = 0.10 (10%). Loss of 12% on
    # sharpe must hard-block even if the candidate wins on ic + hit_rate.
    prod = {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55}
    cand = {"ic": 0.12, "sharpe": 0.87, "hit_rate": 0.60}
    result = decide(prod, cand, _cfg())
    assert result.promote is False
    assert "regressed" in result.reason
    assert "sharpe" in result.reason


def test_missing_metric_is_treated_as_tie() -> None:
    prod = {"ic": 0.10, "sharpe": 1.0}
    # Candidate missing sharpe; +10% IC, +10% hit_rate, sharpe not compared.
    cand = {"ic": 0.11, "hit_rate": 0.60}
    result = decide(prod, cand, _cfg())
    # IC wins (+10%). hit_rate has no prod side → tie.
    # Only 1 win, so rejected. But no regression either.
    assert result.promote is False
    assert "sharpe" not in result.per_metric_deltas


def test_zero_production_metric_treats_positive_candidate_as_win() -> None:
    prod = {"ic": 0.0, "sharpe": 0.0, "hit_rate": 0.5}
    cand = {"ic": 0.05, "sharpe": 0.1, "hit_rate": 0.55}
    result = decide(prod, cand, _cfg())
    # IC, sharpe, and hit_rate all improved; at least 2 wins → promote.
    assert result.promote is True


def test_no_overlapping_metrics_returns_rejection() -> None:
    prod: dict[str, float] = {}
    cand = {"ic": 0.15}
    result = decide(prod, cand, _cfg())
    # Missing on prod side for every metric → all ties → reject.
    assert result.promote is False
    assert "no overlapping" in result.reason or "only beats" in result.reason


def test_per_metric_deltas_structure() -> None:
    prod = {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55}
    cand = {"ic": 0.11, "sharpe": 1.05, "hit_rate": 0.55}
    result = decide(prod, cand, _cfg())
    # All three metrics overlapped → three deltas.
    assert set(result.per_metric_deltas.keys()) == {"ic", "sharpe", "hit_rate"}
    assert all(isinstance(v, float) for v in result.per_metric_deltas.values())


def test_custom_threshold_changes_gate_behavior() -> None:
    prod = {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55}
    # +3% improvement on ic + sharpe. Default 5% threshold → no wins.
    cand = {"ic": 0.103, "sharpe": 1.03, "hit_rate": 0.55}
    strict = decide(prod, cand, _cfg(threshold=0.05))
    assert strict.promote is False

    # Loose 2% threshold → now both wins qualify → promote.
    loose = decide(prod, cand, _cfg(threshold=0.02))
    assert loose.promote is True


def test_dry_run_flag_does_not_affect_decision() -> None:
    # decide() is pure — dry_run is handled upstream. Verify the same
    # prod/cand returns identical outcomes regardless of dry_run.
    prod = {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55}
    cand = {"ic": 0.11, "sharpe": 1.06, "hit_rate": 0.55}

    live = AutopilotConfig(min_improvement_pct=0.05, dry_run=False)
    dry = AutopilotConfig(min_improvement_pct=0.05, dry_run=True)
    r_live = decide(prod, cand, live)
    r_dry = decide(prod, cand, dry)
    assert r_live.promote == r_dry.promote
    assert r_live.reason == r_dry.reason
    assert r_live.per_metric_deltas == r_dry.per_metric_deltas


def test_none_inputs_are_tolerated() -> None:
    result = decide(None, None, _cfg())
    assert result.promote is False
    assert result.per_metric_deltas == {}
