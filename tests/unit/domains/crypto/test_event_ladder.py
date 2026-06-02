"""Tests for the coherent event-ladder band-probability decomposition."""

from __future__ import annotations

import pytest

from sibyl.domains.crypto.event_ladder import (
    band_probabilities,
    band_probability_single,
    lognormal_p_above,
    pav_non_increasing,
)


class TestPAVA:
    def test_already_non_increasing_unchanged(self):
        assert pav_non_increasing([0.9, 0.7, 0.5, 0.2]) == [0.9, 0.7, 0.5, 0.2]

    def test_single_violation_pooled(self):
        # 0.4 then 0.6 violates non-increasing → pool to their mean 0.5.
        out = pav_non_increasing([0.8, 0.4, 0.6, 0.2])
        assert out == pytest.approx([0.8, 0.5, 0.5, 0.2])

    def test_strictly_increasing_pools_to_flat_mean(self):
        out = pav_non_increasing([0.1, 0.2, 0.3])
        assert out == pytest.approx([0.2, 0.2, 0.2])

    def test_result_is_non_increasing(self):
        seq = [0.5, 0.9, 0.1, 0.7, 0.3, 0.8, 0.05]
        out = pav_non_increasing(seq)
        assert all(out[i] >= out[i + 1] - 1e-12 for i in range(len(out) - 1))

    def test_empty_and_singleton(self):
        assert pav_non_increasing([]) == []
        assert pav_non_increasing([0.42]) == [0.42]


def _event_markets():
    """A small event: less tail, 4 between brackets, greater tail."""
    # boundaries: 100,110,120,130,140
    return [
        {"ticker": "less", "strike_type": "less", "cap_strike": 100},
        {"ticker": "b1", "strike_type": "between", "floor_strike": 100, "cap_strike": 110},
        {"ticker": "b2", "strike_type": "between", "floor_strike": 110, "cap_strike": 120},
        {"ticker": "b3", "strike_type": "between", "floor_strike": 120, "cap_strike": 130},
        {"ticker": "b4", "strike_type": "between", "floor_strike": 130, "cap_strike": 140},
        {"ticker": "greater", "strike_type": "greater", "floor_strike": 140},
    ]


class TestBandProbabilities:
    def test_monotone_source_sums_to_one_no_violations(self):
        # A clean monotone survival function over the boundaries.
        survival = {100: 0.95, 110: 0.80, 120: 0.55, 130: 0.30, 140: 0.10}
        res = band_probabilities(_event_markets(), lambda b: survival[b])
        assert res.n_violations == 0
        assert res.prob_sum == pytest.approx(1.0, abs=1e-9)
        # less = 1 - p(100) = 0.05; greater = p(140) = 0.10
        assert res.probs["less"] == pytest.approx(0.05)
        assert res.probs["greater"] == pytest.approx(0.10)
        # b2 = p(110) - p(120) = 0.25
        assert res.probs["b2"] == pytest.approx(0.25)

    def test_non_monotone_source_corrected_still_sums_to_one(self):
        # Inject a violation: p(120) > p(110) (discriminative incoherence).
        raw = {100: 0.95, 110: 0.50, 120: 0.65, 130: 0.30, 140: 0.10}
        res = band_probabilities(_event_markets(), lambda b: raw[b])
        assert res.n_violations >= 1
        # Still a valid PMF after isotonic correction (pooled boundaries can
        # legitimately assign exactly 0 mass to a bracket).
        assert res.prob_sum == pytest.approx(1.0, abs=1e-9)
        assert all(0.0 <= p <= 1.0 for p in res.probs.values())

    def test_between_never_negative_after_correction(self):
        raw = {100: 0.2, 110: 0.9, 120: 0.1, 130: 0.8, 140: 0.05}  # very non-monotone
        res = band_probabilities(_event_markets(), lambda b: raw[b])
        assert all(p >= 0.0 for p in res.probs.values())
        assert res.prob_sum == pytest.approx(1.0, abs=1e-9)

    def test_bs_source_is_coherent_over_realistic_event(self):
        # Mirrors the live BTC validation: many narrow brackets around spot.
        spot, vol, tte = 68000.0, 0.31, 0.1 / 365.0
        markets = [{"ticker": "less", "strike_type": "less", "cap_strike": 60000.0}]
        lo = 60000.0
        while lo < 76000.0:
            markets.append(
                {
                    "ticker": f"b{int(lo)}",
                    "strike_type": "between",
                    "floor_strike": lo,
                    "cap_strike": lo + 100.0,
                }
            )
            lo += 100.0
        markets.append({"ticker": "greater", "strike_type": "greater", "floor_strike": lo})
        res = band_probabilities(markets, lognormal_p_above(spot, vol, tte))
        assert res.n_violations == 0  # BS CDF is monotone
        assert res.prob_sum == pytest.approx(1.0, abs=1e-6)
        # mass concentrates near spot
        atm = max(res.probs.items(), key=lambda kv: kv[1])[0]
        assert "b67" in atm or "b68" in atm

    def test_untyped_market_skipped(self):
        markets = _event_markets() + [{"ticker": "weird", "strike_type": None}]
        res = band_probabilities(markets, lambda b: 0.5)
        assert "weird" not in res.probs


class TestBandProbabilitySingle:
    def test_between_is_spread(self):
        p = band_probability_single(
            strike_type="between", floor=100, cap=110, p_above=lambda k: {100: 0.8, 110: 0.6}[k]
        )
        assert p == pytest.approx(0.2)

    def test_greater_and_less(self):
        assert band_probability_single(
            strike_type="greater", floor=100, cap=None, p_above=lambda k: 0.3
        ) == pytest.approx(0.3)
        assert band_probability_single(
            strike_type="less", floor=None, cap=100, p_above=lambda k: 0.3
        ) == pytest.approx(0.7)

    def test_monotonicity_guard_no_negative(self):
        # p(floor) < p(cap) is incoherent; guard prevents a negative band prob.
        p = band_probability_single(
            strike_type="between", floor=100, cap=110, p_above=lambda k: {100: 0.4, 110: 0.6}[k]
        )
        assert p == pytest.approx(0.2)  # |0.6-0.4| not -0.2

    def test_unplaceable_raises(self):
        with pytest.raises(ValueError, match="cannot place"):
            band_probability_single(
                strike_type="between", floor=None, cap=None, p_above=lambda k: 0.5
            )


class TestLognormalPAbove:
    def test_monotone_decreasing_in_strike(self):
        pa = lognormal_p_above(spot=100.0, vol=0.5, tte_years=0.25)
        vals = [pa(k) for k in (80, 90, 100, 110, 120)]
        assert all(vals[i] >= vals[i + 1] for i in range(len(vals) - 1))

    def test_atm_near_half(self):
        pa = lognormal_p_above(spot=100.0, vol=0.5, tte_years=0.01)
        assert pa(100.0) == pytest.approx(0.5, abs=0.05)

    def test_degenerate_inputs_return_half(self):
        assert lognormal_p_above(0.0, 0.5, 0.25)(100) == 0.5
        assert lognormal_p_above(100.0, 0.0, 0.25)(100) == 0.5
