"""Tests for OptionsImpliedCalculator — probability extraction from options."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from sibyl.domains.crypto.options_implied import (
    OptionsImpliedCalculator,
    _normal_cdf,
)

# -------------------------------------------------------------------
# Mock option summary (mirrors OptionSummary from schema.py)
# -------------------------------------------------------------------


@dataclass
class MockOptionSummary:
    instrument_name: str = ""
    strike: float = 0.0
    option_type: str = "call"
    mark_price: float = 0.0
    underlying_price: float = 60000.0
    delta: float | None = None
    gamma: float | None = None
    open_interest: float = 0.0
    volume_24h: float = 0.0


@pytest.fixture
def calc() -> OptionsImpliedCalculator:
    return OptionsImpliedCalculator()


def _make_call_chain(
    strikes: list[float],
    mark_prices: list[float],
    deltas: list[float | None],
    underlying: float = 60000.0,
) -> list[MockOptionSummary]:
    """Create a list of mock call option summaries."""
    return [
        MockOptionSummary(
            instrument_name=f"BTC-{int(s)}-C",
            strike=s,
            option_type="call",
            mark_price=mp,
            underlying_price=underlying,
            delta=d,
        )
        for s, mp, d in zip(strikes, mark_prices, deltas)
    ]


# -------------------------------------------------------------------
# TestNormalCDF
# -------------------------------------------------------------------


class TestNormalCDF:
    def test_at_zero(self) -> None:
        assert abs(_normal_cdf(0.0) - 0.5) < 1e-10

    def test_positive(self) -> None:
        assert abs(_normal_cdf(1.96) - 0.975) < 0.001

    def test_negative(self) -> None:
        assert abs(_normal_cdf(-1.96) - 0.025) < 0.001


# -------------------------------------------------------------------
# TestZScoreProb
# -------------------------------------------------------------------


class TestZScoreProb:
    def test_spot_above_target(self, calc: OptionsImpliedCalculator) -> None:
        """Spot=60000, target=55000 → high P(spot > target)."""
        prob = calc.zscore_prob(60000, 55000, iv=0.60, days_to_expiry=7)
        assert prob is not None
        assert prob > 0.7

    def test_spot_well_below_target(self, calc: OptionsImpliedCalculator) -> None:
        """Spot=60000, target=80000 → low P(spot > target)."""
        prob = calc.zscore_prob(60000, 80000, iv=0.60, days_to_expiry=7)
        assert prob is not None
        assert prob < 0.3

    def test_spot_at_target(self, calc: OptionsImpliedCalculator) -> None:
        """Spot=target → P ≈ 0.5 (slightly above due to drift)."""
        prob = calc.zscore_prob(60000, 60000, iv=0.60, days_to_expiry=7)
        assert prob is not None
        assert 0.40 <= prob <= 0.60

    def test_higher_iv_wider_distribution(self, calc: OptionsImpliedCalculator) -> None:
        """Higher IV → P(above far target) increases."""
        low_vol = calc.zscore_prob(60000, 70000, iv=0.30, days_to_expiry=7)
        high_vol = calc.zscore_prob(60000, 70000, iv=0.90, days_to_expiry=7)
        assert low_vol is not None and high_vol is not None
        assert high_vol > low_vol

    def test_longer_expiry(self, calc: OptionsImpliedCalculator) -> None:
        """More time → higher P(reaching far target)."""
        short = calc.zscore_prob(60000, 70000, iv=0.60, days_to_expiry=1)
        long = calc.zscore_prob(60000, 70000, iv=0.60, days_to_expiry=30)
        assert short is not None and long is not None
        assert long > short

    def test_invalid_inputs(self, calc: OptionsImpliedCalculator) -> None:
        assert calc.zscore_prob(0, 60000, iv=0.60, days_to_expiry=7) is None
        assert calc.zscore_prob(60000, 0, iv=0.60, days_to_expiry=7) is None
        assert calc.zscore_prob(60000, 60000, iv=0.0, days_to_expiry=7) is None
        assert calc.zscore_prob(60000, 60000, iv=0.60, days_to_expiry=0) is None

    def test_result_clamped(self, calc: OptionsImpliedCalculator) -> None:
        """Extreme inputs should clamp to [0.01, 0.99]."""
        prob = calc.zscore_prob(60000, 1, iv=0.60, days_to_expiry=7)
        assert prob is not None
        assert prob <= 0.99


# -------------------------------------------------------------------
# TestTouchProb
# -------------------------------------------------------------------


class TestTouchProb:
    def test_high_delta(self, calc: OptionsImpliedCalculator) -> None:
        """Delta=0.8 → P(touch) = 2*0.8 = 1.6 → clamped to 0.99."""
        prob = calc.touch_prob(0.8)
        assert prob is not None
        assert prob == 0.99  # 2 * 0.8 = 1.6, clamped

    def test_low_delta(self, calc: OptionsImpliedCalculator) -> None:
        """Delta=0.1 → P(touch) = 0.2."""
        prob = calc.touch_prob(0.1)
        assert prob is not None
        assert abs(prob - 0.2) < 0.01

    def test_negative_delta(self, calc: OptionsImpliedCalculator) -> None:
        """Put delta=-0.3 → P(touch) = 2*0.3 = 0.6."""
        prob = calc.touch_prob(-0.3)
        assert prob is not None
        assert abs(prob - 0.6) < 0.01

    def test_none_delta(self, calc: OptionsImpliedCalculator) -> None:
        assert calc.touch_prob(None) is None


# -------------------------------------------------------------------
# TestVerticalSpreadProb
# -------------------------------------------------------------------


class TestVerticalSpreadProb:
    def test_basic_spread(self, calc: OptionsImpliedCalculator) -> None:
        """Two calls with known mark prices → probability estimate."""
        chain = _make_call_chain(
            strikes=[55000.0, 65000.0],
            mark_prices=[0.12, 0.03],  # In BTC terms
            deltas=[0.7, 0.3],
            underlying=60000.0,
        )
        prob = calc.vertical_spread_prob(chain, 55000.0, 65000.0)
        assert prob is not None
        assert 0.01 <= prob <= 0.99

    def test_empty_chain(self, calc: OptionsImpliedCalculator) -> None:
        assert calc.vertical_spread_prob([], 55000, 65000) is None

    def test_invalid_bounds(self, calc: OptionsImpliedCalculator) -> None:
        chain = _make_call_chain(
            strikes=[55000.0, 65000.0],
            mark_prices=[0.12, 0.03],
            deltas=[0.7, 0.3],
        )
        # Upper < lower → invalid
        assert calc.vertical_spread_prob(chain, 65000, 55000) is None

    def test_single_option(self, calc: OptionsImpliedCalculator) -> None:
        """Only one call → can't form a spread."""
        chain = _make_call_chain(
            strikes=[60000.0],
            mark_prices=[0.08],
            deltas=[0.5],
        )
        assert calc.vertical_spread_prob(chain, 55000, 65000) is None


# -------------------------------------------------------------------
# TestImpliedProb (consensus)
# -------------------------------------------------------------------


class TestImpliedProb:
    def test_zscore_only(self, calc: OptionsImpliedCalculator) -> None:
        """IV available → Z-score + BAW American methods."""
        result = calc.implied_prob(
            spot=60000, target=65000, iv=0.60, days_to_expiry=7,
        )
        assert result.n_methods == 2  # z-score + BAW american
        assert result.zscore_prob is not None
        assert result.american_prob is not None
        assert result.vertical_spread_prob is None
        assert result.touch_prob is None
        assert 0.01 <= result.consensus <= 0.99

    def test_all_methods(self, calc: OptionsImpliedCalculator) -> None:
        """Chain + IV → all three methods should contribute."""
        chain = _make_call_chain(
            strikes=[55000.0, 60000.0, 65000.0, 70000.0],
            mark_prices=[0.15, 0.10, 0.05, 0.02],
            deltas=[0.8, 0.5, 0.3, 0.1],
            underlying=60000.0,
        )
        result = calc.implied_prob(
            spot=60000, target=65000,
            chain_summaries=chain, iv=0.60, days_to_expiry=7,
        )
        assert result.n_methods >= 2  # At least Z-score + touch
        assert result.zscore_prob is not None
        assert result.touch_prob is not None

    def test_no_data_returns_0_5(self, calc: OptionsImpliedCalculator) -> None:
        """No chain, no IV → consensus = 0.5 (uninformative)."""
        result = calc.implied_prob(
            spot=60000, target=65000, days_to_expiry=7,
        )
        assert result.n_methods == 0
        assert result.consensus == 0.5

    def test_consensus_is_weighted_average(
        self, calc: OptionsImpliedCalculator,
    ) -> None:
        """Consensus should be between all individual method estimates."""
        chain = _make_call_chain(
            strikes=[55000.0, 65000.0, 70000.0],
            mark_prices=[0.15, 0.05, 0.02],
            deltas=[0.8, 0.3, 0.1],
            underlying=60000.0,
        )
        result = calc.implied_prob(
            spot=60000, target=65000,
            chain_summaries=chain, iv=0.60, days_to_expiry=7,
        )
        active_probs = [
            p for p in [
                result.zscore_prob,
                result.vertical_spread_prob,
                result.touch_prob,
            ]
            if p is not None
        ]
        if len(active_probs) >= 2:
            assert min(active_probs) - 0.01 <= result.consensus <= max(active_probs) + 0.01


# -------------------------------------------------------------------
# TestGracefulFallback
# -------------------------------------------------------------------


class TestGracefulFallback:
    def test_empty_chain_no_iv(self, calc: OptionsImpliedCalculator) -> None:
        """No options data → uninformative result."""
        result = calc.implied_prob(
            spot=60000, target=65000, days_to_expiry=7,
        )
        assert result.n_methods == 0
        assert result.consensus == 0.5

    def test_chain_with_no_calls(self, calc: OptionsImpliedCalculator) -> None:
        """Chain with only puts → no vertical spread or touch."""
        puts = [
            MockOptionSummary(
                strike=55000.0, option_type="put",
                mark_price=0.02, delta=-0.2,
            ),
        ]
        result = calc.implied_prob(
            spot=60000, target=65000,
            chain_summaries=puts, iv=0.60, days_to_expiry=7,
        )
        # Z-score works, but vertical spread and touch need calls
        assert result.zscore_prob is not None
        assert result.touch_prob is None
