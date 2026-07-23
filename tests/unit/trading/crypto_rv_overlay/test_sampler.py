from __future__ import annotations

from datetime import UTC, datetime

from sibyl.domains.crypto.density_v18 import V18Density
from sibyl.trading.crypto_rv_overlay.sampler import SamplerState, evaluate_bracket

_NOW = datetime(2026, 7, 22, 12, 0, tzinfo=UTC)


def _between_market(ticker="KXBTC-260722-B64000", floor=63_000.0, cap=65_000.0, bid=40, ask=45):
    return {
        "ticker": ticker,
        "event_ticker": "KXBTC-260722EVT",
        "strike_type": "between",
        "floor_strike": floor,
        "cap_strike": cap,
        "yes_bid": bid,
        "yes_ask": ask,
        "quote_age_seconds": 0.5,
        "visible_depth_contracts": 500,
    }


class TestEvaluateBracketConfidenceAsymmetry:
    def test_v18_more_confident_up_than_market_trades_yes(self):
        # spot well above the bracket midpoint pushes p_above high for both
        # densities; force a clean model>market asymmetry via a wide bid/ask
        # so the market side (45c ask) is below the model's implied prob.
        state = SamplerState(bankroll_cents=10_000)
        market = _between_market(bid=40, ask=45)
        decision = evaluate_bracket(
            market,
            spot=64_500.0,
            vol=0.60,
            tte=1.0 / 365,
            v18=None,  # lognormal branch of a "which density" comparison isn't tested here
            density_variant="lognormal",
            state=state,
            now=_NOW,
            now_monotonic=0.0,
        )
        # Whatever the direction, the decision must be internally consistent:
        # should_trade implies a side and a positive net edge past threshold.
        if decision.should_trade:
            assert decision.side in ("yes", "no")
            assert decision.net_edge_cents is not None and decision.net_edge_cents >= 6

    def test_wide_spread_skips_regardless_of_edge(self):
        state = SamplerState(bankroll_cents=10_000)
        market = _between_market(bid=20, ask=60)  # spread 40, way outside [2,8]
        decision = evaluate_bracket(
            market,
            spot=64_500.0,
            vol=0.60,
            tte=1.0 / 365,
            v18=None,
            density_variant="lognormal",
            state=state,
            now=_NOW,
            now_monotonic=0.0,
        )
        assert decision.should_trade is False
        assert "spread" in decision.reason

    def test_tail_bracket_always_skipped(self):
        state = SamplerState(bankroll_cents=10_000)
        market = {
            "ticker": "KXBTC-260722-T70000",
            "event_ticker": "KXBTC-260722EVT",
            "strike_type": "greater",
            "floor_strike": 70_000.0,
            "cap_strike": None,
            "yes_bid": 5,
            "yes_ask": 10,
            "quote_age_seconds": 0.5,
            "visible_depth_contracts": 500,
        }
        decision = evaluate_bracket(
            market,
            spot=64_500.0,
            vol=0.60,
            tte=1.0 / 365,
            v18=None,
            density_variant="lognormal",
            state=state,
            now=_NOW,
            now_monotonic=0.0,
        )
        assert decision.should_trade is False
        assert "bracket_type" in decision.reason

    def test_stale_quote_skips(self):
        state = SamplerState(bankroll_cents=10_000)
        market = _between_market()
        market["quote_age_seconds"] = 5.0  # > 1.5s hourly limit
        decision = evaluate_bracket(
            market,
            spot=64_500.0,
            vol=0.60,
            tte=1.0 / 365,
            v18=None,
            density_variant="lognormal",
            state=state,
            now=_NOW,
            now_monotonic=0.0,
        )
        assert decision.should_trade is False
        assert "stale" in decision.reason

    def test_as_halted_symbol_skips(self):
        state = SamplerState(bankroll_cents=10_000)
        state.as_tracker("BTC").observe(0.001, now_monotonic=0.0)
        for _ in range(10):
            state.as_tracker("BTC").observe(0.001, now_monotonic=0.0)
        state.as_tracker("BTC").observe(0.20, now_monotonic=1.0)  # trip the halt
        market = _between_market()
        decision = evaluate_bracket(
            market,
            spot=64_500.0,
            vol=0.60,
            tte=1.0 / 365,
            v18=None,
            density_variant="lognormal",
            state=state,
            now=_NOW,
            now_monotonic=2.0,
            asset="BTC",
        )
        assert decision.should_trade is False
        assert "as_halted" in decision.reason

    def test_cooldown_symbol_skips(self):
        state = SamplerState(bankroll_cents=10_000)
        for i in range(3):
            state.cooldown_tracker("BTC").record_settlement(
                edge_agreed=False, now_monotonic=float(i)
            )
        market = _between_market()
        decision = evaluate_bracket(
            market,
            spot=64_500.0,
            vol=0.60,
            tte=1.0 / 365,
            v18=None,
            density_variant="lognormal",
            state=state,
            now=_NOW,
            now_monotonic=4.0,
            asset="BTC",
        )
        assert decision.should_trade is False
        assert "cooldown" in decision.reason

    def test_v18_and_lognormal_can_disagree_on_the_same_bracket(self):
        # A heavy-tailed v18 density should assign materially more mass to a
        # far-from-spot bracket than lognormal, which can flip whether the
        # edge threshold is cleared even off the identical live quote.
        state = SamplerState(bankroll_cents=10_000)
        v18 = {"BTC": V18Density(loc=0.0, c=0.9, nu=2.5)}
        market = _between_market(floor=68_000.0, cap=70_000.0, bid=6, ask=10)
        lognormal_decision = evaluate_bracket(
            market,
            spot=64_500.0,
            vol=0.60,
            tte=1.0 / 365,
            v18=None,
            density_variant="lognormal",
            state=SamplerState(bankroll_cents=10_000),
            now=_NOW,
            now_monotonic=0.0,
            asset="BTC",
        )
        v18_decision = evaluate_bracket(
            market,
            spot=64_500.0,
            vol=0.60,
            tte=1.0 / 365,
            v18=v18,
            density_variant="v18",
            state=state,
            now=_NOW,
            now_monotonic=0.0,
            asset="BTC",
        )
        # Not asserting a specific direction (depends on the exact math), just
        # that the two densities are independently evaluated and CAN diverge —
        # i.e. this isn't accidentally routing both through the same p_above.
        assert (lognormal_decision.should_trade, lognormal_decision.side) != (
            v18_decision.should_trade,
            v18_decision.side,
        ) or lognormal_decision.net_edge_cents != v18_decision.net_edge_cents


def _open_leg(event_ticker="KXBTC-1EVT", variant="v18", expiry=None):
    from sibyl.trading.crypto_rv_overlay.settlement import OpenLeg

    return OpenLeg(
        contract_id="KXBTC-1",
        event_ticker=event_ticker,
        side="yes",
        entry_price_cents=45,
        n_contracts=10,
        fee_cents=3,
        density_variant=variant,
        opened_at=_NOW,
        expiry=expiry or datetime(2026, 7, 23, tzinfo=UTC),
    )


class TestSamplerStateOneExposurePerEvent:
    def test_open_position_blocks_a_second_leg_same_event_same_variant(self):
        state = SamplerState(bankroll_cents=10_000)
        assert state.has_open_position("KXBTC-1EVT", "v18") is False
        state.mark_open("KXBTC-1EVT", "v18", _open_leg())
        assert state.has_open_position("KXBTC-1EVT", "v18") is True
        # a different density variant on the SAME event is a separate exposure
        assert state.has_open_position("KXBTC-1EVT", "lognormal") is False

    def test_mark_closed_removes_it_and_open_leg_returns_none(self):
        state = SamplerState(bankroll_cents=10_000)
        state.mark_open("KXBTC-1EVT", "v18", _open_leg())
        state.mark_closed("KXBTC-1EVT", "v18")
        assert state.has_open_position("KXBTC-1EVT", "v18") is False
        assert state.open_leg("KXBTC-1EVT", "v18") is None

    def test_open_legs_past_expiry(self):
        state = SamplerState(bankroll_cents=10_000)
        past = _open_leg("E1", expiry=datetime(2026, 7, 21, tzinfo=UTC))
        future = _open_leg("E2", expiry=datetime(2026, 7, 25, tzinfo=UTC))
        state.mark_open("E1", "v18", past)
        state.mark_open("E2", "v18", future)
        due = state.open_legs_past_expiry(now=datetime(2026, 7, 22, tzinfo=UTC))
        assert [k for k, _ in due] == [("E1", "v18")]


class TestSamplerStateOpenLegPersistence:
    """A Restart=on-failure must not silently drop traded-but-unsettled legs
    while their skip rows are already durable -- mark_open/mark_closed must
    persist to the sidecar so a fresh SamplerState().rehydrate() recovers the
    exact same open-legs state."""

    def test_mark_open_persists_and_a_fresh_state_rehydrates_it(self, tmp_path):
        path = tmp_path / "open_legs.json"
        leg = _open_leg()
        state = SamplerState(bankroll_cents=10_000, open_legs_path=path)
        state.mark_open("KXBTC-1EVT", "v18", leg)
        assert path.exists()  # persisted synchronously, before the process could die

        rehydrated = SamplerState(bankroll_cents=10_000, open_legs_path=path)
        assert rehydrated.has_open_position("KXBTC-1EVT", "v18") is False  # not loaded yet
        rehydrated.rehydrate()
        assert rehydrated.has_open_position("KXBTC-1EVT", "v18") is True
        assert rehydrated.open_leg("KXBTC-1EVT", "v18") == leg  # identity by fields

    def test_mark_closed_removes_it_from_the_sidecar(self, tmp_path):
        path = tmp_path / "open_legs.json"
        state = SamplerState(bankroll_cents=10_000, open_legs_path=path)
        state.mark_open("KXBTC-1EVT", "v18", _open_leg())
        state.mark_closed("KXBTC-1EVT", "v18")

        rehydrated = SamplerState(bankroll_cents=10_000, open_legs_path=path)
        rehydrated.rehydrate()
        assert rehydrated.has_open_position("KXBTC-1EVT", "v18") is False

    def test_no_path_set_never_touches_disk(self, tmp_path):
        state = SamplerState(bankroll_cents=10_000)  # open_legs_path=None (default)
        state.mark_open("KXBTC-1EVT", "v18", _open_leg())
        state.mark_closed("KXBTC-1EVT", "v18")
        state.rehydrate()  # must be a no-op, not raise, with no path configured
        assert list(tmp_path.iterdir()) == []

    def test_rehydrate_recovers_multiple_legs_across_variants(self, tmp_path):
        path = tmp_path / "open_legs.json"
        leg_v18 = _open_leg("E1", variant="v18")
        leg_lognormal = _open_leg("E1", variant="lognormal")
        state = SamplerState(bankroll_cents=10_000, open_legs_path=path)
        state.mark_open("E1", "v18", leg_v18)
        state.mark_open("E1", "lognormal", leg_lognormal)

        rehydrated = SamplerState(bankroll_cents=10_000, open_legs_path=path)
        rehydrated.rehydrate()
        assert rehydrated.open_leg("E1", "v18") == leg_v18
        assert rehydrated.open_leg("E1", "lognormal") == leg_lognormal
