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


# ── ADR-021 P0c: overfitting gate fail-closed via require_overfitting_inputs ──


def _winning_pair() -> tuple[dict[str, float], dict[str, float]]:
    """Prod/cand that clears the canary gate (>=2 wins, no regression)."""
    prod = {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55}
    cand = {"ic": 0.12, "sharpe": 1.10, "hit_rate": 0.60}
    return prod, cand


def test_require_inputs_rejects_canary_winner_missing_dsr_inputs() -> None:
    """A candidate that beats production on the canary metrics but carries
    no DSR inputs must be REJECTED when fail-closed is requested."""
    prod, cand = _winning_pair()
    result = decide(prod, cand, _cfg(), require_overfitting_inputs=True)
    assert result.promote is False
    assert "overfitting" in result.reason
    assert "fail-closed" in result.reason


def test_require_inputs_off_promotes_canary_winner_missing_dsr_inputs() -> None:
    """Backwards compatible: without the flag, missing DSR inputs skip the
    sub-gate and the canary winner promotes."""
    prod, cand = _winning_pair()
    result = decide(prod, cand, _cfg(), require_overfitting_inputs=False)
    assert result.promote is True


def test_require_inputs_promotes_when_dsr_strong() -> None:
    """Fail-closed flag set, but the candidate supplies valid strong DSR
    inputs → promoted on merit."""
    prod, cand = _winning_pair()
    cand = {**cand, "n_observations": 252, "n_trials": 1}
    result = decide(prod, cand, _cfg(), require_overfitting_inputs=True)
    assert result.promote is True


def test_require_inputs_rejects_when_n_observations_zero() -> None:
    """Degenerate (no-data) backtest → n_observations 0 → fail-closed reject
    even though the canary metrics look like a win."""
    prod, cand = _winning_pair()
    cand = {**cand, "n_observations": 0, "n_trials": 1}
    result = decide(prod, cand, _cfg(), require_overfitting_inputs=True)
    assert result.promote is False
    assert "overfitting" in result.reason


# ── ADR-021 PR-C: the AND-gate (Layer 0 ∧ Layer 1 live confirmation) ─────────


from sibyl.autopilot.live_confirmation import (  # noqa: E402
    FAIL_DEGRADATION,
    PASS_NON_INFERIORITY,
    LiveConfirmation,
)


def _live_conf(passed: bool) -> LiveConfirmation:
    return LiveConfirmation(
        domain="equities",
        challenger_id="eq_v8",
        challenger_version=8,
        incumbent_id="equities_v7",
        incumbent_version=7,
        metric_kind="rank_ic",
        verdict=PASS_NON_INFERIORITY if passed else FAIL_DEGRADATION,
        stage="non_inferiority",
        passed=passed,
        pre_registered=True,
        n_matched=15,
        n_dropped_universe_mismatch=0,
        mismatch_frac=0.0,
        mean_delta=0.0,
        delta_ci_low=-0.005 if passed else -0.02,
        delta_ci_high=0.01,
        low_sample=False,
        min_n=12,
        superiority_n=26,
        reason="passed" if passed else "degrades",
    )


def test_live_conf_none_is_byte_identical_to_layer0() -> None:
    """Default (no live confirmation) == the pre-PR-C Layer-0 gate."""
    prod, cand = _winning_pair()
    base = decide(prod, cand, _cfg())
    withc = decide(prod, cand, _cfg(), live_confirmation=None)
    assert base.promote == withc.promote
    assert base.reason == withc.reason
    assert withc.live_confirmation is None


def test_advisory_mode_annotates_but_does_not_change_promote() -> None:
    """A canary winner + a FAILING live verdict: advisory leaves promote True."""
    prod, cand = _winning_pair()
    no_live = decide(prod, cand, _cfg())
    advisory = decide(
        prod, cand, _cfg(), live_confirmation=_live_conf(passed=False), live_gate_mode="advisory"
    )
    # Layer-0 outcome UNCHANGED vs today; Layer 1 only annotates + attaches.
    assert advisory.promote == no_live.promote is True
    assert advisory.live_confirmation is not None
    assert advisory.live_confirmation["passed"] is False
    assert "advisory" in advisory.reason


def test_mandatory_mode_can_flip_promote_to_false() -> None:
    """A canary winner + a FAILING live verdict: mandatory blocks the promotion."""
    prod, cand = _winning_pair()
    mandatory = decide(
        prod, cand, _cfg(), live_confirmation=_live_conf(passed=False), live_gate_mode="mandatory"
    )
    assert mandatory.promote is False
    assert "LIVE-GATE BLOCK" in mandatory.reason
    assert mandatory.live_confirmation is not None


def test_mandatory_mode_promotes_when_live_passes() -> None:
    prod, cand = _winning_pair()
    mandatory = decide(
        prod, cand, _cfg(), live_confirmation=_live_conf(passed=True), live_gate_mode="mandatory"
    )
    assert mandatory.promote is True
    assert "live-gate PASS" in mandatory.reason


def test_mandatory_mode_cannot_promote_a_layer0_reject() -> None:
    """Layer 0 already rejected → a passing live verdict can never promote."""
    prod = {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55}
    cand = {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55}  # no wins → reject
    result = decide(
        prod, cand, _cfg(), live_confirmation=_live_conf(passed=True), live_gate_mode="mandatory"
    )
    assert result.promote is False
    assert result.live_confirmation is not None
