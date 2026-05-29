"""Tests for sibyl.trading.vix_stress_bias (FU2 PR-7 — free VIX-driven
futures_share bias, replacing the paid ES-data dependency)."""

from __future__ import annotations

import math

import numpy as np
import pytest

from sibyl.trading.es_stress_bias import StressBiasResult
from sibyl.trading.vix_stress_bias import (
    _FALLBACK_BASELINE,
    _FALLBACK_STD,
    _MIN_HISTORY,
    compute_vix_share_bias,
)


def _history(mean: float, n: int = 252, std: float = 7.0, seed: int = 1) -> np.ndarray:
    rng = np.random.RandomState(seed)
    return rng.normal(mean, std, n)


# ── unavailable VIX → base, unbiased ─────────────────────────────────


def test_none_vix_returns_base():
    r = compute_vix_share_bias(None, None)
    assert r.futures_share == 0.30
    assert r.biased is False
    assert r.reason == "vix_unavailable"
    assert r.source == "vix"


def test_nonpositive_vix_returns_base():
    r = compute_vix_share_bias(0.0, _history(19))
    assert r.biased is False
    assert r.reason == "vix_unavailable"


# ── high VIX → stress → toward floor ─────────────────────────────────


def test_high_vix_biases_toward_floor():
    # VIX at 35 vs baseline ~19 → strong stress
    r = compute_vix_share_bias(35.0, _history(19.0, std=7.0))
    assert r.biased is True
    assert r.reason == "vix_stress_detected"
    assert r.futures_share < 0.30
    assert r.futures_share >= 0.20
    assert r.es_mean is not None and r.es_mean > 0  # z-score positive (elevated)


def test_extreme_vix_approaches_floor():
    r = compute_vix_share_bias(80.0, _history(19.0, std=7.0))
    assert r.futures_share == pytest.approx(0.20, abs=0.01)


# ── low VIX → calm → toward ceil ─────────────────────────────────────


def test_low_vix_biases_toward_ceil():
    r = compute_vix_share_bias(11.0, _history(19.0, std=7.0))
    assert r.biased is True
    assert r.reason == "vix_favorable"
    assert r.futures_share > 0.30
    assert r.futures_share <= 0.40
    assert r.es_mean is not None and r.es_mean < 0  # z-score negative (depressed)


def test_very_low_vix_approaches_ceil():
    r = compute_vix_share_bias(2.0, _history(19.0, std=7.0))
    assert r.futures_share == pytest.approx(0.40, abs=0.01)


# ── VIX at baseline → ~neutral ───────────────────────────────────────


def test_vix_at_baseline_near_base():
    # VIX exactly at the rolling mean → z≈0 → share≈base
    hist = _history(19.0, std=7.0)
    baseline = float(np.mean(hist))
    r = compute_vix_share_bias(baseline, hist)
    assert r.futures_share == pytest.approx(0.30, abs=1e-6)
    assert r.es_mean == pytest.approx(0.0, abs=1e-6)


# ── fallback baseline when history too short ─────────────────────────


def test_short_history_uses_fallback():
    # Fewer than _MIN_HISTORY points → fallback baseline/std (19/7).
    short = np.array([50.0, 51.0, 49.0])  # would mislead if used as baseline
    assert len(short) < _MIN_HISTORY
    r = compute_vix_share_bias(_FALLBACK_BASELINE, short)
    # VIX == fallback baseline → z≈0 → base
    assert r.futures_share == pytest.approx(0.30, abs=1e-6)


def test_none_history_uses_fallback():
    r = compute_vix_share_bias(_FALLBACK_BASELINE + _FALLBACK_STD, None)
    # one std above fallback baseline → tanh(-1) ≈ -0.76 toward floor
    expected = 0.30 + math.tanh(-1.0) * (0.30 - 0.20)
    assert r.futures_share == pytest.approx(expected, abs=1e-6)


# ── rolling baseline supersedes fallback ─────────────────────────────


def test_rolling_baseline_used_when_enough_history():
    # History centered at 30 (high-vol era). VIX=30 should read as
    # NEUTRAL (z≈0) under the rolling baseline, NOT stressed — proving
    # the rolling estimate supersedes the 19.0 fallback.
    hist = _history(30.0, std=5.0)
    r = compute_vix_share_bias(30.0, hist)
    assert abs(r.es_mean) < 0.3  # near-zero z under rolling baseline
    assert r.futures_share == pytest.approx(0.30, abs=0.03)


# ── bounds preserved across the full VIX range ───────────────────────


@pytest.mark.parametrize("vix", [1.0, 5.0, 12.0, 19.0, 25.0, 40.0, 90.0, 200.0])
def test_share_always_in_bounds(vix):
    r = compute_vix_share_bias(vix, _history(19.0))
    assert 0.20 <= r.futures_share <= 0.40


# ── custom bounds + saturation honored ───────────────────────────────


def test_custom_bounds():
    r = compute_vix_share_bias(
        35.0, _history(19.0), base=0.50, floor=0.30, ceil=0.70, saturation_z=2.0
    )
    assert r.base == 0.50
    assert 0.30 <= r.futures_share <= 0.70


def test_saturation_z_controls_sensitivity():
    hist = _history(19.0, std=7.0)
    # Same VIX, different saturation → tighter saturation = stronger tilt
    tight = compute_vix_share_bias(26.0, hist, saturation_z=0.5)
    loose = compute_vix_share_bias(26.0, hist, saturation_z=3.0)
    # Both stress (toward floor); tight should be further from base
    assert tight.futures_share < loose.futures_share


def test_invariant_violation_raises():
    with pytest.raises(ValueError, match="invariant"):
        compute_vix_share_bias(20.0, None, base=0.30, floor=0.50, ceil=0.40)


def test_zero_saturation_raises():
    with pytest.raises(ValueError, match="saturation_z"):
        compute_vix_share_bias(20.0, None, saturation_z=0.0)


# ── result shape ─────────────────────────────────────────────────────


def test_result_is_stress_bias_result_with_vix_source():
    r = compute_vix_share_bias(25.0, _history(19.0))
    assert isinstance(r, StressBiasResult)
    assert r.source == "vix"
    assert r.sign_agreement is None  # N/A for a single scalar
    with pytest.raises(Exception):
        r.futures_share = 0.5  # type: ignore[misc] — frozen
