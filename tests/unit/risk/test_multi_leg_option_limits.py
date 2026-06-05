"""Multi-leg net-Greeks limit (Phase 3 / WS-D)."""

from __future__ import annotations

import pytest

from sibyl.ipc.book_state import BookPosition, LegGreeks
from sibyl.risk.multi_leg_option_limits import (
    MultiLegLimitConfig,
    MultiLegOptionLimitChecker,
)


def _leg(
    instrument_id: str, *, group: str, kind: str = "option", underlying: str = "SPY"
) -> BookPosition:
    return BookPosition(
        instrument_id=instrument_id,
        quantity=1,
        avg_price_cents=1000,
        kind=kind,
        leg_group_id=group,
        underlying=underlying,
    )


def _greeks_pricer(table: dict[str, LegGreeks]):
    """Pricer keyed on instrument_id — lets a test set each leg's Greeks."""
    return lambda pos, spot: table.get(pos.instrument_id, LegGreeks())


class TestConfig:
    def test_nonpositive_cap_rejected(self) -> None:
        with pytest.raises(ValueError, match="max_net_abs_delta"):
            MultiLegLimitConfig(max_net_abs_delta=0)

    def test_defaults_positive(self) -> None:
        c = MultiLegLimitConfig()
        assert c.cap_for("delta") > 0 and c.cap_for("gamma") > 0 and c.cap_for("vega") > 0


class TestNetGreeksCap:
    def test_within_caps_approved(self) -> None:
        legs = [_leg("a", group="g1"), _leg("b", group="g1")]
        pricer = _greeks_pricer({"a": LegGreeks(delta=10), "b": LegGreeks(delta=20)})
        chk = MultiLegOptionLimitChecker(MultiLegLimitConfig(max_net_abs_delta=100), pricer=pricer)
        res = chk.check(legs)
        assert res.approved
        assert res.net_by_group["g1"].delta == pytest.approx(30)

    def test_net_delta_breach_blocks(self) -> None:
        legs = [_leg("a", group="g1"), _leg("b", group="g1")]
        pricer = _greeks_pricer({"a": LegGreeks(delta=80), "b": LegGreeks(delta=40)})
        chk = MultiLegOptionLimitChecker(MultiLegLimitConfig(max_net_abs_delta=100), pricer=pricer)
        res = chk.check(legs)
        assert not res.approved
        assert any(b.greek == "delta" and b.leg_group_id == "g1" for b in res.breaches)
        assert "net delta" in res.reason

    def test_gamma_and_vega_breaches_reported(self) -> None:
        legs = [_leg("a", group="g1")]
        pricer = _greeks_pricer({"a": LegGreeks(gamma=50, vega=99999)})
        chk = MultiLegOptionLimitChecker(
            MultiLegLimitConfig(max_net_abs_gamma=10, max_net_abs_vega=5000), pricer=pricer
        )
        res = chk.check(legs)
        breached = {b.greek for b in res.breaches}
        assert breached == {"gamma", "vega"}


class TestCorrelatedBetTrapOptionsEdition:
    def test_jointly_naked_group_blocked_though_legs_individually_small(self) -> None:
        # Three legs, each delta +45 (individually under a per-leg cap of, say,
        # 50) — but they share one leg_group_id, netting to +135. A per-leg
        # checker would pass all three; the net check blocks the naked combo.
        legs = [_leg("l1", group="spread"), _leg("l2", group="spread"), _leg("l3", group="spread")]
        pricer = _greeks_pricer(
            {"l1": LegGreeks(delta=45), "l2": LegGreeks(delta=45), "l3": LegGreeks(delta=45)}
        )
        chk = MultiLegOptionLimitChecker(MultiLegLimitConfig(max_net_abs_delta=100), pricer=pricer)
        res = chk.check(legs)
        assert not res.approved
        assert res.net_by_group["spread"].delta == pytest.approx(135)

    def test_properly_hedged_group_credited(self) -> None:
        # A long call (+60 delta) + its short-underlying hedge (-58 delta) share
        # one leg_group_id → net +2, well within caps. The hedge is CREDITED:
        # checking the short underlying alone might look risky, but the group is
        # flat. This is the inverse of the trap.
        opener = _leg("call", group="hedged", kind="option")
        hedge = _leg("underlying", group="hedged", kind="equity")
        pricer = _greeks_pricer({"call": LegGreeks(delta=60), "underlying": LegGreeks(delta=-58)})
        chk = MultiLegOptionLimitChecker(MultiLegLimitConfig(max_net_abs_delta=20), pricer=pricer)
        res = chk.check([opener, hedge])
        assert res.approved
        assert res.net_by_group["hedged"].delta == pytest.approx(2)

    def test_different_groups_not_netted_together(self) -> None:
        # Two big opposite deltas in DIFFERENT groups must NOT cancel — each
        # group is its own exposure unit.
        legs = [_leg("a", group="g1"), _leg("b", group="g2")]
        pricer = _greeks_pricer({"a": LegGreeks(delta=200), "b": LegGreeks(delta=-200)})
        chk = MultiLegOptionLimitChecker(MultiLegLimitConfig(max_net_abs_delta=100), pricer=pricer)
        res = chk.check(legs)
        assert not res.approved
        # both groups breach (they don't offset across groups)
        assert {b.leg_group_id for b in res.breaches} == {"g1", "g2"}


class TestProposedNetting:
    def test_hedge_proposal_brings_group_within_cap(self) -> None:
        existing = [_leg("call", group="g1")]
        proposed_hedge = [_leg("hedge", group="g1", kind="equity")]
        pricer = _greeks_pricer({"call": LegGreeks(delta=90), "hedge": LegGreeks(delta=-85)})
        chk = MultiLegOptionLimitChecker(MultiLegLimitConfig(max_net_abs_delta=20), pricer=pricer)
        # existing alone breaches (90 > 20); adding the hedge nets to 5 → approved.
        assert not chk.check(existing).approved
        assert chk.check_with_proposed(existing, proposed_hedge).approved

    def test_proposal_that_grows_exposure_blocked(self) -> None:
        existing = [_leg("call", group="g1")]
        proposed = [_leg("call2", group="g1")]
        pricer = _greeks_pricer({"call": LegGreeks(delta=60), "call2": LegGreeks(delta=60)})
        chk = MultiLegOptionLimitChecker(MultiLegLimitConfig(max_net_abs_delta=100), pricer=pricer)
        assert chk.check(existing).approved  # 60 ok
        assert not chk.check_with_proposed(existing, proposed).approved  # 120 > 100


class TestEdgeCases:
    def test_empty_positions_approved(self) -> None:
        chk = MultiLegOptionLimitChecker(pricer=_greeks_pricer({}))
        assert chk.check([]).approved

    def test_position_without_group_is_its_own_unit(self) -> None:
        # No leg_group_id → keyed by instrument_id (book_state.group_key).
        leg = BookPosition(instrument_id="lonely", quantity=1, avg_price_cents=1000)
        pricer = _greeks_pricer({"lonely": LegGreeks(delta=150)})
        chk = MultiLegOptionLimitChecker(MultiLegLimitConfig(max_net_abs_delta=100), pricer=pricer)
        res = chk.check([leg])
        assert not res.approved
        assert res.breaches[0].leg_group_id == "lonely"
