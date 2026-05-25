"""Tests for sibyl.trading.es_stress_bias.compute_futures_share_bias
(FU2 PR-5 — converts the StressSoakComparison into a futures_share scalar)."""

from __future__ import annotations

import math

import pytest

from sibyl.ipc.festina_artifacts import StressHeadroomEntry, StressSoakComparison
from sibyl.trading.es_stress_bias import StressBiasResult, compute_futures_share_bias


def _comp(*, equity_scores=None, es_scores=None):
    """Build a StressSoakComparison from raw score dicts."""
    equity = None
    if equity_scores is not None:
        equity = StressHeadroomEntry(
            as_of="2026-05-25T22:00:00Z",
            source="stress_headroom",
            scores=dict(equity_scores),
        )
    es = None
    if es_scores is not None:
        es = StressHeadroomEntry(
            as_of="2026-05-25T22:00:00Z",
            source="es_stress_headroom",
            scores=dict(es_scores),
        )
    return StressSoakComparison(equity=equity, es=es)


# ── Missing-artifact paths: stay at base ─────────────────────────────────


def test_es_missing_returns_base_unbiased() -> None:
    comp = _comp(equity_scores={"AAPL": -0.1})
    result = compute_futures_share_bias(comp)
    assert result.futures_share == 0.30
    assert result.biased is False
    assert result.reason == "es_artifact_missing"


def test_both_missing_returns_base_unbiased() -> None:
    comp = _comp()
    result = compute_futures_share_bias(comp)
    assert result.futures_share == 0.30
    assert result.biased is False


def test_es_empty_scores_returns_base() -> None:
    """An artifact with zero ticker scores has es_mean=None — treated
    same as missing artifact."""
    comp = _comp(es_scores={})
    result = compute_futures_share_bias(comp)
    assert result.biased is False
    assert result.futures_share == 0.30


# ── Sign-disagreement gate: hold at base even when ES has data ────────────


def test_sign_disagreement_holds_at_base() -> None:
    """Equity proxy negative, ES positive — calibration not yet
    trustworthy per the soak runbook. Stay at base."""
    comp = _comp(equity_scores={"A": -0.10}, es_scores={"ES": 0.15})
    result = compute_futures_share_bias(comp)
    assert result.sign_agreement is False
    assert result.biased is False
    assert result.futures_share == 0.30
    assert result.reason == "sign_disagreement_with_equity_proxy"


# ── Favorable headroom: bias toward ceil ──────────────────────────────────


def test_strong_favorable_signal_approaches_ceil() -> None:
    """es_mean well above saturation should push share near ceil."""
    comp = _comp(equity_scores={"A": 0.10}, es_scores={"ES": 0.40})
    result = compute_futures_share_bias(comp)
    assert result.biased is True
    assert result.reason == "favorable_headroom"
    assert result.futures_share > 0.30
    assert result.futures_share <= 0.40
    # tanh(4) ≈ 0.9993 → very close to ceil
    assert result.futures_share == pytest.approx(0.30 + math.tanh(4.0) * 0.10, abs=1e-6)


def test_modest_favorable_signal_partial_bias() -> None:
    """es_mean = saturation should reach ~76% of (ceil - base)."""
    comp = _comp(equity_scores={"A": 0.05}, es_scores={"ES": 0.10})
    result = compute_futures_share_bias(comp)
    # tanh(1) ≈ 0.7616 → share ≈ 0.30 + 0.76 * 0.10 = 0.3762
    assert result.futures_share == pytest.approx(0.30 + math.tanh(1.0) * 0.10, abs=1e-6)
    assert 0.30 < result.futures_share < 0.40


# ── Stress detected: bias toward floor ────────────────────────────────────


def test_strong_stress_signal_approaches_floor() -> None:
    comp = _comp(equity_scores={"A": -0.10}, es_scores={"ES": -0.40})
    result = compute_futures_share_bias(comp)
    assert result.biased is True
    assert result.reason == "stress_detected"
    # tanh(-4) ≈ -0.9993 → very close to floor
    assert result.futures_share == pytest.approx(0.30 + math.tanh(-4.0) * 0.10, abs=1e-6)
    assert 0.20 <= result.futures_share < 0.30


def test_modest_stress_signal_partial_bias() -> None:
    comp = _comp(equity_scores={"A": -0.05}, es_scores={"ES": -0.10})
    result = compute_futures_share_bias(comp)
    # tanh(-1) ≈ -0.7616 → share ≈ 0.30 + (-0.76 * 0.10) = 0.2238
    assert result.futures_share == pytest.approx(0.30 + math.tanh(-1.0) * 0.10, abs=1e-6)
    assert 0.20 < result.futures_share < 0.30


# ── Bounds: floor <= result <= ceil under all paths ──────────────────────


@pytest.mark.parametrize(
    "es_val",
    [-10.0, -1.0, -0.5, -0.1, 0.0, 0.1, 0.5, 1.0, 10.0],
)
def test_share_always_in_bounds(es_val: float) -> None:
    """No matter the input magnitude, share stays in [floor, ceil]."""
    comp = _comp(equity_scores={"A": es_val}, es_scores={"ES": es_val})
    result = compute_futures_share_bias(comp)
    assert 0.20 <= result.futures_share <= 0.40, (
        f"share {result.futures_share} out of [0.20, 0.40] for es_val={es_val}"
    )


def test_zero_es_mean_returns_base() -> None:
    """tanh(0) = 0 → no bias applied even when both sides equal zero."""
    comp = _comp(equity_scores={"A": 0.0}, es_scores={"ES": 0.0})
    result = compute_futures_share_bias(comp)
    # sign_agreement on (0, 0) is True per StressSoakComparison
    assert result.sign_agreement is True
    assert result.biased is True
    assert result.futures_share == pytest.approx(0.30, abs=1e-9)


# ── Custom bounds: function honors caller-provided floor/ceil/base ────────


def test_custom_bounds_honored() -> None:
    comp = _comp(equity_scores={"A": 0.20}, es_scores={"ES": 0.20})
    result = compute_futures_share_bias(comp, base=0.50, floor=0.30, ceil=0.70, saturation=0.20)
    assert result.base == 0.50
    assert result.floor == 0.30
    assert result.ceil == 0.70
    assert 0.50 <= result.futures_share <= 0.70


def test_invariant_violation_raises() -> None:
    """floor must be <= base <= ceil."""
    comp = _comp(es_scores={"ES": 0.0})
    with pytest.raises(ValueError, match="invariant"):
        compute_futures_share_bias(comp, base=0.30, floor=0.50, ceil=0.40)


def test_zero_saturation_raises() -> None:
    """saturation=0 would divide-by-zero; reject explicitly."""
    comp = _comp(es_scores={"ES": 0.0})
    with pytest.raises(ValueError, match="saturation"):
        compute_futures_share_bias(comp, saturation=0.0)


# ── Result immutability + reasoning trail completeness ────────────────────


def test_result_is_frozen() -> None:
    comp = _comp(es_scores={"ES": 0.0})
    result = compute_futures_share_bias(comp)
    with pytest.raises(Exception):
        result.futures_share = 0.5  # type: ignore[misc]


def test_result_carries_reasoning_trail() -> None:
    """Dashboard needs base/floor/ceil/es_mean/sign_agreement/biased/reason
    in the result so it can render WHY the value came out as it did."""
    comp = _comp(equity_scores={"A": -0.08}, es_scores={"ES": -0.12})
    result = compute_futures_share_bias(comp)
    assert isinstance(result, StressBiasResult)
    assert result.base == 0.30
    assert result.floor == 0.20
    assert result.ceil == 0.40
    assert result.es_mean == pytest.approx(-0.12)
    assert result.sign_agreement is True
    assert result.biased is True
    assert result.reason == "stress_detected"
