from __future__ import annotations

from datetime import UTC, datetime

from sibyl.trading.crypto_rv_overlay.settlement import OpenLeg, event_pnl_cents, settle_leg

_NOW = datetime(2026, 7, 22, tzinfo=UTC)
_EXPIRY = datetime(2026, 7, 23, tzinfo=UTC)


def _leg(side, entry_price_cents, n_contracts=1, fee_cents=0, variant="v18"):
    return OpenLeg(
        contract_id="KXBTC-1",
        event_ticker="KXBTC-1EVT",
        side=side,
        entry_price_cents=entry_price_cents,
        n_contracts=n_contracts,
        fee_cents=fee_cents,
        density_variant=variant,
        opened_at=_NOW,
        expiry=_EXPIRY,
    )


class TestSettleLeg:
    def test_yes_leg_settles_yes_wins(self):
        leg = _leg("yes", entry_price_cents=45, n_contracts=10, fee_cents=3)
        s = settle_leg(leg, outcome_yes=True, settled_at=_EXPIRY)
        # payoff 100c, paid 45c, x10 contracts, minus 3c fee
        assert s.pnl_cents == (100 - 45) * 10 - 3

    def test_yes_leg_settles_no_loses_entry(self):
        leg = _leg("yes", entry_price_cents=45, n_contracts=10, fee_cents=3)
        s = settle_leg(leg, outcome_yes=False, settled_at=_EXPIRY)
        assert s.pnl_cents == (0 - 45) * 10 - 3

    def test_no_leg_settles_no_wins(self):
        leg = _leg("no", entry_price_cents=55, n_contracts=4, fee_cents=2, variant="lognormal")
        s = settle_leg(leg, outcome_yes=False, settled_at=_EXPIRY)
        assert s.pnl_cents == (100 - 55) * 4 - 2

    def test_no_leg_settles_yes_loses_entry(self):
        leg = _leg("no", entry_price_cents=55, n_contracts=4, fee_cents=2)
        s = settle_leg(leg, outcome_yes=True, settled_at=_EXPIRY)
        assert s.pnl_cents == (0 - 55) * 4 - 2

    def test_settled_leg_carries_the_open_leg_and_outcome(self):
        leg = _leg("yes", entry_price_cents=45)
        s = settle_leg(leg, outcome_yes=True, settled_at=_EXPIRY)
        assert s.leg is leg
        assert s.outcome_yes is True
        assert s.settled_at == _EXPIRY


class TestEventPnlCents:
    def test_single_leg_event(self):
        leg = _leg("yes", entry_price_cents=45, n_contracts=10, fee_cents=3)
        s = settle_leg(leg, outcome_yes=True, settled_at=_EXPIRY)
        assert event_pnl_cents([s]) == s.pnl_cents

    def test_sums_multiple_legs(self):
        leg1 = _leg("yes", entry_price_cents=45, n_contracts=10, fee_cents=3)
        leg2 = _leg("no", entry_price_cents=30, n_contracts=5, fee_cents=1)
        s1 = settle_leg(leg1, outcome_yes=True, settled_at=_EXPIRY)
        s2 = settle_leg(leg2, outcome_yes=True, settled_at=_EXPIRY)
        assert event_pnl_cents([s1, s2]) == s1.pnl_cents + s2.pnl_cents

    def test_empty_legs_is_zero(self):
        assert event_pnl_cents([]) == 0
