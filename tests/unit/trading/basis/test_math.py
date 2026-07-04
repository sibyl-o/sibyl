"""tests/unit/trading/basis/test_math.py"""

import pytest

from sibyl.trading.basis.math import annualized_basis_bps, net_carry_bps


class TestAnnualizedBasis:
    def test_contango_annualizes_correctly(self) -> None:
        # F=62,905 S=61,910, 28 days: (F/S-1)=1.607% -> x 365/28 = 20.95% ~= 2095 bps
        got = annualized_basis_bps(
            futures_price_cents=6_290_500, spot_price_cents=6_191_000, days_to_expiry=28
        )
        assert got == pytest.approx(2095.0, abs=15.0)

    def test_backwardation_is_negative(self) -> None:
        got = annualized_basis_bps(
            futures_price_cents=6_100_000, spot_price_cents=6_191_000, days_to_expiry=28
        )
        assert got < 0

    def test_zero_dte_raises(self) -> None:
        with pytest.raises(ValueError):
            annualized_basis_bps(futures_price_cents=1, spot_price_cents=1, days_to_expiry=0)


class TestNetCarry:
    def test_costs_amortize_over_holding_period(self) -> None:
        # 2000 bps gross over 28d; spot RT 52 bps + futures RT $2 on $6,290 notional
        # (~3.2 bps) amortized x 365/28 ~= 719 bps of drag; financing 60 bps.
        got = net_carry_bps(
            gross_basis_bps=2000.0,
            days_to_expiry=28,
            spot_round_trip_bps=52.0,
            futures_round_trip_cents=200,
            notional_cents=629_050,
            financing_drag_bps=60.0,
        )
        assert got == pytest.approx(2000.0 - (52.0 + 3.18) * 365 / 28 - 60.0, abs=5.0)

    def test_longer_hold_amortizes_fees_thinner(self) -> None:
        short = net_carry_bps(
            gross_basis_bps=1000.0,
            days_to_expiry=28,
            spot_round_trip_bps=52.0,
            futures_round_trip_cents=200,
            notional_cents=629_050,
            financing_drag_bps=0.0,
        )
        long = net_carry_bps(
            gross_basis_bps=1000.0,
            days_to_expiry=84,
            spot_round_trip_bps=52.0,
            futures_round_trip_cents=200,
            notional_cents=629_050,
            financing_drag_bps=0.0,
        )
        assert long > short
