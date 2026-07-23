from __future__ import annotations

from sibyl.trading.crypto_rv_overlay.fills import confirm_fill, propose_fill


class TestProposeFill:
    def test_yes_side_prices_at_ask(self):
        p = propose_fill(
            contract_id="KXBTC-1",
            side="yes",
            bid_cents=40,
            ask_cents=45,
            size_cents=500,
            visible_depth_contracts=100,
            requested_contracts=10,
            now_monotonic=0.0,
        )
        assert p is not None
        assert p.quote_price_cents == 45

    def test_no_side_prices_at_100_minus_bid(self):
        p = propose_fill(
            contract_id="KXBTC-1",
            side="no",
            bid_cents=40,
            ask_cents=45,
            size_cents=500,
            visible_depth_contracts=100,
            requested_contracts=10,
            now_monotonic=0.0,
        )
        assert p is not None
        assert p.quote_price_cents == 60

    def test_exceeds_depth_returns_none(self):
        p = propose_fill(
            contract_id="KXBTC-1",
            side="yes",
            bid_cents=40,
            ask_cents=45,
            size_cents=500,
            visible_depth_contracts=5,
            requested_contracts=10,
            now_monotonic=0.0,
        )
        assert p is None

    def test_exactly_at_depth_is_allowed(self):
        p = propose_fill(
            contract_id="KXBTC-1",
            side="yes",
            bid_cents=40,
            ask_cents=45,
            size_cents=500,
            visible_depth_contracts=10,
            requested_contracts=10,
            now_monotonic=0.0,
        )
        assert p is not None


class TestConfirmFill:
    def test_unmoved_quote_fills_at_original_price(self):
        p = propose_fill(
            contract_id="KXBTC-1",
            side="yes",
            bid_cents=40,
            ask_cents=45,
            size_cents=500,
            visible_depth_contracts=100,
            requested_contracts=10,
            now_monotonic=0.0,
        )
        assert p is not None
        r = confirm_fill(p, requote_bid_cents=40, requote_ask_cents=45)
        assert r.filled is True
        assert r.picked_off is False
        assert r.fill_price_cents == 45

    def test_small_move_still_fills_at_original_price(self):
        p = propose_fill(
            contract_id="KXBTC-1",
            side="yes",
            bid_cents=40,
            ask_cents=45,
            size_cents=500,
            visible_depth_contracts=100,
            requested_contracts=10,
            now_monotonic=0.0,
        )
        assert p is not None
        r = confirm_fill(p, requote_bid_cents=40, requote_ask_cents=46)  # +1c, within tolerance
        assert r.filled is True
        assert r.picked_off is False
        assert r.fill_price_cents == 45

    def test_quote_moved_against_us_marks_picked_off_fills_at_moved_price(self):
        p = propose_fill(
            contract_id="KXBTC-1",
            side="yes",
            bid_cents=40,
            ask_cents=45,
            size_cents=500,
            visible_depth_contracts=100,
            requested_contracts=10,
            now_monotonic=0.0,
        )
        assert p is not None
        r = confirm_fill(p, requote_bid_cents=42, requote_ask_cents=48)  # ask moved +3c
        assert r.filled is True
        assert r.picked_off is True
        assert r.fill_price_cents == 48

    def test_crossed_requote_does_not_fill(self):
        p = propose_fill(
            contract_id="KXBTC-1",
            side="yes",
            bid_cents=40,
            ask_cents=45,
            size_cents=500,
            visible_depth_contracts=100,
            requested_contracts=10,
            now_monotonic=0.0,
        )
        assert p is not None
        r = confirm_fill(p, requote_bid_cents=50, requote_ask_cents=48)  # crossed
        assert r.filled is False
        assert r.picked_off is True
        assert r.fill_price_cents is None

    def test_no_side_uses_100_minus_bid_for_move_detection(self):
        p = propose_fill(
            contract_id="KXBTC-1",
            side="no",
            bid_cents=40,
            ask_cents=45,
            size_cents=500,
            visible_depth_contracts=100,
            requested_contracts=10,
            now_monotonic=0.0,
        )
        assert p is not None
        # bid moved from 40 to 45 -> our NO cost moved from 60 to 55 (BETTER for
        # a NO buyer, not worse) -> not picked off
        r = confirm_fill(p, requote_bid_cents=45, requote_ask_cents=50)
        assert r.picked_off is False
