"""Tests for the FundingHarvest pure-planner (Track A, 2026-04-24).

Mirrors the Festina `plan_orders` test style: build opportunities +
current positions, call `plan_funding_orders`, assert on the action
decisions. Zero network.
"""

from __future__ import annotations

import pytest

from sibyl.trading.funding_harvest import (
    FundingAction,
    FundingHarvestConfig,
    FundingOpportunity,
    FundingPosition,
    plan_funding_orders,
)


def _opp(
    symbol: str = "BTCUSDT",
    *,
    funding: float = 0.0003,
    spot: float = 72_000.0,
    perp: float = 72_010.0,
) -> FundingOpportunity:
    basis = (perp - spot) / spot
    return FundingOpportunity(
        symbol=symbol,
        funding_rate_8h=funding,
        spot_price=spot,
        perp_mark_price=perp,
        basis_pct=basis,
    )


def _pos(
    symbol: str = "BTCUSDT", *, spot_qty: float = 0.2, neg_streak: int = 0, entry: float = 14_400.0
) -> FundingPosition:
    return FundingPosition(
        symbol=symbol,
        spot_qty=spot_qty,
        perp_qty=spot_qty,
        spot_entry_usd=entry,
        perp_entry_usd=entry,
        opened_at_iso="2026-04-24T10:00:00Z",
        consecutive_negative_funding=neg_streak,
    )


class TestOpenDecisions:
    def test_opens_eligible_symbol_above_min_funding(self):
        orders = plan_funding_orders(
            opportunities=[_opp("BTCUSDT", funding=0.0005)],
            current_positions={},
            config=FundingHarvestConfig(),
            account_equity_usd=100_000,
        )
        assert len(orders) == 1
        o = orders[0]
        assert o.action == FundingAction.OPEN
        assert o.spot_side == "BUY"
        assert o.perp_side == "Sell"
        assert o.spot_qty == pytest.approx(o.perp_qty)

    def test_skips_if_funding_below_min(self):
        orders = plan_funding_orders(
            opportunities=[_opp("BTCUSDT", funding=0.00005)],  # 0.005% < 0.01% min
            current_positions={},
            config=FundingHarvestConfig(),
            account_equity_usd=100_000,
        )
        assert orders[0].action == FundingAction.SKIP
        assert "funding_below_min" in orders[0].reason

    def test_skips_ineligible_symbol(self):
        orders = plan_funding_orders(
            opportunities=[_opp("DOGEUSDT", funding=0.005)],
            current_positions={},
            config=FundingHarvestConfig(eligible_symbols=("BTCUSDT",)),
            account_equity_usd=100_000,
        )
        assert orders == []  # Ineligible symbols don't emit any plan row

    def test_caps_per_symbol_notional(self):
        cfg = FundingHarvestConfig(
            max_notional_per_symbol_usd=5_000,
            max_total_notional_usd=100_000,
        )
        orders = plan_funding_orders(
            opportunities=[_opp("BTCUSDT", funding=0.0005, spot=1.0, perp=1.0)],
            current_positions={},
            config=cfg,
            account_equity_usd=100_000,
        )
        # qty = 5000 / 1 = 5000
        assert orders[0].spot_qty == pytest.approx(5_000)

    def test_respects_remaining_budget(self):
        cfg = FundingHarvestConfig(
            max_notional_per_symbol_usd=20_000,
            max_total_notional_usd=30_000,
        )
        # Already 25k deployed → only 5k headroom.
        orders = plan_funding_orders(
            opportunities=[
                _opp("BTCUSDT", funding=0.0005, spot=1.0, perp=1.0),
                _opp("ETHUSDT", funding=0.0005, spot=1.0, perp=1.0),
            ],
            current_positions={
                "SOLUSDT": FundingPosition(
                    symbol="SOLUSDT",
                    spot_qty=0,
                    perp_qty=0,
                    spot_entry_usd=25_000,
                    perp_entry_usd=25_000,
                    opened_at_iso="2026-04-24T00:00:00Z",
                ),
            },
            config=cfg,
            account_equity_usd=100_000,
        )
        # SOLUSDT → HOLD (no ticker, conservative), BTC gets 5k then ETH 0.
        open_orders = [o for o in orders if o.action == FundingAction.OPEN]
        assert len(open_orders) == 1
        assert open_orders[0].spot_qty == pytest.approx(5_000)


class TestRiskGates:
    def test_closes_on_consecutive_negative_funding(self):
        cfg = FundingHarvestConfig(consecutive_negative_funding_limit=3)
        orders = plan_funding_orders(
            opportunities=[_opp("BTCUSDT", funding=-0.0002)],
            current_positions={"BTCUSDT": _pos(neg_streak=3)},
            config=cfg,
            account_equity_usd=100_000,
        )
        o = next(o for o in orders if o.symbol == "BTCUSDT")
        assert o.action == FundingAction.CLOSE
        assert o.spot_side == "SELL"
        assert o.perp_side == "Buy"
        assert "consecutive_negative_funding" in o.reason

    def test_closes_on_basis_dislocation(self):
        orders = plan_funding_orders(
            opportunities=[_opp("BTCUSDT", spot=100, perp=105)],  # 5% basis
            current_positions={"BTCUSDT": _pos()},
            config=FundingHarvestConfig(max_basis_pct=0.02),
            account_equity_usd=100_000,
        )
        o = next(o for o in orders if o.symbol == "BTCUSDT")
        assert o.action == FundingAction.CLOSE
        assert "basis_dislocation" in o.reason

    def test_holds_healthy_position(self):
        orders = plan_funding_orders(
            opportunities=[_opp("BTCUSDT", funding=0.0004)],
            current_positions={"BTCUSDT": _pos(neg_streak=0)},
            config=FundingHarvestConfig(),
            account_equity_usd=100_000,
        )
        o = next(o for o in orders if o.symbol == "BTCUSDT")
        assert o.action == FundingAction.HOLD

    def test_skips_open_on_basis_dislocation(self):
        orders = plan_funding_orders(
            opportunities=[
                _opp("BTCUSDT", funding=0.0005, spot=100, perp=105)
            ],  # 5% basis, above threshold
            current_positions={},
            config=FundingHarvestConfig(max_basis_pct=0.02),
            account_equity_usd=100_000,
        )
        assert orders[0].action == FundingAction.SKIP
        assert "basis_dislocation" in orders[0].reason


class TestApyHelper:
    def test_apy_equivalent_8h_rate_annualized(self):
        # 0.0003 per 8h × 3 settles/day × 365 = 0.3285 = 32.85% APY
        opp = _opp(funding=0.0003)
        assert opp.apy_equivalent == pytest.approx(0.3285)
