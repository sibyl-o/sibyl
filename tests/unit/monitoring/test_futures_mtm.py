"""Tests for futures mark-to-market: real-price marks for every open position.

The futures paper books showed a +15% phantom P&L because a position opened
pre-fix at the degenerate 50¢ entry was later marked at the real price, and the
dynamic front-month (VXN26) was skipped entirely ("no price, skipping"). The fix:
mark every OPEN position at the paper client's real price via current_mark_cents.
"""

from __future__ import annotations

from sibyl.markets.base import Side
from sibyl.markets.paper_client import PaperMarketClient
from sibyl.monitoring.pnl_tracker import PnLTracker


class TestCurrentMarkCents:
    def test_returns_registered_mid(self):
        c = PaperMarketClient(initial_balance_cents=100_000_000)
        c.register_contract("VXN26", mid_price_cents=1640, real_dollar=True, half_spread_cents=0)
        assert c.current_mark_cents("VXN26") == 1640

    def test_none_for_unregistered(self):
        c = PaperMarketClient(initial_balance_cents=100_000_000)
        assert c.current_mark_cents("NOPE") is None


class TestFuturesShortMtm:
    def test_short_at_real_entry_is_flat_then_moves(self):
        t = PnLTracker(initial_equity_cents=10_000_000)  # $100k
        # Open a short at the REAL settle (the post-fix entry), not 50¢.
        t.record_fill("VXN26", Side.SELL, price_cents=1640, quantity=11)

        # Marked at the same price → unrealized ~ 0, equity unchanged (NOT +15%).
        t.update_unrealized_from_market({"VXN26": 1640})
        assert t.unrealized_pnl_cents == 0
        assert t.total_equity_cents == 10_000_000

        # Price falls → a short gains (entry - mark) * qty.
        t.update_unrealized_from_market({"VXN26": 1600})
        assert t.unrealized_pnl_cents == (1640 - 1600) * 11

        # Price rises → a short loses.
        t.update_unrealized_from_market({"VXN26": 1700})
        assert t.unrealized_pnl_cents == (1640 - 1700) * 11

    def test_mark_augment_picks_up_unscanned_front_month(self):
        # Reproduce the LiveTrader augment: the open position (VXN26) is NOT in the
        # cycle's scanned market_prices, but the paper client holds its real mark.
        client = PaperMarketClient(initial_balance_cents=100_000_000)
        client.register_contract(
            "VXN26", mid_price_cents=1640, real_dollar=True, half_spread_cents=0
        )
        t = PnLTracker(initial_equity_cents=10_000_000)
        t.record_fill("VXN26", Side.SELL, price_cents=1640, quantity=11)

        market_prices: dict[str, int] = {"ESM26": 754950}  # scanned, but not VXN26
        # The augment loop from live_trader._poll_cycle:
        for cid in t.open_position_ids:
            if cid not in market_prices:
                mark = client.current_mark_cents(cid)
                if mark is not None:
                    market_prices[cid] = mark

        assert market_prices["VXN26"] == 1640  # augmented from the client, not skipped
        t.update_unrealized_from_market(market_prices)
        assert t.unrealized_pnl_cents == 0  # marked at entry, not dropped
