"""Tests for ``sibyl.domains.equities.horizon_alignment``."""

from __future__ import annotations

import pytest

from sibyl.domains.equities.horizon_alignment import (
    BUY_RANK_CUTOFF,
    HORIZON_PRESET_LEAD_TIME,
    SELL_RANK_CUTOFF,
    AlignmentState,
    HorizonAlignment,
    is_lead_time_pattern,
    score_alignment,
)

# ---------------------------------------------------------------- presets


def test_horizon_preset_matches_mental_model():
    """1w / 4w / 13w / 52w in trading days."""
    assert HORIZON_PRESET_LEAD_TIME == (5, 21, 63, 252)


def test_cutoffs_sensible():
    assert 0.5 < BUY_RANK_CUTOFF < 1.0
    assert 0.0 < SELL_RANK_CUTOFF < 0.5


# ---------------------------------------------------------------- aligned


def test_all_horizons_strong_buy_returns_aligned_long():
    out = score_alignment({5: 0.85, 21: 0.80, 63: 0.78, 252: 0.92})
    assert out.state == AlignmentState.ALIGNED_LONG
    assert out.mean_rank > 0.7


def test_all_horizons_strong_sell_returns_aligned_short():
    out = score_alignment({5: 0.15, 21: 0.20, 63: 0.25, 252: 0.10})
    assert out.state == AlignmentState.ALIGNED_SHORT
    assert out.mean_rank < 0.3


# ---------------------------------------------------------------- lead-time-long (MU)


def test_mu_pattern_classified_as_lead_time_long():
    """The exact shape the operator described: short-term ugly, long-term locked in."""
    out = score_alignment({5: 0.30, 21: 0.40, 63: 0.65, 252: 0.85})
    assert out.state == AlignmentState.LEAD_TIME_LONG
    assert out.monotonic_score > 0.9  # strictly increasing with horizon
    assert is_lead_time_pattern(out)


def test_lead_time_long_with_explicit_horizon_keys():
    out = score_alignment({1: 0.20, 999: 0.85}, short_horizon=1, long_horizon=999)
    assert out.state == AlignmentState.LEAD_TIME_LONG


# ---------------------------------------------------------------- momentum-fade


def test_momentum_fade_classified():
    """Short-horizon BUY, long-horizon weak — the inverse MU."""
    out = score_alignment({5: 0.85, 21: 0.70, 63: 0.40, 252: 0.30})
    assert out.state == AlignmentState.MOMENTUM_FADE
    assert out.monotonic_score < -0.9
    assert not is_lead_time_pattern(out)


# ---------------------------------------------------------------- mixed


def test_mixed_signal_not_classified_as_lead_or_fade():
    out = score_alignment({5: 0.55, 21: 0.45, 63: 0.50, 252: 0.55})
    assert out.state == AlignmentState.MIXED


def test_short_strong_long_neutral_is_mixed_not_fade():
    """Short BUY, long 0.55 — long is not below 0.5, so NOT fade."""
    out = score_alignment({5: 0.85, 21: 0.55})
    assert out.state == AlignmentState.MIXED


def test_long_strong_short_neutral_is_mixed_not_lead_time():
    """Long BUY, short 0.50 — short is not below 0.5, so NOT lead-time."""
    out = score_alignment({5: 0.50, 252: 0.85})
    assert out.state == AlignmentState.MIXED


# ---------------------------------------------------------------- monotonic_score


def test_monotonic_score_strictly_increasing_is_close_to_one():
    out = score_alignment({5: 0.1, 21: 0.3, 63: 0.5, 252: 0.7})
    assert out.monotonic_score == pytest.approx(1.0, abs=1e-6)


def test_monotonic_score_strictly_decreasing_is_close_to_neg_one():
    out = score_alignment({5: 0.9, 21: 0.7, 63: 0.5, 252: 0.3})
    assert out.monotonic_score == pytest.approx(-1.0, abs=1e-6)


def test_monotonic_score_flat_is_zero():
    out = score_alignment({5: 0.5, 21: 0.5, 63: 0.5})
    assert out.monotonic_score == 0.0


def test_monotonic_score_single_horizon_is_zero():
    out = score_alignment({252: 0.85})
    assert out.monotonic_score == 0.0


def test_monotonic_score_empty_is_zero():
    out = score_alignment({})
    assert out.monotonic_score == 0.0


# ---------------------------------------------------------------- disagreement


def test_disagreement_zero_for_unanimous():
    out = score_alignment({5: 0.7, 21: 0.7, 252: 0.7})
    assert out.disagreement == pytest.approx(0.0, abs=1e-12)


def test_disagreement_nonzero_for_mixed():
    out = score_alignment({5: 0.2, 252: 0.8})
    assert out.disagreement > 0.1


# ---------------------------------------------------------------- robustness


def test_validate_clamps_out_of_range_ranks():
    """Rank=1.5 → clamped to 1.0, rank=-0.2 → clamped to 0.0."""
    out = score_alignment({5: -0.2, 21: 0.5, 252: 1.5})
    assert out.per_horizon_ranks[5] == 0.0
    assert out.per_horizon_ranks[21] == 0.5
    assert out.per_horizon_ranks[252] == 1.0


def test_validate_drops_nan():
    out = score_alignment({5: float("nan"), 21: 0.5, 252: 0.8})
    assert 5 not in out.per_horizon_ranks
    assert out.per_horizon_ranks[21] == 0.5
    assert out.per_horizon_ranks[252] == 0.8


def test_validate_drops_unparseable_keys():
    out = score_alignment({"bad": 0.5, 21: 0.7})  # type: ignore[dict-item]
    assert "bad" not in out.per_horizon_ranks
    assert out.per_horizon_ranks[21] == 0.7


def test_empty_input_returns_mixed():
    out = score_alignment({})
    assert out.state == AlignmentState.MIXED
    assert out.mean_rank == 0.5  # default neutral
    assert out.disagreement == 0.0


def test_is_lead_time_pattern_requires_monotonic_above_threshold():
    """LEAD_TIME_LONG state + monotonic > 0.5 → True."""
    monotonic = HorizonAlignment(
        state=AlignmentState.LEAD_TIME_LONG,
        mean_rank=0.55,
        monotonic_score=0.95,
        disagreement=0.25,
        per_horizon_ranks={5: 0.30, 252: 0.85},
    )
    assert is_lead_time_pattern(monotonic)

    weak = HorizonAlignment(
        state=AlignmentState.LEAD_TIME_LONG,
        mean_rank=0.55,
        monotonic_score=0.3,
        disagreement=0.25,
        per_horizon_ranks={5: 0.30, 252: 0.85},
    )
    assert not is_lead_time_pattern(weak)


def test_is_lead_time_pattern_requires_correct_state():
    aligned = HorizonAlignment(
        state=AlignmentState.ALIGNED_LONG,
        mean_rank=0.85,
        monotonic_score=0.9,
        disagreement=0.05,
        per_horizon_ranks={5: 0.85, 252: 0.85},
    )
    assert not is_lead_time_pattern(aligned)


def test_score_alignment_result_is_immutable():
    out = score_alignment({5: 0.5, 252: 0.7})
    with pytest.raises((AttributeError, TypeError)):
        out.state = AlignmentState.ALIGNED_LONG  # type: ignore[misc]
