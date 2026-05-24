"""Tests for ``sibyl.trading.festina.long_horizon_override``."""

from __future__ import annotations

import pytest

from sibyl.domains.equities.horizon_alignment import (
    AlignmentState,
    HorizonAlignment,
)
from sibyl.domains.equities.lead_time_signal import LeadTimeFeatures
from sibyl.trading.festina.long_horizon_override import (
    DEFAULT_LEAD_TIME_QUALIFIER_WEEKS,
    apply_override,
)


def _mu_pattern_alignment() -> HorizonAlignment:
    """The exact MU shape: 1w weak, 52w strong, monotonically increasing."""
    return HorizonAlignment(
        state=AlignmentState.LEAD_TIME_LONG,
        mean_rank=0.55,
        monotonic_score=0.95,
        disagreement=0.25,
        per_horizon_ranks={5: 0.30, 252: 0.85},
    )


def _fade_pattern_alignment() -> HorizonAlignment:
    return HorizonAlignment(
        state=AlignmentState.MOMENTUM_FADE,
        mean_rank=0.35,
        monotonic_score=-0.95,
        disagreement=0.25,
        per_horizon_ranks={5: 0.85, 252: 0.30},
    )


def _strong_lead_time() -> LeadTimeFeatures:
    return LeadTimeFeatures(
        llm_lead_time_weeks=52.0,
        llm_lead_time_x_capex_ratio=29.0,
        source="llm",
    )


def _short_lead_time() -> LeadTimeFeatures:
    return LeadTimeFeatures(
        llm_lead_time_weeks=8.0,
        llm_lead_time_x_capex_ratio=4.0,
        source="llm",
    )


def _nan_lead_time() -> LeadTimeFeatures:
    return LeadTimeFeatures(
        llm_lead_time_weeks=float("nan"),
        llm_lead_time_x_capex_ratio=float("nan"),
        source="none",
    )


# ------------------------------------------------------------ off-by-default


def test_zero_weight_is_no_op_regardless_of_inputs():
    """alignment_weight=0.0 → never overrides."""
    out = apply_override(
        "EXIT",
        alignment=_mu_pattern_alignment(),
        lead_time=_strong_lead_time(),
        alignment_weight=0.0,
    )
    assert out.verdict == "EXIT"
    assert not out.overridden
    assert out.reason == ""


def test_negative_weight_is_no_op():
    out = apply_override(
        "EXIT",
        alignment=_mu_pattern_alignment(),
        lead_time=_strong_lead_time(),
        alignment_weight=-1.0,
    )
    assert out.verdict == "EXIT"
    assert not out.overridden


def test_no_alignment_is_no_op():
    out = apply_override("EXIT", alignment=None, alignment_weight=1.0)
    assert out.verdict == "EXIT"
    assert not out.overridden


# ------------------------------------------------------------ lead-time-long promotion


def test_mu_pattern_promotes_exit_to_trim():
    out = apply_override(
        "EXIT",
        alignment=_mu_pattern_alignment(),
        lead_time=_strong_lead_time(),
        alignment_weight=1.0,
    )
    assert out.verdict == "TRIM"
    assert out.overridden
    assert "lead_time_long" in out.reason
    assert "EXIT -> TRIM" in out.reason


def test_mu_pattern_promotes_trim_to_watch():
    out = apply_override(
        "TRIM",
        alignment=_mu_pattern_alignment(),
        lead_time=_strong_lead_time(),
        alignment_weight=1.0,
    )
    assert out.verdict == "WATCH"


def test_mu_pattern_promotes_watch_to_hold():
    out = apply_override(
        "WATCH",
        alignment=_mu_pattern_alignment(),
        lead_time=_strong_lead_time(),
        alignment_weight=1.0,
    )
    assert out.verdict == "HOLD"


def test_mu_pattern_hold_stays_hold():
    """Already at best tier — no further promotion."""
    out = apply_override(
        "HOLD",
        alignment=_mu_pattern_alignment(),
        lead_time=_strong_lead_time(),
        alignment_weight=1.0,
    )
    assert out.verdict == "HOLD"
    assert not out.overridden


def test_mu_pattern_with_short_lead_time_no_override():
    """LEAD_TIME_LONG state but lead-time is only 8 weeks — below qualifier."""
    out = apply_override(
        "EXIT",
        alignment=_mu_pattern_alignment(),
        lead_time=_short_lead_time(),
        alignment_weight=1.0,
    )
    assert out.verdict == "EXIT"
    assert not out.overridden


def test_mu_pattern_with_nan_lead_time_no_override():
    out = apply_override(
        "EXIT",
        alignment=_mu_pattern_alignment(),
        lead_time=_nan_lead_time(),
        alignment_weight=1.0,
    )
    assert out.verdict == "EXIT"
    assert not out.overridden


def test_mu_pattern_with_no_lead_time_no_override():
    out = apply_override(
        "EXIT", alignment=_mu_pattern_alignment(), lead_time=None, alignment_weight=1.0
    )
    assert out.verdict == "EXIT"
    assert not out.overridden


def test_lead_time_qualifier_threshold_inclusive_at_default():
    """Default qualifier is 26 weeks; 26 should qualify, 25 should not."""
    lt_just_qualifies = LeadTimeFeatures(
        llm_lead_time_weeks=DEFAULT_LEAD_TIME_QUALIFIER_WEEKS,
        llm_lead_time_x_capex_ratio=10.0,
        source="llm",
    )
    out = apply_override(
        "EXIT",
        alignment=_mu_pattern_alignment(),
        lead_time=lt_just_qualifies,
        alignment_weight=1.0,
    )
    assert out.overridden
    assert out.verdict == "TRIM"

    lt_just_below = LeadTimeFeatures(
        llm_lead_time_weeks=DEFAULT_LEAD_TIME_QUALIFIER_WEEKS - 1.0,
        llm_lead_time_x_capex_ratio=10.0,
        source="llm",
    )
    out2 = apply_override(
        "EXIT",
        alignment=_mu_pattern_alignment(),
        lead_time=lt_just_below,
        alignment_weight=1.0,
    )
    assert not out2.overridden


def test_custom_qualifier_threshold():
    """Operator passes custom threshold (e.g. 13 weeks for higher sensitivity)."""
    lt_short = LeadTimeFeatures(
        llm_lead_time_weeks=13.0,
        llm_lead_time_x_capex_ratio=5.0,
        source="llm",
    )
    out = apply_override(
        "EXIT",
        alignment=_mu_pattern_alignment(),
        lead_time=lt_short,
        alignment_weight=1.0,
        lead_time_qualifier_weeks=13.0,
    )
    assert out.overridden
    assert out.verdict == "TRIM"


# ------------------------------------------------------------ momentum-fade demotion


def test_fade_pattern_demotes_hold_to_watch():
    out = apply_override(
        "HOLD",
        alignment=_fade_pattern_alignment(),
        alignment_weight=1.0,
    )
    assert out.verdict == "WATCH"
    assert out.overridden
    assert "momentum_fade" in out.reason
    assert "HOLD -> WATCH" in out.reason


def test_fade_pattern_demotes_watch_to_trim():
    out = apply_override(
        "WATCH",
        alignment=_fade_pattern_alignment(),
        alignment_weight=1.0,
    )
    assert out.verdict == "TRIM"


def test_fade_pattern_demotes_trim_to_exit():
    out = apply_override(
        "TRIM",
        alignment=_fade_pattern_alignment(),
        alignment_weight=1.0,
    )
    assert out.verdict == "EXIT"


def test_fade_pattern_exit_stays_exit():
    out = apply_override(
        "EXIT",
        alignment=_fade_pattern_alignment(),
        alignment_weight=1.0,
    )
    assert out.verdict == "EXIT"
    assert not out.overridden


def test_fade_pattern_above_mean_rank_threshold_no_override():
    """MOMENTUM_FADE state but mean_rank=0.45 — above the 0.4 demote threshold."""
    alignment = HorizonAlignment(
        state=AlignmentState.MOMENTUM_FADE,
        mean_rank=0.45,
        monotonic_score=-0.9,
        disagreement=0.2,
        per_horizon_ranks={5: 0.65, 252: 0.30},
    )
    out = apply_override("HOLD", alignment=alignment, alignment_weight=1.0)
    assert out.verdict == "HOLD"
    assert not out.overridden


# ------------------------------------------------------------ other states


def test_aligned_long_does_not_override():
    """When all horizons agree (BUY everywhere), no override needed — verdict_from_score
    already saw the strong composite."""
    alignment = HorizonAlignment(
        state=AlignmentState.ALIGNED_LONG,
        mean_rank=0.85,
        monotonic_score=0.5,
        disagreement=0.05,
        per_horizon_ranks={5: 0.85, 252: 0.85},
    )
    out = apply_override(
        "HOLD",
        alignment=alignment,
        lead_time=_strong_lead_time(),
        alignment_weight=1.0,
    )
    assert out.verdict == "HOLD"
    assert not out.overridden


def test_mixed_does_not_override():
    alignment = HorizonAlignment(
        state=AlignmentState.MIXED,
        mean_rank=0.50,
        monotonic_score=0.0,
        disagreement=0.10,
        per_horizon_ranks={5: 0.50, 252: 0.50},
    )
    out = apply_override("WATCH", alignment=alignment, alignment_weight=1.0)
    assert out.verdict == "WATCH"
    assert not out.overridden


# ------------------------------------------------------------ robustness


def test_unknown_verdict_passes_through():
    out = apply_override(
        "GARBAGE",
        alignment=_mu_pattern_alignment(),
        lead_time=_strong_lead_time(),
        alignment_weight=1.0,
    )
    assert out.verdict == "GARBAGE"
    assert not out.overridden


def test_result_is_immutable():
    out = apply_override("EXIT", alignment=_mu_pattern_alignment(), alignment_weight=0.0)
    with pytest.raises((AttributeError, TypeError)):
        out.verdict = "HOLD"  # type: ignore[misc]


# ------------------------------------------------------------ integration scenarios


def test_mu_scenario_end_to_end():
    """The operator's exact $MU scenario:
    base verdict EXIT (short-term momentum is awful) → promoted to TRIM
    because of 52-week binding lead-time + lead-time-long pattern."""
    alignment = HorizonAlignment(
        state=AlignmentState.LEAD_TIME_LONG,
        mean_rank=0.55,
        monotonic_score=0.95,
        disagreement=0.30,
        per_horizon_ranks={5: 0.25, 21: 0.35, 63: 0.65, 252: 0.90},
    )
    lead_time = LeadTimeFeatures(
        llm_lead_time_weeks=52.0,
        llm_lead_time_x_capex_ratio=29.0,
        source="llm",
    )
    out = apply_override(
        "EXIT",
        alignment=alignment,
        lead_time=lead_time,
        alignment_weight=1.0,
    )
    assert out.verdict == "TRIM"
    assert out.overridden
    assert "52" in out.reason  # mentions the lead-time weeks
