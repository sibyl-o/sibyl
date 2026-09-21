"""Tests for the coherent event-ladder band-probability decomposition."""

from __future__ import annotations

import pytest

from sibyl.domains.crypto.event_ladder import (
    MASS_TOL,
    LadderResult,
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

    def test_atm_is_n_of_d2_not_d1(self):
        """ATM at spot=100, vol=0.5, T=0.01, r=0.

        The two readings of the drift term, and the input that separates them:
        d2 uses ``r - sigma^2/2`` -> d2 = -0.125*0.01/0.05 = -0.025 -> N = 0.490028;
        d1 uses ``r + sigma^2/2`` -> d1 = +0.025 -> N = 0.509973. The old
        ``approx(0.5, abs=0.05)`` admitted both (#2301 item 1); this tolerance
        is 20,000x tighter than the gap between them.
        """
        pa = lognormal_p_above(spot=100.0, vol=0.5, tte_years=0.01)
        assert pa(100.0) == pytest.approx(0.4900275, abs=1e-6)

    @pytest.mark.parametrize(
        ("spot", "strike", "vol", "tte", "rate", "expected", "under_d1"),
        [
            # OTM, no rate: d2 = (ln(100/110) - 0.02)/0.2 = -0.576551 -> N = 0.282121
            # (d1 = -0.376551 -> 0.353254).
            (100.0, 110.0, 0.2, 1.0, 0.0, 0.282121, 0.353254),
            # ITM with a rate: d2 = (ln(100/90) + (0.05-0.045)*0.5)/(0.3*sqrt(0.5))
            #   = 0.508459 -> N = 0.694434 (d1 = 0.720591 -> 0.764420).
            (100.0, 90.0, 0.3, 0.5, 0.05, 0.694434, 0.764420),
        ],
    )
    def test_closed_form_away_from_the_money(
        self, spot, strike, vol, tte, rate, expected, under_d1
    ):
        """Hand-derived N(d2) values; the d1 value is listed so the gap is visible."""
        pa = lognormal_p_above(spot=spot, vol=vol, tte_years=tte, rate=rate)
        assert pa(strike) == pytest.approx(expected, abs=1e-5)
        assert abs(expected - under_d1) > 0.05, "the two readings must be far apart"

    def test_half_mass_sits_at_the_lognormal_median(self):
        """P(S_T > median) = 1/2, and the lognormal median is spot*exp((r - sigma^2/2)T).

        That is a textbook property, not the formula: it holds only when the
        drift term is ``r - sigma^2/2``. Under d1 the same strike gives
        N(sigma*sqrt(T)) = N(0.5) = 0.691, so this fails by 0.19.
        """
        import math

        spot, vol, tte, rate = 100.0, 0.5, 1.0, 0.03
        median = spot * math.exp((rate - 0.5 * vol * vol) * tte)
        pa = lognormal_p_above(spot=spot, vol=vol, tte_years=tte, rate=rate)
        assert pa(median) == pytest.approx(0.5, abs=1e-9)

    def test_degenerate_inputs_return_half(self):
        assert lognormal_p_above(0.0, 0.5, 0.25)(100) == 0.5
        assert lognormal_p_above(100.0, 0.0, 0.25)(100) == 0.5


# ── #2298: the partition MASS is a check of its own ───────────────────────────
#
# `n_violations` counts monotonicity breaks in the raw survival curve. A set of
# markets that is NOT a partition (overlapping rungs, a gap, a rung skipped for a
# missing bound) can have a perfectly monotone curve — zero violations — while
# its bracket masses sum to anything at all. The two readings this class
# separates: "the counter checks monotonicity only" (every input below reports
# n_violations == 0 and nothing else) versus "the mass is checked too"
# (mass_violation fires exactly on the non-partitions).


def _five_overlapping_tails() -> list[dict]:
    """The exact input from #2298: five tails under ONE event, no betweens.

    The first draft of the money-path fixture (`tests/integration/
    test_crypto_money_path.py::_VENUE_GEOMETRY`) registered these five under
    `KXBTC-260430`; the model priced them at a flat 0.5 with
    `coherent_prob_sum: 2.5` and `coherent_n_violations: 0`.
    """
    return [
        {"ticker": "KXBTC-260430-T95000", "strike_type": "greater", "floor_strike": 95000},
        {"ticker": "KXBTC-260430-T80000", "strike_type": "greater", "floor_strike": 80000},
        {"ticker": "KXBTC-260430-T20000", "strike_type": "greater", "floor_strike": 20000},
        {"ticker": "KXBTC-260430-T200000", "strike_type": "greater", "floor_strike": 200000},
        {"ticker": "KXBTC-260430-B50000", "strike_type": "less", "cap_strike": 50000},
    ]


_MONOTONE_SURVIVAL = {100: 0.95, 110: 0.80, 120: 0.55, 130: 0.30, 140: 0.10}


class TestPartitionMass:
    def test_the_2_5_input_fires_the_mass_check_and_not_the_monotonicity_one(self):
        """The #2298 reproduction: flat 0.5 (an expired event's survival curve)."""
        res = band_probabilities(_five_overlapping_tails(), lambda b: 0.5)
        assert res.prob_sum == pytest.approx(2.5)
        assert res.n_violations == 0, "a flat curve is monotone; that counter is right"
        assert res.mass_violation is True
        assert abs(res.prob_sum - 1.0) > 1e6 * MASS_TOL, "the error dwarfs the tolerance"

    def test_overlapping_tails_under_a_genuinely_monotone_source_still_fire(self):
        """Not an artefact of the flat curve: a real survival function gives the
        same verdict, because the defect is in the MARKETS, not the source."""
        survival = {20000: 0.99, 50000: 0.90, 80000: 0.30, 95000: 0.10, 200000: 0.001}
        res = band_probabilities(_five_overlapping_tails(), lambda b: survival[b])
        assert res.n_violations == 0
        # (1-0.90) + 0.10 + 0.30 + 0.99 + 0.001
        assert res.prob_sum == pytest.approx(1.491)
        assert res.mass_violation is True

    def test_a_gapped_ladder_fires_mass_not_monotonicity(self):
        """Drop b2 ([110,120]) from a complete event: the survival curve is
        unchanged and monotone, the boundaries are all still present (110 is
        b1's cap, 120 is b3's floor), and 0.25 of mass is missing."""
        markets = [m for m in _event_markets() if m["ticker"] != "b2"]
        res = band_probabilities(markets, lambda b: _MONOTONE_SURVIVAL[b])
        assert res.n_violations == 0
        assert res.prob_sum == pytest.approx(0.75)
        assert res.mass_violation is True

    def test_a_rung_skipped_for_a_missing_bound_fires(self):
        """#2301 item 7's coherent-path shape: a `between` whose cap the venue
        payload left null is skipped by the ladder. Its mass vanishes silently
        unless the sum is checked."""
        markets = _event_markets()
        b2 = next(m for m in markets if m["ticker"] == "b2")
        b2["cap_strike"] = None
        res = band_probabilities(markets, lambda b: _MONOTONE_SURVIVAL[b])
        assert "b2" not in res.probs
        assert res.n_violations == 0
        assert res.mass_violation is True

    @pytest.mark.parametrize(
        "markets",
        [
            _event_markets(),
            # The minimal genuine partition: less | between | greater tiling the line.
            [
                {"ticker": "L", "strike_type": "less", "cap_strike": 100},
                {"ticker": "B", "strike_type": "between", "floor_strike": 100, "cap_strike": 140},
                {"ticker": "G", "strike_type": "greater", "floor_strike": 140},
            ],
        ],
        ids=["six-rung", "three-rung"],
    )
    def test_a_genuine_partition_does_not_fire(self, markets):
        res = band_probabilities(markets, lambda b: _MONOTONE_SURVIVAL[b])
        assert res.prob_sum == pytest.approx(1.0, abs=1e-9)
        assert res.mass_violation is False

    def test_mass_and_monotonicity_answer_different_questions(self):
        """A NON-monotone source over a COMPLETE partition: the isotonic step
        restores a valid PMF, so monotonicity fires and mass does not. Folding
        the mass check into `n_violations` would make this case unreadable."""
        raw = {100: 0.95, 110: 0.50, 120: 0.65, 130: 0.30, 140: 0.10}
        res = band_probabilities(_event_markets(), lambda b: raw[b])
        assert res.n_violations >= 1
        assert res.prob_sum == pytest.approx(1.0, abs=1e-9)
        assert res.mass_violation is False

    def test_the_realistic_bs_ladder_does_not_fire(self):
        """160 narrow brackets under the lognormal source: float error over an
        m-boundary telescoping sum is ~m*eps ~ 1e-14, far inside the tolerance."""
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
        assert res.mass_violation is False

    def test_the_tolerance_is_numerical_not_policy(self):
        """A missing rung carrying 1e-3 of mass is immaterial to any trade and
        three orders of magnitude above MASS_TOL: it must fire. Widening the
        tolerance to quiet a noisy counter would make the check a policy, and
        this pins it as a float-rounding allowance."""
        survival = {100: 0.950, 110: 0.949, 120: 0.55, 130: 0.30, 140: 0.10}
        markets = [m for m in _event_markets() if m["ticker"] != "b1"]  # b1 = 0.950-0.949
        res = band_probabilities(markets, lambda b: survival[b])
        assert res.prob_sum == pytest.approx(0.999)
        assert res.mass_violation is True

    def test_the_tolerance_is_pinned_from_BELOW_too(self):
        """The other side of the bar, which nothing pinned.

        `test_the_tolerance_is_numerical_not_policy` above stops the tolerance
        being WIDENED to quiet a counter — measured, `MASS_TOL = 1e-3` turns it
        red. Nothing stopped it being NARROWED: `MASS_TOL = 1e-13` left the
        whole suite green, so the constant was pinned only to roughly
        [1e-13, 5e-2] — seven orders of magnitude of surviving mutation for the
        number that IS this check's decision boundary. One leg measured that
        range and it is right.

        The gaps below are ABSOLUTE LITERALS, deliberately, and the first
        version of this test got that wrong. Written as `MASS_TOL / 2` the
        fixture scales with the constant it is pinning, so narrowing MASS_TOL
        narrows the gap too and the test goes on passing — the same
        answer under both rules, which is the shape this whole file exists to
        refuse. Measured: with the relative version in place, `1e-13` still
        left the suite green. Literals are what make the bound real.

        Construction: `less` capped at 100 plus `greater` floored at 200 leaves
        the band between them uncovered, so Sigma p = 1 - (S(100) - S(200)) and
        the gap is exactly the survival difference — a mass defect set to order.
        """
        markets = [
            {"ticker": "g-less", "strike_type": "less", "cap_strike": 100.0},
            {"ticker": "g-gt", "strike_type": "greater", "floor_strike": 200.0},
        ]
        res = band_probabilities(markets, lambda b: {100.0: 1.0, 200.0: 1.0 - 5e-7}[b])
        assert res.prob_sum == pytest.approx(1.0 - 5e-7, abs=1e-15)
        assert res.mass_violation is False, (
            "a 5e-7 defect must stay quiet; if this fires, MASS_TOL was narrowed and "
            "the counter now reports float noise as a non-partition"
        )
        # And 2e-6 must fire, so the pin is two-sided in one place: the constant
        # is now bounded to (5e-7, 2e-6) rather than the ~7 orders it had.
        bad = band_probabilities(markets, lambda b: {100.0: 1.0, 200.0: 1.0 - 2e-6}[b])
        assert bad.mass_violation is True

    def test_the_default_is_quiet_so_a_bare_result_does_not_cry_wolf(self):
        """`LadderResult()` is constructed bare nowhere on today's paths — the
        one producer always passes the field — so `mass_violation: bool = True`
        as the default survived the suite. It is the contract for the next
        constructor, and a default of True would have every future caller
        reporting a non-partition it never measured."""
        assert LadderResult(probs={}).mass_violation is False

    def test_an_empty_ladder_is_not_a_partition(self):
        res = band_probabilities([{"ticker": "weird", "strike_type": None}], lambda b: 0.5)
        assert res.probs == {}
        assert res.mass_violation is True
